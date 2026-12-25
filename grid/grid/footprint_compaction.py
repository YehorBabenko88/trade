"""Compact settled days of minute footprint into hourly profiles and daily levels.

``footprint_1m`` holds one row per (minute, price): the largest table by far once
years of trade archives are loaded. Its consumers need minute resolution only
for recent data (observations, paper input, 1m footprint: hours to days). For
older data the questions are coarser: which prices traded most in an hour, a day,
a week. This job answers them once and keeps the answer:

- ``footprint_profile_1h``: the same rows summed per (hour, price). Lossless for
  every profile of one hour or longer (1h/4h/1d candle POCs, daily/weekly
  profiles), typically 10-30 times fewer rows than the minutes it replaces.
- ``volume_profile_1d``: per day POC, value area high/low (70 %, computed by
  Math's ``volume_profile_value_area``), volume and buy/sell volume, plus the
  evidence the deletion guard checks (raw rows and minutes compacted).

A day is compacted once it is settled (ended ``settle`` ago and no archive job
for it is still queued, retrying or running). Raw minutes are never deleted
by the compaction itself: retention (``retention_v2.delete_compacted_days``)
deletes whole days past ``retention_footprint_days``, only with a current (not
stale) compaction record that still matches the stored minutes, and only behind
this job's consumer watermark, any other required consumer and every hold.
The retention transaction seals the day against later partial writes.

When a writer rewrites minutes before pruning, it marks the day stale;
the next pass recomputes it, but only while every minute it
compacted before is still stored (else it stays stale and keeps its raw rows).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

from .control_state import set_consumer_watermarks
from .db import add_missing_columns
from .footprint_lock import lock_day
from .retention_v2 import cleanup_dataset_safe, register_consumer
from .runtime_gate import market_work_allowed

log = logging.getLogger("footprint_compaction")

CONSUMER = "profile_compaction"
DATASET = "footprint_1m"
LOCK_KEY = 0x46504331
# Whole-day statements can outrun the pool's 30 s command timeout on busy symbols.
DAY_TIMEOUT = 900  # one compaction pass at a time across the fleet
VALUE_AREA_SHARE = Decimal("0.70")
DAY = timedelta(days=1)
PASS_DAYS = 200  # one pass; a full pass is followed by the next without waiting
PAUSED_POLL_SECONDS = 60  # gate re-check interval while the fleet is not ACTIVE
# A failed day may be partly materialized (batches commit every 30 minutes):
# never compact or prune it until a retry completes it.
PENDING_ARCHIVE = ("queued", "retry", "running", "failed")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS footprint_profile_1h(
    symbol text NOT NULL, ts timestamptz NOT NULL, price numeric NOT NULL,
    buy_volume numeric NOT NULL, sell_volume numeric NOT NULL, volume numeric NOT NULL,
    buy_count bigint NOT NULL, sell_count bigint NOT NULL, minutes integer NOT NULL,
    PRIMARY KEY(symbol,ts,price))""",
    """CREATE TABLE IF NOT EXISTS volume_profile_1d(
    symbol text NOT NULL, day date NOT NULL,
    poc numeric, vah numeric, val numeric,
    volume numeric NOT NULL, buy_volume numeric NOT NULL, sell_volume numeric NOT NULL,
    value_area_volume numeric, price_levels integer NOT NULL,
    raw_rows bigint NOT NULL, raw_minutes integer NOT NULL, profile_rows bigint NOT NULL,
    stale boolean NOT NULL DEFAULT false, computed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(symbol,day))""",
]
PRUNED_SCHEMA = ["ALTER TABLE volume_profile_1d ADD COLUMN IF NOT EXISTS raw_pruned boolean NOT NULL DEFAULT false"]

