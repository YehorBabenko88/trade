"""Bounce from densities, simulated on Bybit's public order book archive.

The archive has one file per UTC day (about 100-300 MB): the 500 best levels
every 100 ms from 2023-01-18, the 200 best from 2025-08-21, nothing older. The
downloaded ZIP is retained without re-encoding. Math replays the day in a
private directory; the receipt, trades and completed status are committed
together.

Days are independent, so their order is free: every 28th day of the range comes
first, then every 14th, every 7th and the rest. The first weeks of work already
cover all years evenly. New days are added every day after the exchange has
published them.

Runs in the archive service. Simulation only: nothing here creates orders,
signals or permissions.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import pathlib
import shutil
import uuid
import time
from datetime import date, datetime, timedelta, timezone

from .archive_disk_budget import archive_allowed
from .archive_download import ArchiveUnavailable, download_verified
from .background_guard import background_work_allowed
from .config import settings
from .download_retry import provider_unavailable, retry_delay, wait_or_stop
from . import orderbook_archive_store as store
from . import resources
from .orderbook_lanes import LaneBudget
from .runtime_gate import market_work_allowed
from .strategy_journal import DENSITY, run_math, store_trades

log = logging.getLogger("orderbook_archive")

FIRST_DAY = date(2023, 1, 18)
DEPTH_CHANGED = date(2025, 8, 21)      # 500 levels before, 200 since
STRIDES = (28, 14, 7)
MAX_ATTEMPTS = 3
STALE_MINUTES = 90                     # without a sign of life; a running day renews its claim
LEASE_SECONDS = 300
MISSING_PAUSE, MISSING_PAUSE_MAX = 600.0, 6 * 3600.0
DOWNLOAD_SECONDS = 1200
PUBLISHED_WITHIN = timedelta(days=5)   # a missing file of a newer day is only late
WORK_PREFIX = "orderbook-day-"
DAY_MS, HOUR_MS = 86_400_000, 3_600_000
MAX_BOOK_BYTES = 1 << 30

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS orderbook_archive_days(
    strategy_id text NOT NULL, strategy_version text NOT NULL, symbol text NOT NULL, day date NOT NULL,
    priority int NOT NULL, status text NOT NULL DEFAULT 'pending'
      CHECK(status IN ('pending','running','done','unavailable','failed')),
    attempts int NOT NULL DEFAULT 0, retry_at timestamptz, bytes bigint, sha256 text, messages bigint,
    first_ts timestamptz, last_ts timestamptz, gaps int, densities int, reached int, pulled int, trades int,
    last_error text, updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(strategy_id,strategy_version,symbol,day))""",
    """CREATE INDEX IF NOT EXISTS orderbook_archive_days_queue_idx
    ON orderbook_archive_days(strategy_id,strategy_version,priority,day) WHERE status IN ('pending','running')""",
]
FILES_SCHEMA = ["""CREATE TABLE IF NOT EXISTS orderbook_archive_files(
    symbol text NOT NULL, day date NOT NULL, bytes bigint NOT NULL CHECK(bytes>0), sha256 text NOT NULL,
    retained_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(symbol,day))""",
    "ALTER TABLE orderbook_archive_days ADD COLUMN IF NOT EXISTS claim_generation bigint NOT NULL DEFAULT 0"]
# With $3/$4 only the listed days: a replay of local files must not claim the days of another PC.
# MATERIALIZED: a joined subquery may run once per row, and SKIP LOCKED would claim another day each time.
CLAIM_LISTED_SQL = """WITH x AS MATERIALIZED (SELECT symbol,day FROM orderbook_archive_days
    WHERE strategy_id=$1 AND strategy_version=$2 AND status='pending' AND (retry_at IS NULL OR retry_at<=now())
    AND (symbol,day) IN (SELECT * FROM unnest($3::text[],$4::date[]))
    ORDER BY priority,day LIMIT 1 FOR UPDATE SKIP LOCKED)
  UPDATE orderbook_archive_days d SET status='running',attempts=attempts+1,
  claim_generation=claim_generation+1,updated_at=now() FROM x
  WHERE d.strategy_id=$1 AND d.strategy_version=$2 AND d.symbol=x.symbol AND d.day=x.day
  RETURNING d.symbol,d.day,d.attempts,d.claim_generation"""
