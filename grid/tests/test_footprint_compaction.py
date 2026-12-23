"""Footprint compaction: hourly profiles, daily levels, and the retention guard."""
import asyncio
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D, localcontext

import pytest

from grid import footprint_compaction as fc
from grid.retention_v2 import cleanup_dataset_safe, delete_compacted_days

LOOPS = {}
DAY1 = date(2024, 3, 1)
NOW = datetime(2024, 3, 4, 12, tzinfo=timezone.utc)

TABLES = """
CREATE TABLE footprint_1m(symbol text NOT NULL, ts timestamptz NOT NULL, price numeric NOT NULL,
  buy_volume numeric, sell_volume numeric, delta numeric, volume numeric,
  buy_count integer, sell_count integer, PRIMARY KEY(symbol,ts,price));
CREATE TABLE candles_1m(symbol text NOT NULL, ts timestamptz NOT NULL, PRIMARY KEY(symbol,ts));
CREATE TABLE trade_archive_backfill(symbol text NOT NULL, archive_date date NOT NULL,
  status text NOT NULL, PRIMARY KEY(symbol,archive_date));
CREATE TABLE retention_consumers(dataset text, consumer text, required boolean, active boolean,
  updated_at timestamptz DEFAULT now(), PRIMARY KEY(dataset,consumer));
CREATE TABLE consumer_watermarks(dataset text, consumer text, symbol text, consumed_through timestamptz,
  required boolean, updated_at timestamptz DEFAULT now(), PRIMARY KEY(dataset,consumer,symbol));
CREATE TABLE retention_holds(id uuid PRIMARY KEY, dataset text NOT NULL, symbol text, from_ts timestamptz,
  through_ts timestamptz, reason text NOT NULL, owner_type text NOT NULL, owner_id text NOT NULL,
  expires_at timestamptz, created_at timestamptz NOT NULL DEFAULT now());
"""


def at(day, minute):
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(minutes=minute)


@pytest.fixture
def pool():
    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        pytest.skip("POSTGRES_DSN required for compaction test")
    import asyncpg
    name = "fpc_" + uuid.uuid4().hex[:10]
    loop = asyncio.new_event_loop()

    async def setup():
        admin = await asyncpg.connect(dsn)
        await admin.execute(f"CREATE DATABASE {name}")
        await admin.close()
        p = await asyncpg.create_pool(dsn, database=name, min_size=1, max_size=3)
        async with p.acquire() as c:
            await c.execute(TABLES)
        await fc.ensure_schema(p)
        return p

    p = loop.run_until_complete(setup())
    LOOPS[id(p)] = loop
    yield p

    async def teardown():
        await p.close()
        admin = await asyncpg.connect(dsn)
        await admin.execute(f"DROP DATABASE {name}")
        await admin.close()

    loop.run_until_complete(teardown())
    loop.close()
    LOOPS.pop(id(p), None)


def run(pool, coro):
    return LOOPS[id(pool)].run_until_complete(coro)


async def seed(pool, symbol, day, minutes=(0, 30, 61, 1439)):
    async with pool.acquire() as c:
        for m in minutes:
            ts = at(day, m)
            await c.execute("INSERT INTO candles_1m VALUES($1,$2)", symbol, ts)
            for price, vol in ((D("100"), D("2")), (D("101"), D("5")), (D("102"), D("1"))):
                await c.execute("INSERT INTO footprint_1m VALUES($1,$2,$3,$4,$5,$6,$7,1,1)",
                                symbol, ts, price, vol / 2, vol / 2, D(0), vol)