RAW_SQL = """SELECT count(*) AS rows, count(DISTINCT ts) AS minutes,
  COALESCE(sum(volume),0) AS volume, COALESCE(sum(buy_volume),0) AS buy_volume,
  COALESCE(sum(sell_volume),0) AS sell_volume
  FROM footprint_1m WHERE symbol=$1 AND ts>=$2 AND ts<$3"""

HOURLY_SQL = """INSERT INTO footprint_profile_1h
  (symbol,ts,price,buy_volume,sell_volume,volume,buy_count,sell_count,minutes)
  SELECT symbol, date_bin('1 hour', ts, TIMESTAMPTZ '1970-01-01 00:00:00+00'), price,
    COALESCE(sum(buy_volume),0), COALESCE(sum(sell_volume),0), COALESCE(sum(volume),0),
    COALESCE(sum(buy_count),0), COALESCE(sum(sell_count),0), count(*)
  FROM footprint_1m WHERE symbol=$1 AND ts>=$2 AND ts<$3
  GROUP BY symbol, 2, price"""

HOURLY_VOLUME_SQL = """SELECT COALESCE(sum(volume),0) FROM footprint_profile_1h
  WHERE symbol=$1 AND ts>=$2 AND ts<$3"""

PROFILE_SQL = """SELECT price, sum(volume) AS volume FROM footprint_profile_1h
  WHERE symbol=$1 AND ts>=$2 AND ts<$3 GROUP BY price"""


def day_bounds(day):
    start = datetime.combine(day, time(0), tzinfo=timezone.utc)
    return start, start + DAY


async def ensure_schema(pool):
    async with pool.acquire() as c:
        for sql in SCHEMA:
            await c.execute(sql)
        await add_missing_columns(c, PRUNED_SCHEMA)


async def compact_day(con, symbol, day):
    """Compact one UTC day inside the caller's transaction.

    Returns "compacted", "current" (record exists and is not stale), "empty"
    (no raw rows) or "incomplete" (stale record whose raw minutes were partly
    deleted: recomputing would lose them, so the day stays stale).
    """
    from market_math import volume_profile_value_area

    start, end = day_bounds(day)
    await lock_day(con, symbol, day)
    if await con.fetchval("""SELECT EXISTS(SELECT 1 FROM trade_archive_backfill
      WHERE symbol=$1 AND archive_date=$2 AND status=ANY($3::text[]))""",
                          symbol, day, list(PENDING_ARCHIVE)):
        return "pending_archive"
    existing = await con.fetchrow(
        "SELECT stale, raw_minutes FROM volume_profile_1d WHERE symbol=$1 AND day=$2 FOR UPDATE",
        symbol, day)
    if existing is not None and not existing["stale"]:
        return "current"
    raw = await con.fetchrow(RAW_SQL, symbol, start, end, timeout=DAY_TIMEOUT)
    if not raw["rows"]:
        return "empty"
    if existing is not None and raw["minutes"] < existing["raw_minutes"]:
        log.warning("stale compacted day lost raw minutes; kept stale",
                    extra={"event": "footprint_compaction_incomplete", "component": f"{symbol} {day}"})
        return "incomplete"
    await con.execute("DELETE FROM footprint_profile_1h WHERE symbol=$1 AND ts>=$2 AND ts<$3",
                      symbol, start, end, timeout=DAY_TIMEOUT)
    inserted = await con.execute(HOURLY_SQL, symbol, start, end, timeout=DAY_TIMEOUT)
    profile_rows = int(inserted.split()[-1])
    rows = await con.fetch(PROFILE_SQL, symbol, start, end, timeout=DAY_TIMEOUT)
    # Summed by PostgreSQL: its numeric is exact, while Python's default decimal
    # context rounds to 28 digits and float-born volumes carry up to 60 decimals.
    if await con.fetchval(HOURLY_VOLUME_SQL, symbol, start, end, timeout=DAY_TIMEOUT) != raw["volume"]:
        raise RuntimeError(f"hourly profile volume differs from raw footprint for {symbol} {day}")
    profile = {r["price"]: r["volume"] for r in rows if r["volume"] > 0 and r["price"] > 0}
    area = volume_profile_value_area(profile, share=VALUE_AREA_SHARE) if profile else None
    await con.execute("""INSERT INTO volume_profile_1d
      (symbol,day,poc,vah,val,volume,buy_volume,sell_volume,value_area_volume,price_levels,
       raw_rows,raw_minutes,profile_rows,stale,computed_at)
      VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,false,now())
      ON CONFLICT(symbol,day) DO UPDATE SET poc=EXCLUDED.poc,vah=EXCLUDED.vah,val=EXCLUDED.val,
      volume=EXCLUDED.volume,buy_volume=EXCLUDED.buy_volume,sell_volume=EXCLUDED.sell_volume,
      value_area_volume=EXCLUDED.value_area_volume,price_levels=EXCLUDED.price_levels,
      raw_rows=EXCLUDED.raw_rows,raw_minutes=EXCLUDED.raw_minutes,profile_rows=EXCLUDED.profile_rows,
      stale=false,computed_at=now()""",
        symbol, day,
        area and area["poc"], area and area["vah"], area and area["val"],
        raw["volume"], raw["buy_volume"], raw["sell_volume"],
        area and area["area_volume"], len(profile),
        int(raw["rows"]), int(raw["minutes"]), profile_rows)
    return "compacted"