CLAIM_SQL = CLAIM_LISTED_SQL.replace("    AND (symbol,day) IN (SELECT * FROM unnest($3::text[],$4::date[]))\n", "")
_OWNED = """ WHERE strategy_id=$1 AND strategy_version=$2 AND symbol=$3 AND day=$4
    AND status='running' AND claim_generation=$5"""
# Closed hours only: an hour with a missing minute stays unknown.
HOURLY_SQL = """SELECT (extract(epoch FROM date_trunc('hour',ts,'UTC'))*1000)::bigint,
  (array_agg(close ORDER BY ts DESC))[1] FROM ohlcv_1m
  WHERE symbol=$1 AND ts>=$2 AND ts<$3 GROUP BY 1 HAVING count(*)=60 ORDER BY 1"""


def priority(day):
    n = (day - FIRST_DAY).days
    return next((i for i, stride in enumerate(STRIDES) if n % stride == 0), len(STRIDES))


def urls(symbol, day, base=None):
    depths = (500, 200) if day < DEPTH_CHANGED else (200, 500)
    base = (base or settings.bybit_orderbook_base_url).rstrip("/")
    return [f"{base}/{symbol}/{day}_{symbol}_ob{n}.data.zip" for n in depths]


async def seed(pool, symbols, today=None):
    """Queue every published day that is not known yet."""
    today = today or datetime.now(timezone.utc).date()
    days = [FIRST_DAY + timedelta(days=i) for i in range((today - FIRST_DAY).days)]
    for symbol in symbols:
        await pool.execute("""INSERT INTO orderbook_archive_days(strategy_id,strategy_version,symbol,day,priority)
          SELECT $1,$2,$3,* FROM unnest($4::date[],$5::int[]) ON CONFLICT DO NOTHING""",
                           *DENSITY, symbol, days, [priority(d) for d in days])


async def claim(pool, strategy=DENSITY, local=None):
    """The next day of the queue; with ``local`` (``(symbol, day)`` pairs) only one of those."""
    if local is None:
        return await pool.fetchrow(CLAIM_SQL, *strategy)
    return await pool.fetchrow(CLAIM_LISTED_SQL, *strategy, [s for s, _ in local], [d for _, d in local])


async def renew(pool, job, strategy=DENSITY):
    """Tell the other PCs that this day is still being worked on; False when it was taken over."""
    return await pool.execute("UPDATE orderbook_archive_days SET updated_at=now()" + _OWNED, *strategy,
                              job["symbol"], job["day"], job["claim_generation"]) == "UPDATE 1"


async def _keep_claim(pool, job, strategy):
    while True:
        await asyncio.sleep(LEASE_SECONDS)
        try:
            if not await renew(pool, job, strategy):
                return                          # storing the result will be refused
        except Exception:
            log.warning("claim of an order book day not renewed", exc_info=True)


@contextlib.asynccontextmanager
async def published(pool, job, strategy):
    """``publish(source, destination, file)`` for use as the last step of a transaction that
    completes the day; when the transaction fails, a file that is new is taken back."""
    created = []

    async def publish(source, destination, file):
        if await asyncio.to_thread(store.publish, source, destination, file):
            created.append(destination)
    try:
        yield publish
    except BaseException:
        if created:
            try:
                async with pool.acquire() as con, con.transaction():
                    # Locked: whoever completes the day has either committed (the file stays) or publishes later.
                    status = await con.fetchval("""SELECT status FROM orderbook_archive_days WHERE strategy_id=$1
                      AND strategy_version=$2 AND symbol=$3 AND day=$4 FOR UPDATE""", *strategy, job["symbol"], job["day"])
                    kept = status == "done" or strategy == DENSITY and await con.fetchval(
                        "SELECT true FROM orderbook_archive_files WHERE symbol=$1 AND day=$2", job["symbol"], job["day"])
                    if not kept:
                        for path in created:
                            path.unlink(missing_ok=True)
            except Exception:                   # unknown outcome: the next run checks and reuses the file
                log.warning("archive file of a failed day kept", exc_info=True)
        raise