def test_settled_day_becomes_hourly_profile_and_daily_levels(pool):
    run(pool, seed(pool, "BTCUSDT", DAY1))
    out = run(pool, fc.compact_once(pool, NOW))
    assert out["compacted"] == 1

    async def check():
        async with pool.acquire() as c:
            hours = await c.fetch("SELECT ts, price, volume, minutes FROM footprint_profile_1h ORDER BY ts, price")
            day = await c.fetchrow("SELECT * FROM volume_profile_1d WHERE symbol='BTCUSDT'")
            wm = await c.fetchval("SELECT consumed_through FROM consumer_watermarks WHERE consumer=$1", fc.CONSUMER)
        return hours, day, wm

    hours, day, wm = run(pool, check())
    # Minutes 0 and 30 share hour 0; 61 is hour 1; 1439 is hour 23.
    assert [(h["ts"].hour, h["minutes"]) for h in hours if h["price"] == D("101")] == [(0, 2), (1, 1), (23, 1)]
    assert sum(h["volume"] for h in hours) == D("32")
    assert (day["poc"], day["val"], day["vah"]) == (D("101"), D("100"), D("101"))
    assert day["volume"] == D("32") and day["raw_minutes"] == 4 and not day["stale"]
    assert wm == at(DAY1, 1440) - timedelta(microseconds=1)
    # A second pass finds nothing new to do.
    assert run(pool, fc.compact_once(pool, NOW))["compacted"] == 0


def test_unsettled_and_pending_archive_days_wait(pool):
    run(pool, seed(pool, "BTCUSDT", DAY1))
    run(pool, seed(pool, "BTCUSDT", NOW.date()))
    run(pool, seed(pool, "ETHUSDT", DAY1))

    async def pend():
        async with pool.acquire() as c:
            await c.execute("INSERT INTO trade_archive_backfill VALUES('ETHUSDT',$1,'queued')", DAY1)
    run(pool, pend())
    out = run(pool, fc.compact_once(pool, NOW))
    assert out["compacted"] == 1 and out["pending_archive"] == 1


def test_retention_deletes_only_compacted_days(pool):
    run(pool, seed(pool, "BTCUSDT", DAY1))
    run(pool, seed(pool, "BTCUSDT", DAY1 + timedelta(days=1)))

    async def pend_second():
        async with pool.acquire() as c:
            await c.execute("INSERT INTO trade_archive_backfill VALUES('BTCUSDT',$1,'running')",
                            DAY1 + timedelta(days=1))
    run(pool, pend_second())
    run(pool, fc.compact_once(pool, NOW))

    async def force_watermark_past_both_days():
        # Even a watermark past the uncompacted day must not authorize deleting it.
        async with pool.acquire() as c:
            await c.execute("UPDATE consumer_watermarks SET consumed_through=$1", NOW)

    run(pool, force_watermark_past_both_days())
    deleted = run(pool, cleanup_dataset_safe(pool, "footprint_1m", 0))
    assert deleted == 12

    async def left():
        async with pool.acquire() as c:
            return await c.fetch("SELECT DISTINCT (ts AT TIME ZONE 'UTC')::date AS d FROM footprint_1m")
    assert [r["d"] for r in run(pool, left())] == [DAY1 + timedelta(days=1)]


def test_missing_hourly_rows_block_pruning(pool):
    run(pool, seed(pool, "BTCUSDT", DAY1))
    run(pool, fc.compact_once(pool, NOW))

    async def verify():
        await pool.execute("DELETE FROM footprint_profile_1h")
        assert await cleanup_dataset_safe(pool, "footprint_1m", 0) == 0
        assert await pool.fetchval("SELECT count(*) FROM footprint_1m") == 12
        assert await pool.fetchval("SELECT stale FROM volume_profile_1d")

    run(pool, verify())


def test_footprint_retention_honors_day_budget(pool):
    run(pool, seed(pool, "BTCUSDT", DAY1))
    run(pool, seed(pool, "BTCUSDT", DAY1 + timedelta(days=1)))
    run(pool, fc.compact_once(pool, NOW))
    assert run(pool, cleanup_dataset_safe(pool, "footprint_1m", 0, max_batches=1)) == 12
    assert run(pool, pool.fetchval("SELECT count(*) FROM footprint_1m")) == 12