async def _symbols(con):
    # Loose index scan over the primary key: one probe per symbol.
    rows = await con.fetch("""WITH RECURSIVE s(symbol) AS (
      (SELECT symbol FROM footprint_1m ORDER BY symbol LIMIT 1)
      UNION ALL
      SELECT (SELECT symbol FROM footprint_1m WHERE symbol>s.symbol ORDER BY symbol LIMIT 1)
      FROM s WHERE s.symbol IS NOT NULL)
      SELECT symbol FROM s WHERE symbol IS NOT NULL""")
    return [r["symbol"] for r in rows]


async def _days(con, symbol, before):
    """UTC days with raw footprint before ``before``: one index probe per day."""
    days = []
    ts = await con.fetchval("SELECT min(ts) FROM footprint_1m WHERE symbol=$1", symbol)
    while ts is not None and ts < before:
        day = ts.astimezone(timezone.utc).date()
        days.append(day)
        ts = await con.fetchval("SELECT min(ts) FROM footprint_1m WHERE symbol=$1 AND ts>=$2",
                                symbol, day_bounds(day)[1])
    return days


async def compact_once(pool, now=None, *, settle=timedelta(hours=6), max_days=PASS_DAYS, gate=None):
    """One pass over settled, uncompacted days. Returns per-outcome counts.

    ``gate`` (``async gate(executor) -> bool``) is checked before each symbol and
    each day's compaction; a False answer (fleet paused) ends the pass and sets
    ``out["paused"]``."""
    now = now or datetime.now(timezone.utc)
    # Midnight of the day ``settle`` ago: every earlier day ended at least ``settle`` ago.
    settled_before = datetime.combine((now - settle).astimezone(timezone.utc).date(), time(0), tzinfo=timezone.utc)
    out = {"compacted": 0, "current": 0, "empty": 0, "incomplete": 0, "pending_archive": 0, "failed": 0}
    if gate is not None and not await gate(pool):
        out["paused"] = True
        return out
    await register_consumer(pool, DATASET, CONSUMER, required=True, active=True)
    async with pool.acquire() as con:
        if not await con.fetchval("SELECT pg_try_advisory_lock($1)", LOCK_KEY):
            return out
        try:
            for symbol in await _symbols(con):
                if gate is not None and not await gate(con):
                    out["paused"] = True
                    break
                done = {r["day"]: r["stale"] for r in await con.fetch(
                    "SELECT day, stale FROM volume_profile_1d WHERE symbol=$1", symbol)}
                pending = {r["archive_date"] for r in await con.fetch(
                    "SELECT archive_date FROM trade_archive_backfill WHERE symbol=$1 AND status=ANY($2::text[])",
                    symbol, list(PENDING_ARCHIVE))}
                latest = None
                for day in await _days(con, symbol, settled_before):
                    if day_bounds(day)[1] > settled_before:
                        break
                    if done.get(day) is False:
                        out["current"] += 1
                        latest = day
                        continue
                    if day in pending:
                        out["pending_archive"] += 1
                        continue
                    if out["compacted"] >= max_days:
                        break
                    if gate is not None and not await gate(con):
                        out["paused"] = True
                        break
                    try:
                        async with con.transaction():
                            # A day's sort and DISTINCT spill to disk at the default 4 MB.
                            await con.execute("SET LOCAL work_mem = '256MB'")
                            result = await compact_day(con, symbol, day)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # One bad day must not stop every later day, pass after pass.
                        out["failed"] += 1
                        log.exception("footprint day compaction failed", extra={
                            "event": "footprint_compaction_day_failed", "component": f"{symbol} {day}"})
                        continue
                    out[result] += 1
                    if result in ("compacted", "current"):
                        latest = day
                if latest is not None:
                    # Days before ``latest`` are all compacted/current even when the
                    # pass stopped early for a pause, so the watermark stays exact.
                    # Retention also checks each day's record, so a watermark past an
                    # uncompacted day never authorizes deleting that day.
                    through = day_bounds(latest)[1] - timedelta(microseconds=1)
                    await set_consumer_watermarks(con, [(DATASET, CONSUMER, symbol, through, True)])
                if out.get("paused"):
                    break
        finally:
            await con.execute("SELECT pg_advisory_unlock($1)", LOCK_KEY)
    return out


