"""Downloaded history runs through the live analysis pipeline, in order, up to a settled frontier."""
import asyncio
import math
import os
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from grid.history_analysis import HistoryAnalysis

DAY1 = date(2024, 3, 1)
NOW = datetime(2024, 3, 10, tzinfo=timezone.utc)
SYMBOL = "BTCUSDT"


def at(day, minute=0):
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(minutes=minute)


@pytest.fixture
def env():
    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        pytest.skip("POSTGRES_DSN required for history analysis test")
    import asyncpg
    from grid.db import Database
    from grid.migrations import apply_migrations
    from grid.retention import ensure_retention_schema
    from grid.runtime_gate import ensure_runtime_gate, set_runtime_state

    schema = "history_" + uuid.uuid4().hex[:10]
    loop = asyncio.new_event_loop()

    async def setup():
        admin = await asyncpg.connect(dsn)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        await admin.close()

        async def search_path(conn):
            await conn.execute(f'SET search_path TO "{schema}"')
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4, setup=search_path)
        db = Database(); db.pool = pool
        await db.ensure_schema()
        await apply_migrations(pool)
        await ensure_retention_schema(pool)
        await ensure_runtime_gate(pool)
        await set_runtime_state(pool, "ACTIVE", "test")
        return pool

    pool = loop.run_until_complete(setup())
    yield loop, pool

    async def teardown():
        await pool.close()
        admin = await asyncpg.connect(dsn)
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()
    loop.run_until_complete(teardown())
    loop.close()


async def seed_day(pool, day, quality="ARCHIVE", manifest="VERIFIED", archive="done", minutes=1440):
    rows = []
    for m in range(minutes):
        ts = at(day, m)
        # A slow wave: highs and lows of earlier hours get revisited and crossed.
        price = 100 + 5 * math.sin((day.toordinal() * 1440 + m) / 180)
        rows.append((SYMBOL, ts, price, price + .2, price - .2, price + .05, 1, 1, 0, 3, round(price, 1), quality))
    await pool.executemany("""INSERT INTO candles_1m(symbol,ts,open,high,low,close,buy_volume,sell_volume,
      delta,trade_count,poc_price,quality_status,quality_reasons) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,'[]'::jsonb)""",
                           rows)
    if quality == "ARCHIVE":
        await pool.execute("""INSERT INTO trade_archive_backfill(symbol,archive_date,status) VALUES($1,$2,$3)""",
                           SYMBOL, day, archive)
        if manifest:
            await pool.execute("""INSERT INTO archive_compaction_manifests(symbol,archive_date,source_sha256,
              source_rows,derived_candles,derived_footprint_rows,status) VALUES($1,$2,'x',1,1,1,$3)""",
                               SYMBOL, day, manifest)


async def counts(pool):
    return dict(await pool.fetchrow("""SELECT
      (SELECT count(*) FROM market_features_1m) features,
      (SELECT count(*) FILTER (WHERE eligible) FROM market_features_1m) eligible,
      (SELECT count(*) FROM historical_levels) levels,
      (SELECT count(*) FROM level_events) level_events,
      (SELECT count(*) FROM poc_lifecycle) pocs,
      (SELECT count(*) FROM poc_lifecycle WHERE first_touch_ts IS NOT NULL) touched"""))


TEST_LOCK = 0x7E570000 + os.getpid() % 0xFFFF


def analysis(pool):
    # Own lock key: other test runs on the same server may hold the fleet lock.
    return HistoryAnalysis(pool, lock_key=TEST_LOCK)

def test_failed_partial_archive_is_not_analyzed_before_retry(env):
    loop,pool=env
    async def scenario():
        await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')",SYMBOL)
        await seed_day(pool,DAY1,archive='failed',minutes=2)
        result=await analysis(pool).run_once(NOW)
        assert result[SYMBOL]==(0,'archive_pending')
        assert (await counts(pool))['features']==0
        await pool.execute("UPDATE trade_archive_backfill SET status='done'")
        assert (await analysis(pool).run_once(NOW))[SYMBOL][0]==2
    loop.run_until_complete(scenario())


def test_rediscovered_failed_archive_gets_a_new_retry_budget(env,monkeypatch):
    from grid import archive_discovery_service as discovery
    from grid.archive_job_queue import claim_archive_job
    loop,pool=env
    async def listing(*args):return {'dates':[DAY1],'mode':'LISTING','status':'READY'}
    monkeypatch.setattr(discovery,'list_symbol_archives',listing)
    async def scenario():
        await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')",SYMBOL)
        await pool.execute("INSERT INTO trade_archive_backfill(symbol,archive_date,status,attempts) VALUES($1,$2,'failed',5)",SYMBOL,DAY1)
        await discovery.scan_symbol(pool,'https://fixture.invalid',SYMBOL)
        assert await claim_archive_job(pool) is not None
    loop.run_until_complete(scenario())


