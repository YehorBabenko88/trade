import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI, HTTPException

from grid import market_api

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def row(bucket, o, h, l, c, buy, sell, minutes, poc=None, last=None):
    return {"bucket": bucket, "open": Decimal(o), "high": Decimal(h), "low": Decimal(l),
            "close": Decimal(c), "buy_volume": Decimal(buy), "sell_volume": Decimal(sell),
            "delta": Decimal(buy) - Decimal(sell), "trade_count": 3, "minutes": minutes,
            "first_poc": None if poc is None else Decimal(poc),
            "last_ts": bucket + timedelta(minutes=minutes - 1) if last is None else last}


def test_one_minute_candle_keeps_stored_poc_and_sums_volume():
    [c] = market_api.shape_candles([row(T0, "10", "12", "9", "11", "2", "3", 1, poc="10.5")], 1)
    assert c == {"t": int(T0.timestamp() * 1000), "o": "10", "h": "12", "l": "9", "c": "11",
                 "v": "5", "buy_v": "2", "sell_v": "3", "delta": "-1", "trades": 3,
                 "poc": "10.5", "minutes": 1, "complete": True, "closed": True, "full": True,
                 "quiet_minutes": 0, "quality": None}


def test_rolled_up_candle_poc_comes_from_summed_footprint_and_flags_open_bucket():
    profiles = market_api.group_profiles([
        {"bucket": T0, "price": Decimal("10"), "volume": Decimal("4")},
        {"bucket": T0, "price": Decimal("11"), "volume": Decimal("3")},
        {"bucket": T0, "price": Decimal("11"), "volume": Decimal("2")},  # 11 totals 5
        {"bucket": T0, "price": Decimal("12"), "volume": None},
    ])
    [c] = market_api.shape_candles([row(T0, "10", "12", "9", "11", "2", "3", 4)], 5, profiles)
    assert c["poc"] == "11"
    assert c["complete"] is False  # last stored minute is 00:03 of a 00:00-00:05 bucket
    # A minute without trades inside a closed bucket does not make it incomplete.
    gap = row(T0, "1", "1", "1", "1", "1", "1", 4, last=T0 + timedelta(minutes=4))
    later = row(T0 + timedelta(minutes=5), "1", "1", "1", "1", "1", "1", 1)
    a, b = market_api.shape_candles([gap, later], 5)
    assert (a["complete"], a["minutes"], b["complete"]) == (True, 4, False)


def test_equal_volume_poc_uses_lowest_price_and_missing_footprint_gives_null():
    profiles = market_api.group_profiles([
        {"bucket": T0, "price": Decimal("12"), "volume": Decimal("5")},
        {"bucket": T0, "price": Decimal("10"), "volume": Decimal("5")},
    ])
    later = T0 + timedelta(minutes=5)
    a, b = market_api.shape_candles([row(T0, "1", "1", "1", "1", "1", "1", 5),
                                     row(later, "1", "1", "1", "1", "1", "1", 5)], 5, profiles)
    assert a["poc"] == "10" and b["poc"] is None


@pytest.mark.parametrize("symbol", ["btcusdt", "BTC-USDT", "", "A" * 31])
def test_invalid_symbol_rejected(symbol):
    with pytest.raises(HTTPException):
        market_api.validate_symbol(symbol)


def test_timeframe_and_limit_bounds():
    assert market_api.validate_timeframe("4h") == 240
    for bad in ("2m", "1w", None):
        with pytest.raises(HTTPException):
            market_api.validate_timeframe(bad)
    for bad in (0, 1001, "x"):
        with pytest.raises(HTTPException):
            market_api.bounded(bad, 1000)


def test_history_end_is_minute_aligned_and_closed():
    now = T0 + timedelta(minutes=10, seconds=30)
    latest = T0 + timedelta(minutes=9)
    assert market_api.history_end(None, now) == latest
    ms = int(latest.timestamp() * 1000)
    assert market_api.history_end(ms, now) == latest
    assert market_api.history_end(ms - 3_600_000, now) == latest - timedelta(hours=1)
    # The open minute, a future minute, unaligned or negative stamps are refused.
    for bad in (ms + 60_000, ms + 10**15, ms - 1, ms + 30_000, -60_000):
        with pytest.raises(HTTPException) as err:
            market_api.history_end(bad, now)
        assert err.value.status_code == 400


@pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"), reason="needs POSTGRES_DSN")
def test_endpoints_against_postgres():
    import asyncpg
    from fastapi.testclient import TestClient

    schema = "market_api_" + uuid.uuid4().hex[:8]
    dsn = os.environ["POSTGRES_DSN"]
    state = {}

    async def setup():
        con = await asyncpg.connect(dsn)
        await con.execute(f"""
          CREATE SCHEMA {schema};
          CREATE TABLE {schema}.candles_1m(symbol text, ts timestamptz, open numeric, high numeric,
            low numeric, close numeric, buy_volume numeric, sell_volume numeric, delta numeric,
            trade_count integer, poc_price numeric, quality_status text NOT NULL DEFAULT 'GOOD',
            quality_reasons jsonb NOT NULL DEFAULT '[]', PRIMARY KEY(symbol, ts));
          CREATE TABLE {schema}.archive_compaction_manifests(symbol text, archive_date date, status text,
            derived_candles bigint, PRIMARY KEY(symbol, archive_date));
          CREATE TABLE {schema}.footprint_1m(symbol text, ts timestamptz, price numeric,
            buy_volume numeric, sell_volume numeric, delta numeric, volume numeric,
            buy_count integer, sell_count integer, PRIMARY KEY(symbol, ts, price));
          CREATE TABLE {schema}.instruments(symbol text PRIMARY KEY, status text, tick_size numeric);
          INSERT INTO {schema}.instruments VALUES ('BTCUSDT','ACTIVE',0.1);
          CREATE TABLE {schema}.nodes(node_id text PRIMARY KEY, hostname text, last_seen timestamptz,
            cpu_pct double precision, ram_pct double precision, disk_free bigint, assigned_symbols integer);
          INSERT INTO {schema}.nodes VALUES ('n1','h',now(),1.5,2.5,100,4);
          CREATE TABLE {schema}.ohlcv_1m(symbol text, ts timestamptz, open numeric, high numeric, low numeric,
            close numeric, volume numeric, turnover numeric, PRIMARY KEY(symbol, ts));
          -- SOLUSDT has only exchange klines (overview, history). BTCUSDT's kline at
          -- 00:00 loses to the GOOD trade candle of the same minute (grid.minute_source).
          INSERT INTO {schema}.ohlcv_1m VALUES ('SOLUSDT','2026-01-01 00:00+00',1,1,1,100,1,10),
            ('SOLUSDT','2026-01-02 00:00+00',1,1,1,110,1,5),('SOLUSDT','2026-01-02 00:01+00',1,1,1,121,1,7),
            ('BTCUSDT','2026-01-01 00:00+00',1,1,1,1,1,10);
          CREATE TABLE {schema}.derivatives_metrics(symbol text, ts timestamptz, open_interest numeric,
            funding_rate numeric, mark_price numeric, index_price numeric, basis numeric,
            extra jsonb NOT NULL DEFAULT '{{}}', PRIMARY KEY(symbol, ts));
          INSERT INTO {schema}.derivatives_metrics VALUES
            ('BTCUSDT','2026-01-02 00:00+00',50,0.0001,120,119,NULL,'{{"premium_index":"0.001"}}');
        """)
        # 11 minutes 00:00..00:10; minute i trades at 100+i, footprint at 100+i.
        for i in range(11):
            ts = T0 + timedelta(minutes=i)
            await con.execute(f"INSERT INTO {schema}.candles_1m VALUES ('BTCUSDT',$1,$2,$3,$4,$5,1,2,-1,3,$2,'GOOD')",
                              ts, 100 + i, 101 + i, 99 + i, 100.5 + i)
            await con.execute(f"INSERT INTO {schema}.footprint_1m VALUES ('BTCUSDT',$1,$2,1,2,-1,$3,1,1)",
                              ts, 100 + i, 3 if i != 2 else 30)
        old = T0 - timedelta(days=8)
        await con.execute(f"INSERT INTO {schema}.candles_1m VALUES ('BTCUSDT',$1,1,1,1,1,1,2,-1,3,1,'GOOD')", old)
        await con.execute(f"INSERT INTO {schema}.footprint_1m VALUES ('BTCUSDT',$1,1,1,2,-1,3,1,1)", old)
        # Compacted history: the 8-day-old day keeps its POC through its hourly profile.
        from grid.footprint_compaction import SCHEMA as COMPACTION
        await con.execute(f"SET search_path={schema}")
        for sql in COMPACTION:
            await con.execute(sql)
        await con.execute("INSERT INTO footprint_profile_1h VALUES ('BTCUSDT',$1,1,1,2,3,1,1,1)", old)
        # A day inside the raw window whose minutes retention has already deleted.
        await con.execute("INSERT INTO candles_1m VALUES ('BTCUSDT',$1,7,7,7,7,1,2,-1,3,7,'GOOD')", T0 - timedelta(days=2))
        await con.execute("INSERT INTO footprint_profile_1h VALUES ('BTCUSDT',$1,7,1,2,3,1,1,1)", T0 - timedelta(days=2))
        await con.execute("""INSERT INTO volume_profile_1d(symbol,day,poc,vah,val,volume,buy_volume,sell_volume,
          value_area_volume,price_levels,raw_rows,raw_minutes,profile_rows)
          VALUES ('BTCUSDT',$1,1,1,1,3,1,2,3,1,1,1,1)""", old.date())
        await con.close()

    async def analysis_state():
        con = await asyncpg.connect(dsn, server_settings={"search_path": schema})
        await con.execute("""CREATE TABLE history_analysis_state(symbol text PRIMARY KEY,
          analyzed_through timestamptz NOT NULL, minutes bigint NOT NULL DEFAULT 0, frontier timestamptz,
          frontier_reason text, updated_at timestamptz NOT NULL DEFAULT now())""")
        through = datetime(2026, 1, 2, 0, 1, tzinfo=timezone.utc)
        await con.execute("INSERT INTO history_analysis_state VALUES ('BTCUSDT',$1,1441,NULL,'archive_pending',now()),"
                          "('ETHUSDT',$2,5,$1,'recent_minutes',now())", through, through - timedelta(minutes=1))
        await con.close()

    async def teardown():
        con = await asyncpg.connect(dsn)
        await con.execute(f"DROP SCHEMA {schema} CASCADE")
        await con.close()

    old_day = (T0 - timedelta(days=8)).date().isoformat()
    asyncio.run(setup())
    try:
        @asynccontextmanager
        async def lifespan(_app):
            state["pool"] = await asyncpg.create_pool(dsn, server_settings={"search_path": schema})
            yield
            await state["pool"].close()

        def authenticate(token):
            if token != "t":
                raise HTTPException(401, "bad token")

        app = FastAPI(lifespan=lifespan)
        app.include_router(market_api.build_router(lambda: state["pool"], authenticate))
        with TestClient(app) as client:
            assert client.get("/market/v1/instruments").status_code == 401
            h = {"x-grid-token": "t"}
            assert client.get("/market/v1/instruments", headers=h).json()["instruments"] == [
                {"symbol": "BTCUSDT", "status": "ACTIVE", "tick_size": "0.1"}]
            body = client.get("/market/v1/candles", params={"symbol": "BTCUSDT", "timeframe": "5m", "limit": 3},
                              headers=h).json()
            c = body["candles"]
            assert [x["t"] for x in c] == [int((T0 + timedelta(minutes=m)).timestamp() * 1000) for m in (0, 5, 10)]
            assert [x["complete"] for x in c] == [True, True, False]
            assert (c[0]["o"], c[0]["h"], c[0]["l"], c[0]["c"]) == ("100", "105", "99", "104.5")
            assert c[0]["v"] == "15" and c[0]["delta"] == "-5"
            assert c[0]["poc"] == "102"  # 30 volume at minute 2
            assert c[1]["poc"] == "105"  # equal volumes: lowest price
            daily = client.get("/market/v1/candles", params={"symbol": "BTCUSDT", "timeframe": "1d", "limit": 9},
                               headers=h).json()["candles"]
            # Hourly rows without a verified daily record are not served.
            assert [x["poc"] for x in daily] == ["1", None, "102"]
            levels = client.get("/market/v1/volume-profile", params={"symbol": "BTCUSDT"}, headers=h).json()["days"]
            assert [(x["day"], x["poc"], x["vah"], x["val"], x["stale"]) for x in levels] == [
                (old_day, "1", "1", "1", False)]
            # poc=0 skips the profile queries: same candles, no rolled-up POC.
            bare = client.get("/market/v1/candles", params={"symbol": "BTCUSDT", "timeframe": "5m", "limit": 3,
                                                            "poc": "0"}, headers=h).json()["candles"]
            assert [x["poc"] for x in bare] == [None, None, None]
            assert [{k: v for k, v in x.items() if k != "poc"} for x in bare] == [
                {k: v for k, v in x.items() if k != "poc"} for x in c]
            explicit = client.get("/market/v1/candles", params={"symbol": "BTCUSDT", "timeframe": "5m", "limit": 3,
                                                                "poc": "1"}, headers=h).json()["candles"]
            assert explicit == c
            # History scroll: end_ms pages back to the bucket of the newest minute <= end_ms.
            older = client.get("/market/v1/candles", params={
                "symbol": "BTCUSDT", "timeframe": "5m", "limit": 3,
                "end_ms": int((T0 + timedelta(minutes=7)).timestamp() * 1000)}, headers=h).json()["candles"]
            assert older == c[:2]
            assert client.get("/market/v1/candles", params={"symbol": "BTCUSDT", "end_ms": -1},
                              headers=h).status_code == 400
            one_bare = client.get("/market/v1/candles", params={"symbol": "BTCUSDT", "limit": 2, "poc": "0"},
                                  headers=h).json()["candles"]
            assert [x["poc"] for x in one_bare] == [x["poc"] for x in client.get(
                "/market/v1/candles", params={"symbol": "BTCUSDT", "limit": 2}, headers=h).json()["candles"]]
            for bad in ("2", "true", "", "-1"):
                assert client.get("/market/v1/candles", params={"symbol": "BTCUSDT", "poc": bad},
                                  headers=h).status_code == 400
            last2 = client.get("/market/v1/candles", params={"symbol": "BTCUSDT", "timeframe": "5m", "limit": 2},
                               headers=h).json()["candles"]
            assert [x["t"] for x in last2] == [x["t"] for x in c[1:]]
            one = client.get("/market/v1/candles", params={"symbol": "BTCUSDT", "limit": 2}, headers=h).json()
            assert [x["o"] for x in one["candles"]] == ["109", "110"]
            fp = client.get("/market/v1/footprint", params={"symbol": "BTCUSDT", "minutes": 2}, headers=h).json()
            assert [r["price"] for r in fp["rows"]] == ["109", "110"]
            grouped = client.get("/market/v1/footprint", params={"symbol": "BTCUSDT", "minutes": 2,
                                 "group_by_price": "true"}, headers=h).json()["rows"]
            assert grouped == list(reversed(fp["rows"]))
            assert client.get("/market/v1/candles", params={"symbol": "x"}, headers=h).status_code == 400
            empty = client.get("/market/v1/candles", params={"symbol": "ETHUSDT"}, headers=h).json()
            assert empty["candles"] == []
            window = client.get("/market/v1/footprint", params={"symbol": "BTCUSDT",
                                "start_ms": int(T0.timestamp() * 1000), "end_ms": int(T0.timestamp() * 1000) + 120_000},
                                headers=h).json()["rows"]
            assert [r["price"] for r in window] == ["100", "101"]
            assert client.get("/market/v1/footprint", params={"symbol": "BTCUSDT", "start_ms": 5, "end_ms": 4},
                              headers=h).status_code == 400
            d = client.get("/market/v1/derivatives", params={"symbol": "BTCUSDT"}, headers=h).json()["rows"]
            assert (d[0]["oi"], d[0]["mark"], d[0]["premium"]) == ("50", "120", "0.001")
            ov = client.get("/market/v1/overview", params={"symbols": "SOLUSDT,ETHUSDT,BTCUSDT"},
                            headers=h).json()["symbols"]
            sol = next(o for o in ov if o["symbol"] == "SOLUSDT")
            assert (sol["last"], sol["change_24h"], sol["turnover_24h"]) == ("121", "0.21", "12")  # 121 vs 100 at 24h earlier
            # M-1: the last price follows the shared minute source, so trade candles count.
            btc = next(o for o in ov if o["symbol"] == "BTCUSDT")
            assert (btc["last"], btc["t"], btc["oi"]) == ("110.5", int((T0 + timedelta(minutes=10)).timestamp() * 1000), "50")
            assert next(o for o in ov if o["symbol"] == "ETHUSDT")["last"] is None
            nodes = client.get("/market/v1/nodes", headers=h).json()["nodes"]
            assert [n["node_id"] for n in nodes] == ["n1"] and nodes[0]["assigned_symbols"] == 4
            # History window ending at a chosen closed minute.
            end = int(datetime(2026, 1, 2, 0, 1, tzinfo=timezone.utc).timestamp() * 1000)
            hist = client.get("/market/v1/history", params={"symbol": "SOLUSDT", "minutes": 2, "end_ms": end},
                              headers=h).json()
            assert (hist["schema"], hist["start_ms"], hist["end_ms"]) == (
                "math.backtest.market-history.v2", end - 60_000, end)
            assert [(c["close"], c["quality"]) for c in hist["candles_1m"]] == [("110", "KLINE"), ("121", "KLINE")]
            v1 = client.get("/market/v1/history", params={"symbol": "SOLUSDT", "minutes": 2, "end_ms": end,
                                                          "schema": "v1"}, headers=h).json()
            assert v1["schema"] == "math.backtest.market-history.v1" and "quality" not in v1["candles_1m"][0]
            assert client.get("/market/v1/history", params={"symbol": "SOLUSDT", "end_ms": end, "schema": "v9"},
                              headers=h).status_code == 400
            for bad in (end + 1, int(datetime.now(timezone.utc).timestamp() * 1000) // 60_000 * 60_000, 0):
                assert client.get("/market/v1/history", params={"symbol": "BTCUSDT", "end_ms": bad},
                                  headers=h).status_code == 400
            assert client.get("/market/v1/history", params={"symbol": "BTCUSDT", "end_ms": end}).status_code == 401
            # History-analysis progress: empty until the job creates its table.
            assert client.get("/market/v1/history-analysis").status_code == 401
            assert client.get("/market/v1/history-analysis", headers=h).json() == {"api": "grid.market.v1", "rows": []}
            asyncio.run(analysis_state())
            rows = client.get("/market/v1/history-analysis", headers=h).json()["rows"]
            assert [(r["symbol"], r["analyzed_through"], r["minutes"], r["frontier"], r["frontier_reason"])
                    for r in rows] == [("BTCUSDT", end, 1441, None, "archive_pending"),
                                       ("ETHUSDT", end - 60_000, 5, end, "recent_minutes")]
            assert type(rows[0]["updated_at"]) is int
            only = client.get("/market/v1/history-analysis", params={"symbol": "ETHUSDT"}, headers=h).json()["rows"]
            assert [r["symbol"] for r in only] == ["ETHUSDT"]
            assert client.get("/market/v1/history-analysis", params={"symbol": "x"}, headers=h).status_code == 400
    finally:
        asyncio.run(teardown())


def test_research_results_read_only(tmp_path):
    import sqlite3
    from fastapi.testclient import TestClient

    db = tmp_path / "research_results.sqlite3"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE research_results(run_id TEXT, symbol TEXT, strategy_id TEXT,"
                " strategy_version TEXT, created_at REAL, metrics TEXT)")
    con.executemany("INSERT INTO research_results VALUES(?,?,?,?,?,?)", [
        ("r1", "BTCUSDT", "s", "1", 1.0, '{"sharpe": 1.5}'),
        ("r2", "BTCUSDT", "s", "1", 2.0, "not json"),
        ("r3", "ETHUSDT", "s", "1", 3.0, "{}")])
    con.commit(); con.close()

    def authenticate(token):
        if token != "t":
            raise HTTPException(401, "bad token")

    app = FastAPI()
    app.include_router(market_api.build_router(lambda: None, authenticate, results_path=str(db)))
    client = TestClient(app)
    h = {"x-grid-token": "t"}
    assert client.get("/market/v1/research", params={"symbol": "BTCUSDT"}).status_code == 401
    rows = client.get("/market/v1/research", params={"symbol": "BTCUSDT"}, headers=h).json()["results"]
    assert [r["run_id"] for r in rows] == ["r2", "r1"]
    assert rows[0]["metrics"] is None and rows[1]["metrics"] == {"sharpe": 1.5}
    assert client.get("/market/v1/research", params={"symbol": "BTCUSDT", "limit": 1},
                      headers=h).json()["results"][0]["run_id"] == "r2"
    missing = FastAPI()
    missing.include_router(market_api.build_router(lambda: None, authenticate,
                                                   results_path=str(tmp_path / "none.sqlite3")))
    assert TestClient(missing).get("/market/v1/research", params={"symbol": "BTCUSDT"},
                                   headers=h).json()["results"] == []
    assert not (tmp_path / "none.sqlite3").exists()


def test_research_store_comes_only_from_explicit_configuration(tmp_path, monkeypatch):
    """Backtests belong to Math: Grid never imports a backtest engine to locate
    results; it serves only an explicitly configured read-only store."""
    import sqlite3
    from fastapi.testclient import TestClient

    db = tmp_path / "configured.sqlite3"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE research_results(run_id TEXT, symbol TEXT, strategy_id TEXT,"
                " strategy_version TEXT, created_at REAL, metrics TEXT)")
    con.execute("INSERT INTO research_results VALUES('m1','BTCUSDT','s','1',1.0,'{}')")
    con.commit(); con.close()

    app = FastAPI()
    app.include_router(market_api.build_router(lambda: None, lambda token: None))
    client = TestClient(app)
    monkeypatch.delenv(market_api.RESULTS_PATH_ENV, raising=False)
    assert client.get("/market/v1/research", params={"symbol": "BTCUSDT"}).json()["results"] == []
    monkeypatch.setenv(market_api.RESULTS_PATH_ENV, str(db))
    assert [r["run_id"] for r in client.get("/market/v1/research",
                                            params={"symbol": "BTCUSDT"}).json()["results"]] == ["m1"]
    assert "backtest" not in market_api.build_router.__code__.co_names


def test_live_route_without_hub_refuses():
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    app = FastAPI()
    app.include_router(market_api.build_router(lambda: None, lambda token: None))
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/market/v1/live?symbols=BTCUSDT") as ws:
                ws.receive_json()
    assert exc.value.code == 4503


def test_coordinator_serves_market_api_routes():
    from grid.coordinator import app

    paths = set(app.openapi()["paths"])
    for name in ("instruments", "candles", "footprint", "derivatives", "overview", "nodes", "research",
                 "history", "history-analysis", "volume-profile"):
        assert "/market/v1/" + name in paths


def test_pocs_are_read_newest_first_within_the_budget_and_closed_ones_once(monkeypatch):
    import asyncio
    clock, asked, step = [0.0], [], timedelta(hours=1)
    monkeypatch.setattr(market_api.time, "monotonic", lambda: clock[0])
    fixed = datetime.now(timezone.utc).replace(minute=30, second=0, microsecond=0)         # mid-hour: the wall clock must not
                                                                                            # decide whether the last closed hour has settled

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz)

    monkeypatch.setattr(market_api, "datetime", Clock)
    end = fixed.replace(minute=0) + step                                                    # the newest hour is open
    hours = [end - step * k for k in range(24, 0, -1)]

    class Con:
        async def fetch(self, sql, symbol, width, lo, hi):
            asked.append((round((end - hi) / step), round((end - lo) / step)))
            clock[0] += 1.0
            return [{"bucket": b, "price": Decimal(hours.index(b) + 1), "volume": Decimal(1)} for b in hours if lo <= b < hi and b != hours[20]]

    async def go(cache):
        return await market_api.fetch_pocs(Con(), "q", "BTCUSDT", step, hours[0], end, cache, 1.5)

    cache = {}
    first = asyncio.run(go(cache))
    assert asked == [(0, 6), (6, 12)] and set(first) == set(hours[12:]) - {hours[20]}      # two chunks fit the budget
    second = asyncio.run(go(cache))
    assert asked[2:] == [(0, 1), (12, 18)]                                                # only the open hour and what was missing
    assert set(second) == set(hours[6:]) - {hours[20]}
    asyncio.run(go(cache))
    clock[0] += market_api.POC_TTL + 1
    stale = asyncio.run(go(cache))
    assert set(stale) == set(hours) - {hours[20]}                                          # an old value stays until it is read again
    assert all(list(stale[b]) == [Decimal(hours.index(b) + 1)] for b in stale)