async def recover_stale(pool, strategy=DENSITY):
    """Requeue days of a stopped process; one that never finishes is given up."""
    await pool.execute("""UPDATE orderbook_archive_days SET status=CASE WHEN attempts>=$3 THEN 'failed' ELSE 'pending' END,
      last_error='processing was interrupted',updated_at=now() WHERE strategy_id=$1 AND strategy_version=$2
      AND status='running' AND updated_at<now()-$4*interval '1 minute'""", *strategy, MAX_ATTEMPTS, STALE_MINUTES)


async def _settle(pool, job, status, error, *, retry_after=None, refund=False, strategy=DENSITY):
    await pool.execute("UPDATE orderbook_archive_days SET status=$6,last_error=$7,updated_at=now(),"
                       "attempts=attempts-$9::int,retry_at=now()+$8*interval '1 second'" + _OWNED,
                       *strategy, job["symbol"], job["day"], job["claim_generation"], status, str(error)[:500], retry_after,
                       int(refund))


_MISSING = {}                           # day -> times in a row that its input was not there
_LANE = contextvars.ContextVar("orderbook_lane", default=None)


class _Lane:
    """One Math replay at a time; ``fetched`` tells the lane that the next download may start."""

    def __init__(self):
        self.turn, self.fetched = asyncio.Lock(), asyncio.Event()


@contextlib.asynccontextmanager
async def replay_turn(pool, job, strategy=DENSITY):
    """Wait for the lane's replay turn (the downloaded day of a pipelined lane waits
    for the previous replay); the claim is touched so a waiting day is not taken as stale."""
    lane = _LANE.get()
    if lane is None:
        yield
        return
    lane.fetched.set()
    async with lane.turn:
        await renew(pool, job, strategy)
        yield


async def download(symbol, day, directory):
    last = None
    for url in urls(symbol, day):
        try:
            return await asyncio.wait_for(
                download_verified(url, str(directory), max_bytes=MAX_BOOK_BYTES), DOWNLOAD_SECONDS)
        except ArchiveUnavailable as exc:
            last = exc
    raise last


def work_directory(root):
    """New work folder with the permissions of ``root``.

    Not mkdtemp: on Windows it cuts inheritance, and the hard link in ``publish``
    carries that into the archive. Files written by an elevated service would then
    be unreadable for the same user without administrator rights.
    """
    work = pathlib.Path(root) / f"{WORK_PREFIX}{uuid.uuid4().hex}"
    work.mkdir()
    return work