def test_history_is_analyzed_in_order_up_to_the_settled_frontier(env):
    loop, pool = env
    run = loop.run_until_complete

    async def seed():
        await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')", SYMBOL)
        await seed_day(pool, DAY1)
        await seed_day(pool, DAY1 + timedelta(days=1))
        await seed_day(pool, DAY1 + timedelta(days=2), archive="queued", manifest=None)
    run(seed())

    result = run(analysis(pool).run_once(NOW))
    assert result[SYMBOL] == (2880, "archive_pending")
    c = run(counts(pool))
    # Verified archive minutes are eligible (the first minute has no history yet).
    assert c["features"] == 2880 and c["eligible"] == 2880
    assert c["levels"] > 0 and c["level_events"] > 0 and c["touched"] > 0
    state = run(pool.fetchrow("SELECT * FROM history_analysis_state WHERE symbol=$1", SYMBOL))
    assert state["analyzed_through"] == at(DAY1, 2879) and state["frontier"] == at(DAY1 + timedelta(days=2))
    source = run(pool.fetchval("SELECT features->>'source' FROM market_features_1m LIMIT 1"))
    assert source == "ARCHIVE"

    # The third day lands without a verified manifest: analyzed, but not eligible.
    run(pool.execute("UPDATE trade_archive_backfill SET status='done' WHERE archive_date=$1", DAY1 + timedelta(days=2)))
    # A fresh instance resumes from the durable cursor (as after a restart).
    result = run(analysis(pool).run_once(NOW))
    assert result[SYMBOL] == (1440, "recent_minutes")
    c2 = run(counts(pool))
    assert c2["features"] == 4320 and c2["eligible"] == 2880
    assert run(analysis(pool).run_once(NOW))[SYMBOL] == (0, "recent_minutes")


def test_live_minutes_and_pause_bound_the_replay(env):
    loop, pool = env
    run = loop.run_until_complete
    from grid.runtime_gate import set_runtime_state

    async def seed():
        await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')", SYMBOL)
        await seed_day(pool, DAY1, minutes=600)
        await seed_day(pool, DAY1 + timedelta(days=1), quality="GOOD", minutes=10)
    run(seed())

    run(set_runtime_state(pool, "STOPPED", "test"))
    assert run(analysis(pool).run_once(NOW)) == {}
    run(set_runtime_state(pool, "ACTIVE", "test"))
    result = run(analysis(pool).run_once(NOW))
    # The live pipeline owns the symbol from its first live minute on.
    assert result[SYMBOL] == (600, "live_pipeline")


def test_unfinished_discovery_waits(env):
    loop, pool = env
    run = loop.run_until_complete

    async def seed():
        await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'running')", SYMBOL)
        await seed_day(pool, DAY1, minutes=10)
    run(seed())
    assert run(analysis(pool).run_once(NOW))[SYMBOL] == (0, "archive_discovery_running")


def test_math_history_takes_candles_when_klines_are_missing(env):
    """Without REST klines for a window, Math still gets the stored trade candles."""
    loop, pool = env
    run = loop.run_until_complete
    from grid.compute_history import build_market_history

    async def seed():
        await seed_day(pool, DAY1, minutes=5)
        await seed_day(pool, DAY1 + timedelta(days=1), manifest=None, minutes=5)
        # Exchange klines for minute 1 of both days (grid.minute_source precedence):
        # the verified archive candle beats it, the kline beats an unverified one.
        for day in (DAY1, DAY1 + timedelta(days=1)):
            await pool.execute("""INSERT INTO ohlcv_1m(symbol,ts,open,high,low,close,volume,turnover)
              VALUES($1,$2,1,2,0.5,1.5,7,10)""", SYMBOL, at(day, 1))
    run(seed())
    start = int(at(DAY1).timestamp() * 1000)
    doc = run(build_market_history(pool, SYMBOL, start, start + 4 * 60_000))
    candles = doc["candles_1m"]
    assert [c["open_time"] for c in candles] == [start + i * 60_000 for i in range(5)]
    assert candles[1]["volume"] == "2" and "turnover" not in candles[1]
    assert {c["quality"] for c in candles} == {"ARCHIVE_VERIFIED"}
    nxt = start + 86_400_000
    doc = run(build_market_history(pool, SYMBOL, nxt, nxt + 4 * 60_000))
    candles = doc["candles_1m"]
    assert candles[1]["volume"] == "7" and candles[1]["turnover"] == "10" and candles[1]["quality"] == "KLINE"
    assert candles[0]["volume"] == "2" and "turnover" not in candles[0] and candles[0]["quality"] == "DEGRADED"