def test_pruned_day_rejects_late_archive_write_without_recreating_rows(pool):
    from grid.archive_materializer import store_derived_minute
    from grid.footprint_lock import PrunedFootprintDay

    run(pool, seed(pool, "BTCUSDT", DAY1))
    run(pool, fc.compact_once(pool, NOW))

    async def verify():
        assert await cleanup_dataset_safe(pool, "footprint_1m", 0) == 12
        async with pool.acquire() as con:
            async with con.transaction():
                with pytest.raises(PrunedFootprintDay):
                    await store_derived_minute(con, {"symbol": "BTCUSDT", "ts": at(DAY1, 0)})
        assert await pool.fetchval("SELECT count(*) FROM footprint_1m") == 0
        assert await pool.fetchval("SELECT raw_pruned AND NOT stale FROM volume_profile_1d")

    run(pool, verify())


def test_rewritten_minutes_mark_the_day_stale_and_recompute(pool):
    run(pool, seed(pool, "BTCUSDT", DAY1))
    run(pool, fc.compact_once(pool, NOW))

    async def rewrite():
        async with pool.acquire() as c:
            await c.execute("UPDATE footprint_1m SET volume=volume*10 WHERE price=100")
            await fc.mark_stale(c, "BTCUSDT", at(DAY1, 30))
            return await c.fetchval("SELECT stale FROM volume_profile_1d")
    assert run(pool, rewrite()) is True
    # A stale day blocks retention until recomputed.
    assert run(pool, cleanup_dataset_safe(pool, "footprint_1m", 0)) == 0
    assert run(pool, fc.compact_once(pool, NOW))["compacted"] == 1

    async def after():
        async with pool.acquire() as c:
            return await c.fetchrow("SELECT poc, stale, volume FROM volume_profile_1d")
    row = run(pool, after())
    assert (row["poc"], row["stale"], row["volume"]) == (D("100"), False, D("104"))


def test_stale_day_with_deleted_minutes_is_not_recomputed(pool):
    run(pool, seed(pool, "BTCUSDT", DAY1))
    run(pool, fc.compact_once(pool, NOW))

    async def lose_minute():
        async with pool.acquire() as c:
            await c.execute("DELETE FROM footprint_1m WHERE ts=$1", at(DAY1, 0))
            await fc.mark_stale(c, "BTCUSDT", at(DAY1, 30))
            return await c.fetchval("SELECT sum(volume) FROM footprint_profile_1h")
    before = run(pool, lose_minute())
    out = run(pool, fc.compact_once(pool, NOW))
    assert out["incomplete"] == 1 and out["compacted"] == 0

    async def kept():
        async with pool.acquire() as c:
            return await c.fetchval("SELECT sum(volume) FROM footprint_profile_1h")
    assert run(pool, kept()) == before == D("32")


def test_partial_match_keeps_the_day_and_marks_it_stale(pool):
    run(pool, seed(pool, "BTCUSDT", DAY1))
    run(pool, fc.compact_once(pool, NOW))

    async def add_late_minute():
        # A writer that does not know about compaction (live storage) adds a minute.
        async with pool.acquire() as c:
            await c.execute("INSERT INTO footprint_1m VALUES('BTCUSDT',$1,100,1,1,0,2,1,1)", at(DAY1, 45))
    run(pool, add_late_minute())
    assert run(pool, cleanup_dataset_safe(pool, "footprint_1m", 0)) == 0

    async def state():
        async with pool.acquire() as c:
            return (await c.fetchval("SELECT count(*) FROM footprint_1m"),
                    await c.fetchval("SELECT stale FROM volume_profile_1d"))
    assert run(pool, state()) == (13, True)
    # Recomputed with the new minute, the day may go.
    assert run(pool, fc.compact_once(pool, NOW))["compacted"] == 1
    assert run(pool, cleanup_dataset_safe(pool, "footprint_1m", 0)) == 13