async def compaction_scheduler(pool, settings, *, interval=3600):
    if not getattr(settings, "footprint_compaction_enabled", True):
        log.info("footprint compaction disabled", extra={"event": "footprint_compaction_disabled"})
        return
    compacted = 0
    schema_ready = False
    while True:
        try:
            # Fleet pause/stop: no compaction or follow-up deletion until ACTIVE.
            if not await market_work_allowed(pool):
                await asyncio.sleep(min(interval, PAUSED_POLL_SECONDS))
                continue
            if not schema_ready:
                await ensure_schema(pool)
                schema_ready = True
            result = await compact_once(pool, gate=market_work_allowed)
            if result["compacted"] or result["incomplete"]:
                log.info("footprint compaction pass", extra={
                    "event": "footprint_compaction", "component": str(result)})
            compacted += result["compacted"]
            if result.get("paused"):
                await asyncio.sleep(min(interval, PAUSED_POLL_SECONDS))
                continue
            if result["compacted"] >= PASS_DAYS:
                await asyncio.sleep(1)
                continue
            if compacted and getattr(settings, "retention_enabled", True):
                # Do not leave freshly compacted old days until the next retention run.
                await cleanup_dataset_safe(pool, DATASET, settings.retention_footprint_days,
                                           gate=market_work_allowed)
            compacted = 0
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("footprint compaction failed", extra={"event": "footprint_compaction_failed"})
        await asyncio.sleep(interval)


async def mark_stale(con, symbol, ts):
    """A compacted day whose minutes were rewritten must be recomputed."""
    await con.execute("""UPDATE volume_profile_1d SET stale=true
      WHERE symbol=$1 AND day=($2::timestamptz AT TIME ZONE 'UTC')::date AND NOT stale""", symbol, ts)


async def daily_levels(con, symbol, days):
    return await con.fetch("""SELECT day, poc, vah, val, volume, buy_volume, sell_volume,
      value_area_volume, price_levels, stale FROM volume_profile_1d
      WHERE symbol=$1 ORDER BY day DESC LIMIT $2""", symbol, int(days))
