"""Holes inside a finished candle history are fetched again; finished archive scans repeat."""
from datetime import datetime, timedelta, timezone

from grid import market_backfill
from grid.archive_discovery_service import claim_discovery, seed_discovery
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
MS = int(T0.timestamp() * 1000)


def test_holes_are_filled_without_touching_stored_candles(env, monkeypatch):
    loop, pool = env

    async def page(base_url, symbol, interval="1", end_ms=None, limit=1000):
        last = min(end_ms - MS, 9_999 * 60_000) // 60_000
        return [[str(MS + m * 60_000), "7", "7", "7", "7", "1", "7"] for m in range(last, max(-1, last - limit), -1)
                if m != 2500]  # the exchange itself has no candle for this minute
    monkeypatch.setattr(market_backfill, "fetch_kline_page", page)

    async def go():
        keep = [m for m in range(3000) if m != 10 and not 100 <= m < 2300 and m != 2500]
        await pool.executemany("""INSERT INTO ohlcv_1m(symbol,ts,open,high,low,close,volume,turnover)
          VALUES('BTCUSDT',$1,5,5,5,5,1,5)""", [(T0 + timedelta(minutes=m),) for m in keep])
        assert await market_backfill.repair_missing_minutes(pool, "x", pause=0) == {}  # history still loading
        await pool.execute("INSERT INTO market_backfill_state(symbol,timeframe,status) VALUES('BTCUSDT','1','done')")
        assert await market_backfill.repair_missing_minutes(pool, "x", pause=0) == {"BTCUSDT": (2202, 1)}
        assert await market_backfill.missing_ranges(pool, "BTCUSDT") == [(MS + 2500 * 60_000,) * 2]
        assert await pool.fetchval("SELECT count(*) FROM ohlcv_1m WHERE close=5") == len(keep)
    loop.run_until_complete(go())


def test_finished_archive_scan_is_repeated_later(env):
    loop, pool = env

    async def go():
        await seed_discovery(pool, ["BTCUSDT"])
        assert (await claim_discovery(pool))["symbol"] == "BTCUSDT"
        await pool.execute("UPDATE trade_archive_discovery SET status='done'")
        await seed_discovery(pool, ["BTCUSDT"])
        assert await claim_discovery(pool) is None
        await pool.execute("UPDATE trade_archive_discovery SET last_scan_at=now()-interval '1 day'")
        await seed_discovery(pool, ["BTCUSDT"])
        assert (await claim_discovery(pool))["symbol"] == "BTCUSDT"
    loop.run_until_complete(go())