def test_retention_respects_age_holds_and_required_consumers(pool):
    run(pool, seed(pool, "BTCUSDT", DAY1))
    run(pool, fc.compact_once(pool, NOW))

    def sql(text, *args):
        async def go():
            async with pool.acquire() as c:
                return await c.execute(text, *args)
        return run(pool, go())
    # A day is deleted whole: not while its last hours are inside the window.
    now = at(DAY1, 1440) + timedelta(days=30)
    assert run(pool, delete_compacted_days(pool, 30, now - timedelta(minutes=1))) == 0
    sql("INSERT INTO retention_holds VALUES($1,'footprint_1m','BTCUSDT',$2,$2,'r','t','o')",
        uuid.uuid4(), at(DAY1, 5))
    assert run(pool, delete_compacted_days(pool, 30, now)) == 0
    sql("DELETE FROM retention_holds")
    sql("INSERT INTO retention_consumers VALUES('footprint_1m','other',true,true)")
    assert run(pool, delete_compacted_days(pool, 30, now)) == 0
    # Consumers that do not read stored footprint are registered as not required.
    sql("UPDATE retention_consumers SET required=false WHERE consumer='other'")
    assert run(pool, delete_compacted_days(pool, 30, now)) == 12


def test_derived_consumers_do_not_hold_footprint():
    from grid.derived_pipeline import CONSUMERS
    assert {c for ds, c, required in CONSUMERS if ds == "footprint_1m" and required} == set()
    assert {c for ds, c, required in CONSUMERS if ds == "candles_1m" and required} == {
        "unified_features", "level_pipeline", "poc_lifecycle"}


