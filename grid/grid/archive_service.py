import asyncio,os,logging
import asyncpg
import psutil
from .service import prepare_database,bootstrap_logging
from .config import settings
from .bybit import configured_linear_symbols as linear_symbols
from .archive_discovery_service import seed_discovery
from .market_backfill import seed_backfill,run_backfill_worker,reopen_forward_gaps,repair_missing_minutes
from . import derivatives_backfill,orderbook_archive,book_tape_archive
from .archive_pipeline_service import run_discovery_worker,run_archive_worker
from .background_guard import background_work_allowed
from .download_lanes import download_lanes
from .maintenance import cleanup_orphan_archive_files,cleanup_owned_temp_files
from .download_retry import recover_stale_backfills,wait_or_stop
from .history_analysis import HistoryAnalysis
from .cluster_history import ClusterJob
from . import untouched
from . import resources

log=logging.getLogger("archive_service")

async def _history_loop(pool,archives,stop_event,work,seconds=60):
    while True:
        await recover_stale_backfills(pool)
        await work()
        if archives.done() or stop_event.is_set():return
        await wait_or_stop(stop_event,seconds)

async def run_history(pool,archives,stop_event):
    """Look for history work every minute while the (hours long) archive queue runs.

    OHLCV and derivatives histories loop independently: a derivatives walk can take
    hours, and a claim abandoned by a stopped process must not wait for it."""
    async def ohlcv():
        await reopen_forward_gaps(pool)
        await run_backfill_worker(pool,settings.bybit_rest_url,stop_event,max_pages=50)
    async def derivatives():
        await derivatives_backfill.run_worker(pool,settings.bybit_rest_url,stop_event,max_pages=50)
    async def newest_derivatives():
        # The walk above only goes back; without this every series ends at its first run.
        try:await derivatives_backfill.extend_forward(pool,settings.bybit_rest_url)
        except asyncio.CancelledError:raise
        except Exception:
            log.exception("derivatives extension failed",extra={"event":"derivatives_extension_failed"})
    async def holes():
        try:
            for symbol,(before,after) in (await repair_missing_minutes(pool,settings.bybit_rest_url)).items():
                log.log(logging.WARNING if after else logging.INFO,"missing minutes fetched again",extra={
                    "event":"ohlcv_gap_repair","component":f"{symbol} missing={before} left={after}"})
        except asyncio.CancelledError:raise
        except Exception:
            log.exception("candle gap repair failed",extra={"event":"ohlcv_gap_repair_failed"})
    await asyncio.gather(_history_loop(pool,archives,stop_event,ohlcv),
                         _history_loop(pool,archives,stop_event,holes,seconds=3600),
                         _history_loop(pool,archives,stop_event,derivatives),
                         _history_loop(pool,archives,stop_event,newest_derivatives,seconds=300))

async def analyze_history(stop_event=None):
    """The replay of all stored minutes: hours of CPU. In the coordinator every
    stretch of it held up heartbeats and assignments, so it runs in this process.
    Its own pool: a query over old minutes may take longer than the 30 s of db.pool."""
    async with asyncpg.create_pool(settings.postgres_dsn,min_size=1,max_size=3,command_timeout=900) as pool:
        await HistoryAnalysis(pool).run(stop_event)

async def follow_clusters(stop_event):
    """Cluster bars and patterns: every minute the live ones, then finished days."""
    async with asyncpg.create_pool(settings.postgres_dsn,min_size=1,max_size=2,command_timeout=300) as pool:
        await ClusterJob(pool,settings.market_symbols).run(stop_event)

async def follow_untouched(stop_event):
    """Touches of POCs and levels in minutes that came after the live trackers had passed them."""
    async with asyncpg.create_pool(settings.postgres_dsn,min_size=1,max_size=2,command_timeout=300) as pool:
        await untouched.run(pool,settings.market_symbols,stop_event)

async def service_loop(stop_event=None):
    stop_event=stop_event or asyncio.Event()
    db=await prepare_database()
    os.makedirs(settings.archive_root,exist_ok=True)
    # Downloads killed mid-way (power loss, SIGKILL) leave .part and raw files the
    # in-process cleanup never saw; only this PC writes its archive root.
    swept=cleanup_owned_temp_files(settings.archive_root,3600)+cleanup_orphan_archive_files(settings.archive_root,3600)
    if swept:log.info("archive cache swept",extra={"event":"archive_cache_swept","component":str(swept)})
    async def book_symbols():
        return [x["symbol"] for x in await linear_symbols(settings.bybit_rest_url)]
    # Its own task: replaying the order books takes hours and must not hold up the cycles below.
    books=asyncio.create_task(orderbook_archive.run(db.pool,settings.archive_root,book_symbols,stop_event))
    scalp=asyncio.create_task(book_tape_archive.run(db.pool,settings.archive_root,stop_event))
    history=asyncio.create_task(analyze_history(stop_event))
    clusters=asyncio.create_task(follow_clusters(stop_event))
    touches=asyncio.create_task(follow_untouched(stop_event))
    try:
        await _pipeline_loop(db,stop_event)
    finally:
        books.cancel()
        scalp.cancel()
        history.cancel()
        clusters.cancel()
        touches.cancel()
        await asyncio.gather(books,scalp,history,clusters,touches,return_exceptions=True)

async def _pipeline_loop(db,stop_event):
    while not stop_event.is_set():
        try:
            allowed,reasons=await background_work_allowed(db.pool)
            if not allowed:
                log.info("archive pipeline paused by resource guard",extra={"event":"archive_resource_pause","component":",".join(reasons)})
                try: await asyncio.wait_for(stop_event.wait(),timeout=15)
                except asyncio.TimeoutError: pass
                continue
            cleanup_owned_temp_files(settings.archive_root);cleanup_orphan_archive_files(settings.archive_root)
            xs=await linear_symbols(settings.bybit_rest_url)
            await seed_discovery(db.pool,xs)
            await seed_backfill(db.pool,xs)
            await derivatives_backfill.seed(db.pool,xs)
            ticks={x["symbol"]:x["tick_size"] for x in xs}
            lanes=max(1,download_lanes(resources.snapshot(),max_lanes=settings.archive_max_lanes,
                                       cpu_limit=settings.resource_cpu_limit,
                                       ram_limit=settings.resource_ram_limit,
                                       min_disk_gb=settings.resource_disk_free_gb,
                                       reserve_cores=settings.resource_reserve_cores))
            log.info("archive download lanes",extra={"event":"archive_lanes","component":str(lanes)})
            discovery=asyncio.create_task(
                run_discovery_worker(db.pool,settings.bybit_archive_base_url,
                                     settings.archive_probe_days,stop_event),
            )
            archives=asyncio.gather(
                discovery,
                *(run_archive_worker(db.pool,settings.archive_root,ticks,5,stop_event,discovery=discovery)
                  for _ in range(lanes)),
            )
            await asyncio.gather(archives,run_history(db.pool,archives,stop_event))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("archive pipeline cycle failed",extra={"event":"archive_pipeline_cycle_failed"})
        try:
            await asyncio.wait_for(stop_event.wait(),timeout=30)
        except asyncio.TimeoutError:
            pass

def yield_to_live_work():
    """Below normal priority, inherited by the Math processes started here: on a PC that
    also collects live data, history must never delay it."""
    try:
        psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name=="nt" else 10)
    except (psutil.Error,OSError):
        log.warning("process priority unchanged",extra={"event":"archive_priority_unchanged"})

def main():
    bootstrap_logging()
    yield_to_live_work()
    asyncio.run(service_loop())

if __name__=="__main__":
    main()