def test_materialization_slots_cap_concurrent_archive_writes(env):
    """Only `slots` archive days are written at once across all workers."""
    loop, pool = env
    from grid import archive_worker
    archive_worker.SLOT_WAIT_SECONDS = 0.01
    active = peak = 0

    async def job():
        nonlocal active, peak
        async with archive_worker.materialize_slot(pool, slots=2):
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
    async def all_jobs():
        await asyncio.gather(*(job() for _ in range(5)))
    loop.run_until_complete(all_jobs())
    assert peak == 2


def test_verified_day_minutes_without_trades_become_quiet_candles(env):
    """Inside a verified archive day a minute with no candle had no trades: flat, flagged."""
    loop, pool = env
    run = loop.run_until_complete
    from grid.compute_history import build_market_history

    async def seed():
        await seed_day(pool, DAY1, minutes=5)
        await seed_day(pool, DAY1 + timedelta(days=1), manifest=None, minutes=5)
        await pool.execute("DELETE FROM candles_1m WHERE symbol=$1 AND ts=ANY($2::timestamptz[])", SYMBOL,
                           [at(DAY1, 2), at(DAY1 + timedelta(days=1), 2)])
    run(seed())
    start = int(at(DAY1).timestamp() * 1000)
    doc = run(build_market_history(pool, SYMBOL, start, start + 6 * 60_000))
    by_time = {c["open_time"]: c for c in doc["candles_1m"]}
    quiet = by_time[start + 2 * 60_000]
    assert quiet["quiet"] is True and quiet["volume"] == "0"
    assert quiet["open"] == quiet["high"] == quiet["low"] == quiet["close"] == by_time[start + 60_000]["close"]
    # Minutes after the last trade of a verified day are quiet too.
    assert by_time[start + 6 * 60_000]["quiet"] is True
    assert sum(1 for c in doc["candles_1m"] if not c.get("quiet")) == 4
    # An unverified day: the missing minute stays missing.
    nxt = int(at(DAY1 + timedelta(days=1)).timestamp() * 1000)
    doc = run(build_market_history(pool, SYMBOL, nxt, nxt + 4 * 60_000))
    assert [c["open_time"] for c in doc["candles_1m"]] == [nxt + i * 60_000 for i in (0, 1, 3, 4)]


def test_a_replay_notices_that_another_process_went_on(env):
    """The state kept in memory is rebuilt when the stored cursor has moved."""
    loop, pool = env
    run = loop.run_until_complete

    async def seed(day):
        await seed_day(pool, day, minutes=600)
    run(pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')", SYMBOL))
    run(seed(DAY1))
    first, second = analysis(pool), analysis(pool)
    assert run(first.run_once(NOW))[SYMBOL][0] == 600
    run(seed(DAY1 + timedelta(days=1)))
    # 840 quiet minutes of the first day, then the second day.
    assert run(second.run_once(NOW))[SYMBOL][0] == 1440
    assert run(first.run_once(NOW))[SYMBOL][0] == 0
    assert run(pool.fetchval("SELECT minutes FROM history_analysis_state WHERE symbol=$1", SYMBOL)) == 2040


def test_the_replay_runs_in_the_archive_service_and_stops_with_it(monkeypatch):
    """Not in the coordinator: hours of CPU there delay heartbeats and assignments."""
    import asyncio
    from grid import archive_service, coordinator
    assert not hasattr(coordinator, "HistoryAnalysis")
    seen = []

    async def forever(*args, **kw):
        seen.append("started")
        try:
            await asyncio.Event().wait()
        finally:
            seen.append("stopped")

    async def scenario():
        async def database():
            return type("DB", (), {"pool": object()})()

        async def nothing(*args, **kw):
            return None

        async def pipeline(db, stop):
            for _ in range(3):
                await asyncio.sleep(0)
        monkeypatch.setattr(archive_service, "prepare_database", database)
        monkeypatch.setattr(archive_service.os, "makedirs", lambda *a, **k: None)
        for name in ("cleanup_owned_temp_files", "cleanup_orphan_archive_files"):
            monkeypatch.setattr(archive_service, name, lambda *a: 0)
        monkeypatch.setattr(archive_service.orderbook_archive, "run", nothing)
        monkeypatch.setattr(archive_service.book_tape_archive, "run", nothing)
        monkeypatch.setattr(archive_service, "analyze_history", forever)
        monkeypatch.setattr(archive_service, "_pipeline_loop", pipeline)
        await archive_service.service_loop()
    asyncio.run(scenario())
    assert seen == ["started", "stopped"]