def test_long_candles_are_read_in_parts_once_and_a_broken_reading_keeps_what_it_has(monkeypatch):
    day, clock, read, broken = timedelta(days=1), [0.0], [], [True]
    latest = [T0 + timedelta(hours=5)]
    monkeypatch.setattr(market_api.time, "monotonic", lambda: clock[0])

    class Con:
        async def fetchval(self, sql, symbol, bound):
            return min(latest[0], bound)

    async def rows(con, symbol, step, count, end=None, latest=None):
        if latest is None:
            latest = await con.fetchval("", symbol, market_api._FAR_FUTURE)
        last = market_api._bucket_start(latest, step)
        await asyncio.sleep(0)
        if broken[0] and len(read) == 3:
            raise TimeoutError
        if count != 2:
            read.append(count)
        return [{"bucket": last - step * k} for k in range(count - 1, -1, -1)]

    monkeypatch.setattr(market_api, "fetch_candle_rows", rows)
    cache = {}
    ask = lambda count: market_api.fetch_candle_rows_cached(Con(), "BTCUSDT", day, count, cache)

    async def together(*counts):
        return await asyncio.gather(*map(ask, counts))

    def whole(answers, *counts):
        last = market_api._bucket_start(latest[0], day)
        assert [[r["bucket"] for r in a] for a in answers] == [[last - day * k for k in range(n - 1, -1, -1)] for n in counts]

    with pytest.raises(TimeoutError):
        asyncio.run(ask(1000))
    broken[0] = False
    cache = {k: v for k, v in cache.items() if k[0] != "lock"}
    whole(asyncio.run(together(1000, 1000, 300, 3)), 1000, 1000, 300, 3)
    assert sum(read) >= 998 and len(read) == (998 + 59) // 60 + (sum(read) > 60 * ((998 + 59) // 60))   # every part once
    done = len(read)
    cache = {k: v for k, v in cache.items() if k[0] != "lock"}
    clock[0] += market_api.CLOSED_BUCKETS_TTL + 1
    whole(asyncio.run(together(1000)), 1000)
    assert len(read) == done + 1                              # only the newest part is read again
    latest[0] += day
    cache = {k: v for k, v in cache.items() if k[0] != "lock"}
    whole(asyncio.run(together(1000)), 1000)
    assert len(read) == done + 2


def test_profiles_are_left_for_the_next_request_when_the_time_is_spent():
    class Con:
        async def fetch(self, *args):
            raise AssertionError("no time left")

    for left in (0, -3.0):
        assert asyncio.run(market_api.fetch_pocs(Con(), "q", "BTCUSDT", timedelta(hours=1), T0, T0 + timedelta(days=1), {}, left)) == {}