def test_scheduler_compacts_everything_then_deletes(pool, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(fc, "PASS_DAYS", 1)
    once = fc.compact_once
    monkeypatch.setattr(fc, "compact_once", lambda p, **kw: once(p, NOW, max_days=1, **kw))
    for offset in range(3):
        run(pool, seed(pool, "BTCUSDT", DAY1 - timedelta(days=offset)))
    run(pool, _set_gate(pool, "ACTIVE"))

    async def go():
        settings = SimpleNamespace(retention_enabled=True, retention_footprint_days=30)
        task = asyncio.create_task(fc.compaction_scheduler(pool, settings))
        try:
            for _ in range(100):
                await asyncio.sleep(.1)
                async with pool.acquire() as c:
                    if not await c.fetchval("SELECT count(*) FROM footprint_1m"):
                        return await c.fetchval("SELECT count(*) FROM volume_profile_1d")
        finally:
            task.cancel()
    assert run(pool, go()) == 3


async def _set_gate(pool, state):
    from grid.runtime_gate import ensure_runtime_gate, set_runtime_state
    await ensure_runtime_gate(pool)
    await set_runtime_state(pool, state, "test")


async def _counts(pool):
    async with pool.acquire() as c:
        return (await c.fetchval("SELECT count(*) FROM footprint_1m"),
                await c.fetchval("SELECT count(*) FROM volume_profile_1d"))


def test_scheduler_does_nothing_while_fleet_paused_then_resumes(pool, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(fc, "PAUSED_POLL_SECONDS", .05)
    calls = []
    once = fc.compact_once

    def spy(p, **kw):
        calls.append(kw)
        return once(p, NOW, **kw)
    monkeypatch.setattr(fc, "compact_once", spy)
    run(pool, seed(pool, "BTCUSDT", DAY1))
    run(pool, _set_gate(pool, "PAUSED"))
    before = run(pool, _counts(pool))

    async def go():
        settings = SimpleNamespace(retention_enabled=True, retention_footprint_days=30)
        task = asyncio.create_task(fc.compaction_scheduler(pool, settings, interval=.05))
        try:
            await asyncio.sleep(.5)
            paused = (list(calls), await _counts(pool))
            await _set_gate(pool, "ACTIVE")
            for _ in range(100):
                await asyncio.sleep(.05)
                if (await _counts(pool))[1]:
                    break
            return paused, await _counts(pool)
        finally:
            task.cancel()
    (paused_calls, paused_counts), resumed = run(pool, go())
    assert paused_calls == [] and paused_counts == before and before[0] > 0 and before[1] == 0
    assert resumed[1] == 1
    assert calls and all(kw.get("gate") is not None for kw in calls)


def test_compact_once_stops_between_days_when_gate_closes(pool):
    for offset in range(3):
        run(pool, seed(pool, "BTCUSDT", DAY1 - timedelta(days=offset)))
    answers = iter([True, True, True])  # pass start, symbol, first day; then closed

    async def gate(_executor):
        return next(answers, False)
    out = run(pool, fc.compact_once(pool, NOW, gate=gate))
    assert out["paused"] is True and out["compacted"] == 1
    assert run(pool, _counts(pool))[1] == 1
    # A closed gate before the pass does no database work at all.
    async def closed(_executor):
        return False
    out = run(pool, fc.compact_once(pool, NOW, gate=closed))
    assert out == {"compacted": 0, "current": 0, "empty": 0, "incomplete": 0,
                   "pending_archive": 0, "failed": 0, "paused": True}


def test_retention_stops_between_footprint_days_when_gate_closes(pool):
    for offset in range(3):
        run(pool, seed(pool, "BTCUSDT", DAY1 - timedelta(days=offset)))
    assert run(pool, fc.compact_once(pool, NOW))["compacted"] == 3

    async def closed(_executor):
        return False
    later = NOW + timedelta(days=60)
    total = run(pool, _counts(pool))[0]
    assert run(pool, delete_compacted_days(pool, 30, later, gate=closed)) == 0
    assert run(pool, _counts(pool))[0] == total
    answers = iter([True])

    async def once_open(_executor):
        return next(answers, False)
    deleted = run(pool, delete_compacted_days(pool, 30, later, gate=once_open))
    assert 0 < deleted == total // 3  # exactly one of three equal days went
    assert run(pool, _counts(pool))[0] == total - deleted


def test_binary_float_volumes_compact_exactly(pool):
    # Archive volumes are floats stored digit for digit (up to 60 decimals), so a
    # day's exact sum needs more digits than Python's default decimal context keeps.
    volumes = [D(0.938), D(1.473), D(0.346), D(4.46), D(1234.487)]

    async def seed_floats():
        async with pool.acquire() as c:
            for m, vol in enumerate(volumes):
                await c.execute("INSERT INTO footprint_1m VALUES($1,$2,$3,$4,0,0,$4,1,0)",
                                "BTCUSDT", at(DAY1, m), D(100 + m), vol)
    run(pool, seed_floats())
    with localcontext() as ctx:
        ctx.prec = 200
        exact = sum(volumes, D(0))
    assert sum(volumes, D(0)) != exact  # the default context really rounds here
    assert run(pool, fc.compact_once(pool, NOW))["compacted"] == 1

    async def sums():
        async with pool.acquire() as c:
            return (await c.fetchval("SELECT sum(volume) FROM footprint_profile_1h"),
                    await c.fetchval("SELECT volume FROM volume_profile_1d"))
    assert run(pool, sums()) == (exact, exact)


def test_one_failing_day_does_not_stop_the_pass(pool, monkeypatch):
    run(pool, seed(pool, "BTCUSDT", DAY1))
    run(pool, seed(pool, "BTCUSDT", DAY1 + timedelta(days=1)))
    real = fc.compact_day

    async def flaky(con, symbol, day):
        if day == DAY1:
            raise RuntimeError("simulated bad day")
        return await real(con, symbol, day)
    monkeypatch.setattr(fc, "compact_day", flaky)
    out = run(pool, fc.compact_once(pool, NOW))
    assert out["failed"] == 1 and out["compacted"] == 1
