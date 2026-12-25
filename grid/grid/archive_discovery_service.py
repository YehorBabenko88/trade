import json
from datetime import datetime,timezone
from .archive_discovery import list_symbol_archives,fallback_probe,archive_url
from .data_capabilities import set_capability

# The exchange publishes one more day every day; a finished scan is repeated.
RESCAN_HOURS=6

async def seed_discovery(pool,symbols):
    async with pool.acquire() as c:
        async with c.transaction():
            for item in symbols:
                symbol=item["symbol"] if isinstance(item,dict) else str(item)
                await c.execute("""INSERT INTO trade_archive_discovery(symbol,status)
                  VALUES($1,'queued') ON CONFLICT(symbol) DO UPDATE SET status='queued'
                  WHERE trade_archive_discovery.status IN ('done','unavailable')
                    AND trade_archive_discovery.last_scan_at<now()-$2*interval '1 hour'""",
                  symbol,RESCAN_HOURS)

# A scan is one listing request (or a probe of ``probe_days`` days, 20 s each at
# most). A claim older than this belongs to a process that stopped (crash, power
# loss, cancelled service): without recovery the symbol stayed 'running' for good,
# so its archive was never discovered again and history_analysis never passed it.
STALE_SCAN_MINUTES=30


class DiscoveryClaimLost(RuntimeError):
    """The scan was recovered as stale and claimed again; the newer claim owns it."""


async def claim_discovery(pool,stale_minutes=STALE_SCAN_MINUTES):
    async with pool.acquire() as c:
        async with c.transaction():
            row=await c.fetchrow("""SELECT * FROM trade_archive_discovery
              WHERE status IN ('queued','retry')
                 OR (status='running' AND last_scan_at<now()-($1*interval '1 minute'))
              ORDER BY COALESCE(last_scan_at,'epoch'::timestamptz),symbol
              FOR UPDATE SKIP LOCKED LIMIT 1""",int(stale_minutes))
            if not row:return None
            # clock_timestamp(): two claims in one transaction-start instant still differ.
            claimed=await c.fetchval("""UPDATE trade_archive_discovery SET status='running',
              last_scan_at=clock_timestamp(),last_error=NULL WHERE symbol=$1 RETURNING last_scan_at""",row["symbol"])
            job=dict(row);job["claimed_at"]=claimed
            return job

async def scan_symbol(pool,base_url,symbol,probe_days=30,claimed_at=None):
    """``claimed_at`` (from claim_discovery) fences the status writes: a scan whose
    claim was recovered as stale and taken again cannot overwrite the newer scan."""
    fence,fenced=("",()) if claimed_at is None else (" AND status='running' AND last_scan_at=$8",(claimed_at,))
    try:
        result=await list_symbol_archives(base_url,symbol)
        if not result["dates"]:
            result=await fallback_probe(base_url,symbol,probe_days)
        today=datetime.now(timezone.utc).date()
        dates=sorted(d for d in result["dates"] if d<today)
        async with pool.acquire() as c:
            async with c.transaction():
                for d in dates:
                    url=(result.get("urls") or {}).get(d) or archive_url(base_url,symbol,d)
                    await c.execute("""INSERT INTO trade_archive_backfill
                      (symbol,archive_date,status,source_uri) VALUES($1,$2,'queued',$3)
                      ON CONFLICT(symbol,archive_date) DO UPDATE SET
                        source_uri=EXCLUDED.source_uri,
                        attempts=CASE WHEN trade_archive_backfill.status='failed' AND NOT EXISTS(
                          SELECT 1 FROM volume_profile_1d p WHERE p.symbol=EXCLUDED.symbol
                          AND p.day=EXCLUDED.archive_date AND p.raw_pruned)
                          THEN 0 ELSE trade_archive_backfill.attempts END,
                        status=CASE WHEN trade_archive_backfill.status IN ('done','running')
                          OR (trade_archive_backfill.status='failed' AND EXISTS(
                            SELECT 1 FROM volume_profile_1d p WHERE p.symbol=EXCLUDED.symbol
                            AND p.day=EXCLUDED.archive_date AND p.raw_pruned))
                          THEN trade_archive_backfill.status ELSE 'queued' END""",symbol,d,url)
                done=await c.execute("""UPDATE trade_archive_discovery SET status=$2,mode=$3,
                  earliest_date=$4,latest_date=$5,discovered_files=$6,last_scan_at=now(),
                  last_error=NULL,details=$7::jsonb WHERE symbol=$1"""+fence,
                  symbol,"done" if dates else "unavailable",result["mode"],
                  dates[0] if dates else None,dates[-1] if dates else None,len(dates),
                  json.dumps({"remote_status":result["status"]}),*fenced)
                if fence and done.split()[-1]=="0":
                    raise DiscoveryClaimLost(symbol)  # rolls back this scan's queue rows too
        if dates:
            await set_capability(pool,symbol,"trade_history","QUEUED",
                                 {"discovered_files":len(dates),"discovery_mode":result["mode"]})
        else:
            await set_capability(pool,symbol,"trade_history","UNAVAILABLE",
                                 {"discovery_mode":result["mode"]})
        return {"symbol":symbol,"files":len(dates),"mode":result["mode"]}
    except DiscoveryClaimLost:
        raise
    except Exception as exc:
        await pool.execute("""UPDATE trade_archive_discovery SET status='retry',
          last_error=$2,last_scan_at=now() WHERE symbol=$1"""+fence.replace("$8","$3"),
          symbol,str(exc)[:4000],*fenced)
        raise
