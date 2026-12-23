"""Shared rules for the download loops: provider refusals, waiting, abandoned claims."""
import asyncio

import aiohttp

RETRY_FIRST_SECONDS=5.0
RETRY_MAX_SECONDS=600.0

def provider_unavailable(exc):
    """The provider refused or is unreachable: says nothing about the requested file."""
    if isinstance(exc,aiohttp.ClientResponseError):
        return exc.status in (403,408,429) or exc.status>=500
    return isinstance(exc,(aiohttp.ClientConnectionError,aiohttp.ClientPayloadError,asyncio.TimeoutError))

def retry_delay(failures):
    """5 s, doubled per consecutive failure, at most 10 minutes."""
    return min(RETRY_MAX_SECONDS,RETRY_FIRST_SECONDS*2**min(max(0,int(failures)-1),20))

async def wait_or_stop(stop_event,seconds):
    try:await asyncio.wait_for(stop_event.wait(),timeout=seconds)
    except asyncio.TimeoutError:pass

async def recover_stale_backfills(pool,stale_minutes=10):
    """Requeue claims of a stopped process. Live claims refresh updated_at on every page."""
    return await pool.execute("""UPDATE market_backfill_state SET status='retry',
      last_error=COALESCE(last_error,'recovered stale backfill worker'),updated_at=now()
      WHERE status='running' AND updated_at<now()-($1*interval '1 minute')""",int(stale_minutes))
