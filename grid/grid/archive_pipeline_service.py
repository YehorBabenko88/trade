import asyncio,logging
from .archive_discovery_service import DiscoveryClaimLost,claim_discovery,scan_symbol
from .archive_job_queue import claim_archive_job,fail_archive_job,finish_archive_job,recover_stale_archive_jobs,release_archive_job
from .archive_worker import process_archive
from .archive_download import ArchiveUnavailable
from .download_retry import provider_unavailable,retry_delay,wait_or_stop
from .runtime_gate import market_work_allowed
from .footprint_lock import PrunedFootprintDay

log=logging.getLogger("archive_pipeline")

async def run_discovery_worker(pool,base_url,probe_days=30,stop_event=None):
    stop_event=stop_event or asyncio.Event()
    done=failed=0
    while not stop_event.is_set() and await market_work_allowed(pool):
        job=await claim_discovery(pool)
        if not job:break
        try:
            await scan_symbol(pool,base_url,job["symbol"],probe_days,claimed_at=job.get("claimed_at"))
            done+=1
        except asyncio.CancelledError:
            raise
        except DiscoveryClaimLost:
            log.warning("archive discovery claim lost to a newer scan",
                        extra={"event":"archive_discovery_claim_lost","component":job["symbol"]})
        except Exception:
            failed+=1
            log.exception("archive discovery failed",extra={"event":"archive_discovery_failed","component":job["symbol"]})
            await wait_or_stop(stop_event,retry_delay(failed))
    return {"discovered_symbols":done,"failed_symbols":failed}

async def run_archive_worker(pool,archive_root,tick_sizes,max_attempts=5,stop_event=None,*,discovery=None):
    stop_event=stop_event or asyncio.Event()
    clock=asyncio.get_running_loop().time
    recover_after=clock()
    done=unavailable=failed=refused=0
    # A pause must stop the queue here, not only the next service cycle.
    while not stop_event.is_set() and await market_work_allowed(pool):
        if clock()>=recover_after:
            await recover_stale_archive_jobs(pool,max_attempts=max_attempts)
            recover_after=clock()+60
        waiting_for_discovery=discovery is not None and not discovery.done()
        job=await claim_archive_job(pool,max_attempts=max_attempts)
        if not job:
            if not waiting_for_discovery:break
            await wait_or_stop(stop_event,5)
            continue
        symbol=job["symbol"]
        tick=tick_sizes.get(symbol)
        if not tick:
            await fail_archive_job(pool,job,"missing tick size",max_attempts)
            failed+=1
            continue
        try:
            await process_archive(pool,job,archive_root,tick)
            done+=1;refused=0
        except ArchiveUnavailable:
            await finish_archive_job(pool,job,"unavailable",",last_error='remote archive not found'")
            unavailable+=1
        except PrunedFootprintDay as exc:
            await fail_archive_job(pool,job,exc,max_attempts=1)
            failed+=1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if provider_unavailable(exc):
                refused+=1
                await release_archive_job(pool,job,exc)
                log.warning("archive provider unavailable",extra={"event":"archive_provider_unavailable",
                            "component":f"{symbol} {str(exc)[:200]}"})
                await wait_or_stop(stop_event,retry_delay(refused))
                continue
            await fail_archive_job(pool,job,exc,max_attempts)
            failed+=1
            log.exception("archive processing failed",extra={"event":"archive_processing_failed","component":symbol})
    return {"processed":done,"unavailable":unavailable,"failed_attempts":failed}
