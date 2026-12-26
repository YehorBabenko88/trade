"""Chart layers for Terminan: bounded, read-only, one window, every layer on its own."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from grid import chart_layers
from grid.chart_layers import build_router, parse_layers, shape, window
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)

T0 = datetime(2025, 1, 6, tzinfo=timezone.utc)
MS = int(T0.timestamp() * 1000)
SYMBOL = "BTCUSDT"


def test_window_and_layers_are_bounded():
    assert window(0, 1) == (0, 1)
    for bad in ((5, 5), (-1, 3), (0, chart_layers.MAX_WINDOW_MS + 1)):
        with pytest.raises(HTTPException):
            window(*bad)
    assert parse_layers("") == list(chart_layers.LAYERS)
    assert parse_layers("walls,levels,walls") == ["walls", "levels"]
    with pytest.raises(HTTPException):
        parse_layers("levels,orders")


def test_outcome_keeps_only_a_few_finite_numbers():
    row = {"event_ts": T0, "event_type": "REJECTION", "timeframe": "1H", "level_kind": "high", "level_price": 100,
           "direction": "DOWN", "outcome": json.dumps({"ret_60": 12.5, "note": "<b>", "nested": {"a": 1}, "flag": True,
                                                       **{f"k{i}": i for i in range(20)}})}
    out, = shape("reactions", [row])
    assert out["t"] == MS and out["level_price"] == 100.0
    assert "note" not in out["outcome"] and "nested" not in out["outcome"] and "flag" not in out["outcome"]
    assert len(out["outcome"]) == chart_layers.OUTCOME_KEYS


def test_layers_read_one_window_and_refuse_unknown_symbols(env):
    loop, pool = env

    async def go():
        before, inside, after = T0 - timedelta(days=3), T0 + timedelta(hours=1), T0 + timedelta(days=2)
        await pool.executemany("""INSERT INTO historical_levels(symbol,timeframe,level_kind,source_ts,price,active,
          first_cross_ts,test_count,available_ts) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""", [
            (SYMBOL, "4H", "high", before, 101.5, True, None, 3, before + timedelta(hours=4)),
            (SYMBOL, "1H", "low", before, 99.0, False, before + timedelta(hours=5), 1, before),  # crossed before
            (SYMBOL, "1D", "high", after, 120.0, True, None, 0, after),                         # not known yet
            ("ETHUSDT", "4H", "high", before, 3000.0, True, None, 2, before)])
        await pool.executemany("""INSERT INTO level_events(symbol,timeframe,level_kind,source_ts,level_price,event_ts,
          event_type,direction,outcome) VALUES($1,'4H','high',$2,101.5,$3,$4,'DOWN',$5::jsonb)""", [
            (SYMBOL, before, inside, "REJECTION", '{"ret_60": -14.0}'),
            (SYMBOL, before, after, "ACCEPTED_BREAK", '{}')])
        await pool.executemany("""INSERT INTO micro_agent_signals(symbol,event_ts,agent,state,score,direction)
          VALUES($1,$2,$3,$4,$5,$6)""", [
            (SYMBOL, inside, "delta", "EXCITED", 3.2, 1), (SYMBOL, inside, "volume", "WARMUP", 0.0, 0),
            (SYMBOL, inside, "unknown_agent", "EXCITED", 9.0, 1)])
        await pool.executemany("""INSERT INTO market_events(symbol,event_ts,event_type,payload)
          VALUES($1,$2,$3,$4::jsonb)""", [
            (SYMBOL, inside, "liquidity_wall", '{"side":"bid","price":100.5,"qty":40,"ratio":7.5}'),
            (SYMBOL, inside + timedelta(seconds=1), "liquidity_wall", '{"side":"bid","price":100.5,"qty":55,"ratio":9.0}'),
            (SYMBOL, inside + timedelta(seconds=2), "liquidity_wall_removed", '{"side":"bid","price":100.5,"last_qty":55}'),
            (SYMBOL, inside, "trade_burst", '{"side":"bid","price":1}')])
        await pool.execute("""INSERT INTO micro_pattern_candidates(symbol,event_ts,pattern_key,direction,strength,outcome,
          outcome_ready) VALUES($1,$2,'delta+volume',1,0.8,'{"ret_bps": 6.5}'::jsonb,true)""", SYMBOL, inside)

        route, = [r.endpoint for r in build_router(lambda: pool, lambda t: None).routes]
        end = MS + 86_400_000
        d = await route(SYMBOL, MS, end, "", 500, "")
        assert d["trading_authorized"] is False and d["schema"] == "grid.chart-layers.v1"
        lv = d["layers"]["levels"]["rows"]
        assert [(x["timeframe"], x["price"], x["tests"]) for x in lv] == [("4H", 101.5, 3)]
        assert [x["event_type"] for x in d["layers"]["reactions"]["rows"]] == ["REJECTION"]
        assert d["layers"]["reactions"]["rows"][0]["outcome"] == {"ret_60": -14.0}
        assert [(x["agent"], x["direction"]) for x in d["layers"]["signals"]["rows"]] == [("delta", "UP")]
        wall, = d["layers"]["walls"]["rows"]
        assert (wall["side"], wall["price"], wall["max_qty"], wall["max_ratio"]) == ("bid", 100.5, 55.0, 9.0)
        assert wall["first_ms"] == MS + 3_600_000 and wall["removed_ms"] == MS + 3_602_000
        assert d["layers"]["patterns"]["rows"][0]["pattern"] == "delta+volume"

        page = await route(SYMBOL, MS, end, "reactions", 1, "")
        assert list(page["layers"]) == ["reactions"] and page["layers"]["reactions"]["truncated"] is False
        long = await route(SYMBOL, MS, MS + 10 * 86_400_000, "walls", 10, "")
        assert long["layers"]["walls"]["error"] == "WINDOW_TOO_LONG"
        with pytest.raises(HTTPException):
            await route("btc;drop", MS, end, "", 10, "")

    loop.run_until_complete(go())


def test_a_slow_layer_times_out_alone(env, monkeypatch):
    loop, pool = env
    monkeypatch.setattr(chart_layers, "STATEMENT_TIMEOUT_MS", 50)
    monkeypatch.setattr(chart_layers, "PATTERNS_SQL", "SELECT pg_sleep(1) WHERE $1::text IS NOT NULL AND "
                        "$2::timestamptz IS NOT NULL AND $3::timestamptz IS NOT NULL AND $4::int > 0")

    async def go():
        route, = [r.endpoint for r in build_router(lambda: pool, lambda t: None).routes]
        d = await route(SYMBOL, MS, MS + 3_600_000, "patterns,levels", 10, "")
        assert d["layers"]["patterns"] == {"rows": [], "error": "TIMEOUT"}
        assert d["layers"]["levels"]["rows"] == []

    loop.run_until_complete(go())


def test_auth_runs_before_anything_else():
    def refuse(token):
        raise HTTPException(401, "token")

    route, = [r.endpoint for r in build_router(lambda: None, refuse).routes]
    import asyncio
    with pytest.raises(HTTPException) as exc:
        asyncio.run(route(SYMBOL, 0, 1, "", 10, ""))
    assert exc.value.status_code == 401