async def process(pool, job, root, math=run_math, fetch=download):
    """Download, replay and store one claimed day. Returns Math's totals."""
    symbol, day = job["symbol"], job["day"]
    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    day_ms = int(start.timestamp() * 1000)
    work = work_directory(root)
    try:
        destination = store.archive_path(root, symbol, day)
        local_book = work / "book.zip"
        receipt = await pool.fetchrow(
            "SELECT bytes,sha256 FROM orderbook_archive_files WHERE symbol=$1 AND day=$2", symbol, day)
        if destination.is_file():
            os.link(destination, local_book)
            file = await asyncio.to_thread(store.inspect, local_book)
        else:
            file = await fetch(symbol, day, work)
            os.replace(file["path"], local_book)
        if receipt is not None and (receipt["bytes"], receipt["sha256"]) != (file["bytes"], file["sha256"]):
            raise RuntimeError("book archive does not match the retained receipt")
        (work / "day.json").write_text(json.dumps({"schema": "math.journal.density-day.v1", "symbol": symbol,
                                                   "day_ms": day_ms}))
        async with pool.acquire() as con:
            await con.copy_from_query(HOURLY_SQL, symbol, start - timedelta(hours=169), start + timedelta(days=1),
                                      output=str(work / "hourly.csv"), format="csv")
        async with replay_turn(pool, job):
            r = await math("journal-density-day", work)
        if (r["strategy_id"], r["strategy_version"]) != DENSITY or (r["symbol"], r["day_ms"]) != (symbol, day_ms):
            raise RuntimeError("density day answered for another strategy or day")
        async with published(pool, job, DENSITY) as publish, pool.acquire() as con:
            async with con.transaction():
                done = await con.execute(
                    """UPDATE orderbook_archive_days SET status='done',last_error=NULL,retry_at=NULL,updated_at=now(),
                    bytes=$6,sha256=$7,messages=$8,gaps=$9,densities=$10,reached=$11,pulled=$12,trades=$13,
                    first_ts=to_timestamp($14/1000.0),last_ts=to_timestamp($15/1000.0)""" + _OWNED,
                    *DENSITY, symbol, day, job["claim_generation"], file["bytes"], file["sha256"], r["messages"], r["gaps"],
                    r["densities"], r["reached"], r["pulled"], r["trades"], float(r["first_ms"]), float(r["last_ms"]))
                if done != "UPDATE 1":
                    raise RuntimeError("the day was taken over by another process")
                await store_trades(con, DENSITY, symbol, work / "trades.csv")
                await con.execute("""INSERT INTO orderbook_archive_files(symbol,day,bytes,sha256)
                  VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING""", symbol, day, file["bytes"], file["sha256"])
                retained = await con.fetchrow(
                    "SELECT bytes,sha256 FROM orderbook_archive_files WHERE symbol=$1 AND day=$2", symbol, day)
                if (retained["bytes"], retained["sha256"]) != (file["bytes"], file["sha256"]):
                    raise RuntimeError("another replay retained a different archive")
                await publish(local_book, destination, file)
        return r
    finally:
        await asyncio.to_thread(shutil.rmtree, work, ignore_errors=True)


