import asyncio
import contextlib
import os
from .archive_disk_budget import archive_allowed
from .archive_download import download_verified,safe_delete_owned
from .archive_stream_parser import iter_minute_aggregates
from .archive_materializer import materialize_archive_stream
from .archive_compaction import CompactionEvidence,record_compaction,mark_raw_deleted
from .data_capabilities import set_capability
from .footprint_lock import PrunedFootprintDay, lock_day, raw_day_pruned
from .archive_job_queue import finish_archive_job, heartbeat_archive_job

HEARTBEAT_SECONDS=300
SLOT_LOCK_BASE=0x41524D00  # 'ARM' + slot number
SLOT_WAIT_SECONDS=2


def _slots():
    from .config import settings
    return max(1,int(getattr(settings,"archive_materialize_slots",4)))


@contextlib.asynccontextmanager
async def materialize_slot(pool,slots=None):
    """Hold one of the fleet-wide materialization slots (a session advisory lock).

    Six PCs with several download lanes each would otherwise write dozens of
    archive days into the single PostgreSQL at once."""
    slots=slots or _slots()
    while True:
        # A waiting lane holds no pooled connection; only a held slot keeps one.
        con=await pool.acquire()
        held=None
        try:
            for i in range(slots):
                if await con.fetchval("SELECT pg_try_advisory_lock($1)",SLOT_LOCK_BASE+i):
                    held=SLOT_LOCK_BASE+i
                    break
        finally:
            if held is None:
                await pool.release(con)
        if held is not None:
            break
        await asyncio.sleep(SLOT_WAIT_SECONDS)
    try:
        yield held
    finally:
        try:
            await con.execute("SELECT pg_advisory_unlock($1)",held)
        finally:
            await pool.release(con)


class ArchiveClaimLost(RuntimeError):
    """The job was recovered as stale and claimed again; the newer claim owns it."""


async def _heartbeat(pool,job):
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        with contextlib.suppress(Exception):
            await heartbeat_archive_job(pool,job)


async def process_archive(pool,job,archive_root,tick_size):
    beat=asyncio.create_task(_heartbeat(pool,job)) if "attempts" in job else None
    try:
        return await _process_archive(pool,job,archive_root,tick_size)
    finally:
        if beat:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat


async def _process_archive(pool,job,archive_root,tick_size):
    async with pool.acquire() as con:
        async with con.transaction():
            await lock_day(con, job["symbol"], job["archive_date"])
            if await raw_day_pruned(con, job["symbol"], job["archive_date"]):
                raise PrunedFootprintDay("archive day was pruned; restore the complete raw day before redownloading")
    ok,why=archive_allowed(archive_root,job.get("bytes"))
    if not ok:raise RuntimeError("archive disk guard: "+why["reason"])
    dl=await download_verified(job["source_uri"],archive_root,job.get("sha256"),job.get("bytes"))
    path=dl["path"]
    try:
        async with materialize_slot(pool):
            derived=await materialize_archive_stream(
                pool,iter_minute_aggregates(path,job["symbol"],tick_size),batch_minutes=30)
        source_rows=derived["source_rows"]
        ev=CompactionEvidence(source_rows,derived["derived_candles"],derived["derived_footprint_rows"],
                              derived["min_ts"],derived["max_ts"])
        await record_compaction(pool,job["symbol"],job["archive_date"],dl["sha256"],ev,
                                {"download_bytes":dl["bytes"]})
        safe_delete_owned(path,archive_root)
        await mark_raw_deleted(pool,job["symbol"],job["archive_date"])
        if "attempts" in job:
            if not await finish_archive_job(pool,job,"done",",rows=$4,sha256=$5,last_error=NULL",
                                            source_rows,dl["sha256"]):
                raise ArchiveClaimLost(f"{job['symbol']} {job['archive_date']}")
        else:
            await pool.execute("""UPDATE trade_archive_backfill SET status='done',rows=$3,sha256=$4,
              updated_at=now(),last_error=NULL WHERE symbol=$1 AND archive_date=$2""",
              job["symbol"],job["archive_date"],source_rows,dl["sha256"])
        await set_capability(pool,job["symbol"],"trade_history","PARTIAL")
        await set_capability(pool,job["symbol"],"footprint_history","PARTIAL")
        return {"symbol":job["symbol"],"date":str(job["archive_date"]),**derived,"source_rows":source_rows}
    except BaseException:
        # Retries always download a fresh verified copy; retaining a random-named
        # raw archive only leaks disk because it cannot be addressed by the job.
        try:safe_delete_owned(path,archive_root)
        except OSError:pass
        raise
