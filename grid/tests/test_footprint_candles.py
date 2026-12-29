"""Footprint of a window of candles for Terminan's cluster curtain: bounded,
read-only, rolled up to the timeframe and the price step, typed refusals."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from grid import footprint_candles as F
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)

T0 = datetime(2025, 1, 6, tzinfo=timezone.utc)
MS = int(T0.timestamp() * 1000)
SYMBOL = "BTCUSDT"


def code(exc):
    return exc.value.detail["error"]


def test_parameters_are_bounded_and_refusals_are_typed():
    assert F.parse_step("0.50") == F.parse_step("0.5")
    for bad in ("", "0", "-1", "nan", "inf", "1e10", "0.0000000000001", "abc", "1" * 40):
        with pytest.raises(HTTPException) as e:
            F.parse_step(bad)
        assert code(e) == "INVALID_STEP" and e.value.status_code == 400
    assert F.parse_window("5m", 200, None) == timedelta(minutes=5)
    for args, want in ((("2m", 10, None), "INVALID_TIMEFRAME"), (("1m", 0, None), "INVALID_LIMIT"),
                       (("1m", F.MAX_CANDLES + 1, None), "INVALID_LIMIT"), (("1m", 10, -5), "INVALID_END"),
                       (("4h", 200, None), "WINDOW_TOO_LONG")):
        with pytest.raises(HTTPException) as e:
            F.parse_window(*args)
        assert code(e) == want


def test_shape_groups_cells_per_candle_and_refuses_too_many_levels():
    rows = [{"bucket": T0, "level": 101, "buy": 2, "sell": 1, "buy_n": 2, "sell_n": 1},
            {"bucket": T0, "level": 100, "buy": 0, "sell": 3, "buy_n": 0, "sell_n": 2},
            {"bucket": T0 + timedelta(minutes=5), "level": 100.5, "buy": 1, "sell": 0, "buy_n": 1, "sell_n": 0}]
    out = F.shape(rows, F.parse_step("0.5"))
    assert [c["t"] for c in out] == [MS, MS + 300_000]
    assert out[0]["levels"] == [["100", "0", "3"], ["101", "2", "1"]]   # price ascending
    assert (out[0]["buy_n"], out[0]["sell_n"]) == (2, 3)
    many = [{"bucket": T0, "level": i, "buy": 1, "sell": 0, "buy_n": 1, "sell_n": 0} for i in range(5)]
    with pytest.raises(HTTPException) as e:
        F.shape(many, F.parse_step("1"), limit_levels=2)
    assert code(e) == "TOO_MANY_LEVELS" and e.value.status_code == 422
    assert e.value.detail["suggested_step"] == "3" and e.value.detail["levels"] == 5


def test_window_rolls_minutes_up_to_timeframe_and_step(env):
    loop, pool = env

    async def go():
        # Two 5m candles: 00:00..00:04 and 00:05..00:06; prices 100.0..100.9.
        rows = []
        for minute in range(7):
            ts = T0 + timedelta(minutes=minute)
            rows.append((SYMBOL, ts, 100 + minute / 10, 1 + minute, 2, -1 + minute, 3 + minute, 1, 1))
            rows.append((SYMBOL, ts, 100.95, 1, 0, 1, 1, 1, 0))
        rows.append(("ETHUSDT", T0, 3000, 5, 5, 0, 10, 1, 1))
        await pool.executemany("""INSERT INTO footprint_1m(symbol,ts,price,buy_volume,sell_volume,delta,volume,
          buy_count,sell_count) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""", rows)
        route, = [r.endpoint for r in F.build_router(lambda: pool, lambda t: None).routes]
        d = await route(SYMBOL, "5m", 2, "0.5", None, "")
        assert d["schema"] == F.SCHEMA and d["trading_authorized"] is False and d["execution_authority"] is False
        assert (d["start_ms"], d["end_ms"]) == (MS, MS + 600_000)
        assert d["covered_through_ms"] == MS + 7 * 60_000       # end of the newest stored minute
        first, second = d["candles"]
        assert first["t"] == MS and second["t"] == MS + 300_000
        # 100.0..100.4 floor to 100 at step 0.5; 100.95 to 100.5.
        assert first["levels"] == [["100", "15", "10"], ["100.5", "5", "0"]]
        assert second["levels"] == [["100.5", "15", "4"]]
        assert (first["buy_n"], first["sell_n"]) == (10, 5)
        # end_ms pages back: the window ends with the bucket of the newest minute before it.
        back = await route(SYMBOL, "5m", 1, "1", MS + 4 * 60_000, "")
        assert [c["t"] for c in back["candles"]] == [MS] and back["covered_through_ms"] == MS + 4 * 60_000
        assert back["candles"][0]["levels"] == [["100", "14", "8"]]  # minutes 0..3 only, not past end_ms
        empty = await route("XRPUSDT", "1m", 5, "1", None, "")
        assert empty["candles"] == [] and empty["covered_through_ms"] is None
        # Too many cells: typed refusal with a coarser step to try.
        old = F.MAX_CELLS
        F.MAX_CELLS = 2
        try:
            with pytest.raises(HTTPException) as e:
                await route(SYMBOL, "1m", 10, "0.1", None, "")
            assert code(e) == "TOO_MANY_CELLS" and e.value.detail["suggested_step"] == "0.4"
        finally:
            F.MAX_CELLS = old

    loop.run_until_complete(go())


def test_auth_runs_before_anything_else(env):
    loop, pool = env

    def deny(token):
        raise HTTPException(401, "unauthorized")

    route, = [r.endpoint for r in F.build_router(lambda: pool, deny).routes]
    with pytest.raises(HTTPException) as e:
        loop.run_until_complete(route(SYMBOL, "1m", 1, "1", None, "wrong"))
    assert e.value.status_code == 401
    ok, = [r.endpoint for r in F.build_router(lambda: pool, lambda t: None).routes]
    with pytest.raises(HTTPException) as e:
        loop.run_until_complete(ok("bad symbol", "1m", 1, "1", None, ""))
    assert e.value.status_code == 400


def test_archived_candles_come_from_the_cluster_bars_on_one_grid(env):
    """Older than the kept minutes: stored bars, all cells on the coarser step, no volume twice."""
    loop, pool = env

    async def go():
        async def bar(tf, minute, step, first, buys, sells):
            await pool.execute("""INSERT INTO cluster_bars(symbol,tf,ts,open,high,low,close,buy_volume,sell_volume,trades,minutes,
              complete,source,step,first_level,buys,sells) VALUES($1,$2,$3,1,1,1,1,1,1,1,5,true,'trades',$4,$5,$6,$7)""",
                               SYMBOL, tf, T0 + timedelta(minutes=minute), step, first, buys, sells)
        await bar("5m", 0, 10.0, 10, [1.0, 2.0], [0.0, 1.0])            # levels 100 and 110
        await bar("5m", 5, 20.0, 5, [4.0], [3.0])                        # level 100, twice as wide
        await bar("5m", 10, 10.0, 10, [5.0], [5.0])
        for minute, price in ((12, 101), (13, 113), (15, 101)):          # minutes 10 and 11 are already deleted
            await pool.execute("""INSERT INTO footprint_1m(symbol,ts,price,buy_volume,sell_volume,delta,volume,buy_count,sell_count)
              VALUES($1,$2,$3,1,0,1,1,1,0)""", SYMBOL, T0 + timedelta(minutes=minute), price)
        route, = [r.endpoint for r in F.build_router(lambda: pool, lambda t: None).routes]
        d = await route(SYMBOL, "5m", 4, "2", None, "")
        assert d["step"] == "2" and d["cell_step"] == "20"
        assert [(c["t"] - MS) // 60_000 for c in d["candles"]] == [0, 5, 10, 15]
        assert [c["levels"] for c in d["candles"]] == [
            [["100", "3", "1"]], [["100", "4", "3"]], [["100", "5", "5"]], [["100", "1", "0"]]]
        old = await route(SYMBOL, "5m", 2, "10", MS + 600_000, "")       # nothing but stored bars
        assert old["cell_step"] == "20" and old["covered_through_ms"] == MS + 600_000 and len(old["candles"]) == 2
        inside = await route(SYMBOL, "5m", 2, "10", MS + 400_000, "")    # a bar that ends after end_ms is not shown
        assert [c["t"] for c in inside["candles"]] == [MS]
        minute = await route(SYMBOL, "1m", 5, "2", MS + 600_000, "")
        assert minute["candles"] == [] and minute["cell_step"] == "2"

    loop.run_until_complete(go())