async def run_lane(pool, root, stop_event, process_day=process, *, strategy=DENSITY, prefetch=False, admit=None,
                   local=None):
    """Work through the queue until it is empty or work is not allowed. Returns the days done.

    With ``prefetch`` the next day is claimed and downloaded while the previous one
    replays (``replay_turn``): at most two days per lane, one replay at a time. A
    lane that ``admit`` (or the resource guard) refuses claims nothing new; days
    already claimed are finished. ``local`` returns the ``(symbol, day)`` pairs this
    PC has the files of, for a replay that cannot download them."""
    done = refused = 0
    recover_after = time.monotonic() + 60
    lane = _Lane() if prefetch else None
    running = set()

    async def one(job):
        nonlocal done, refused
        name, began = f"{job['symbol']} {job['day']}", time.monotonic()
        key = (*strategy, job["symbol"], job["day"])
        lease = asyncio.create_task(_keep_claim(pool, job, strategy))
        try:
            r = await process_day(pool, job, root)
        except asyncio.CancelledError:
            raise
        except LocalArchiveMissing as exc:
            await _settle(pool, job, "pending", exc, refund=True, strategy=strategy,
                          retry_after=min(MISSING_PAUSE * 2 ** _MISSING.get(key, 0), MISSING_PAUSE_MAX))
            _MISSING[key] = _MISSING.get(key, 0) + 1
        except ArchiveUnavailable:
            recent = datetime.now(timezone.utc).date() - job["day"] <= PUBLISHED_WITHIN
            await _settle(pool, job, "pending" if recent else "unavailable", "no such file in the archive",
                          retry_after=3600.0 if recent else None, refund=recent, strategy=strategy)
        except Exception as exc:
            if provider_unavailable(exc):
                refused += 1
                await _settle(pool, job, "pending", exc or type(exc).__name__, refund=True, strategy=strategy)
                log.warning("order book archive unavailable", extra={
                    "event": "orderbook_provider_unavailable", "component": f"{name} {str(exc)[:200]}"})
                return True
            last = job["attempts"] >= MAX_ATTEMPTS
            await _settle(pool, job, "failed" if last else "pending", exc or type(exc).__name__,
                          retry_after=None if last else 600.0, strategy=strategy)
            log.exception("order book day failed", extra={"event": "orderbook_day_failed", "component": name})
        else:
            done, refused = done + 1, 0
            _MISSING.pop(key, None)
            log.info("order book day done", extra={
                    "event": "orderbook_day_done", "component": f"{strategy[0]} {name} signals={r['densities']} reached={r['reached']} "
                f"trades={r['trades']} seconds={time.monotonic() - began:.0f}"})
        finally:
            lease.cancel()
        return False

    async def reap(wait):
        """Collect finished days; True when the provider refused one (back off before the next claim)."""
        if wait and running:
            await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
        backoff = False
        for task in [t for t in running if t.done()]:
            running.discard(task)
            backoff = task.result() or backoff
        return backoff

    try:
        while not stop_event.is_set() and await market_work_allowed(pool):
            if await reap(len(running) >= 2):
                await wait_or_stop(stop_event, retry_delay(refused))
                continue
            if len(running) >= 2:
                continue
            if time.monotonic() >= recover_after:
                await recover_stale(pool, strategy)
                recover_after = time.monotonic() + 60
            allowed, _ = await background_work_allowed(pool)
            if not allowed or not archive_allowed(root, MAX_BOOK_BYTES)[0] or (admit is not None and not await admit()):
                await wait_or_stop(stop_event, 15)
                continue
            job = await claim(pool, strategy, None if local is None else await asyncio.to_thread(local))
            if job is None:
                break
            if lane is None:
                if await one(job):
                    await wait_or_stop(stop_event, retry_delay(refused))
                continue
            lane.fetched.clear()
            token = _LANE.set(lane)
            try:
                task = asyncio.create_task(one(job))
            finally:
                _LANE.reset(token)
            running.add(task)
            # The next download starts once this day is on disk and waits for its replay turn.
            fetched = asyncio.create_task(lane.fetched.wait())
            try:
                await asyncio.wait({task, fetched}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                fetched.cancel()
        while running:                                   # finish the days already claimed
            if await reap(True):
                await wait_or_stop(stop_event, retry_delay(refused))
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
    return done


class LocalArchiveMissing(RuntimeError):
    """The on-disk input of an archive replay is on another archive PC."""


def sweep(root, older_than_seconds=3 * 3600):
    """Remove day directories left by a killed process."""
    removed = 0
    for p in pathlib.Path(root).glob(WORK_PREFIX + "*"):
        if p.is_dir() and time.time() - p.stat().st_mtime > older_than_seconds:
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
    return removed


async def run(pool, root, symbols, stop_event, idle_seconds=600):
    """``symbols`` is an async callable. Never raises: other archive work must go on."""
    while not stop_event.is_set():
        try:
            if settings.orderbook_archive_lanes > 0 and await market_work_allowed(pool):
                sweep(root)
                await recover_stale(pool)
                await seed(pool, await symbols())
                budget = LaneBudget(resources.snapshot, max_lanes=settings.orderbook_archive_lanes,
                                    cpu_limit=settings.resource_cpu_limit, ram_limit=settings.resource_ram_limit,
                                    min_disk_gb=settings.resource_disk_free_gb,
                                    reserve_cores=settings.resource_reserve_cores)
                await asyncio.gather(*(run_lane(pool, root, stop_event, prefetch=settings.orderbook_archive_prefetch,
                                                admit=budget.admit(i))
                                       for i in range(settings.orderbook_archive_lanes)))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("order book archive cycle failed", extra={"event": "orderbook_archive_failed"})
        await wait_or_stop(stop_event, idle_seconds)
