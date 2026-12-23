async def claim_archive_job(pool,max_attempts=5):
    async with pool.acquire() as c:
        async with c.transaction():
            row=await c.fetchrow("""SELECT * FROM trade_archive_backfill
              WHERE status IN ('queued','retry') AND attempts<$1
              ORDER BY archive_date,symbol FOR UPDATE SKIP LOCKED LIMIT 1""",int(max_attempts))
            if not row:return None
            await c.execute("""UPDATE trade_archive_backfill SET status='running',
              attempts=attempts+1,updated_at=now(),last_error=NULL
              WHERE symbol=$1 AND archive_date=$2""",row["symbol"],row["archive_date"])
            job=dict(row);job["attempts"]=row["attempts"]+1
            return job

# Every write about a claimed job names the claim (status running, attempt number):
# a worker whose job was recovered as stale and claimed again cannot overwrite the
# outcome of the newer claim.
CLAIM="status='running' AND attempts=$CLAIM"

def _fence(sql,n):
    return sql.replace("$CLAIM","$"+str(n))

async def heartbeat_archive_job(pool,job):
    """Keep a long download/materialization from being recovered as stale."""
    return await pool.execute(_fence("""UPDATE trade_archive_backfill SET updated_at=now()
      WHERE symbol=$1 AND archive_date=$2 AND """+CLAIM,3),
      job["symbol"],job["archive_date"],int(job["attempts"]))

async def finish_archive_job(pool,job,status,sql_set="",*args):
    """Set a terminal status for the claimed job; returns False if the claim was lost."""
    r=await pool.execute(_fence("UPDATE trade_archive_backfill SET status=$3"+sql_set+
      ",updated_at=now() WHERE symbol=$1 AND archive_date=$2 AND "+CLAIM,4+len(args)),
      job["symbol"],job["archive_date"],status,*args,int(job["attempts"]))
    return r.split()[-1]!="0"

async def fail_archive_job(pool,job,error,max_attempts=5):
    await pool.execute("""UPDATE trade_archive_backfill SET
      status=CASE WHEN attempts<$3 THEN 'retry' ELSE 'failed' END,
      last_error=$4,updated_at=now() WHERE symbol=$1 AND archive_date=$2 AND """+_fence(CLAIM,5),
      job["symbol"],job["archive_date"],int(max_attempts),str(error)[:4000],int(job["attempts"]))

async def release_archive_job(pool,job,error):
    """Give the job back without spending one of its attempts."""
    await pool.execute("""UPDATE trade_archive_backfill SET status='retry',
      attempts=GREATEST(attempts-1,0),last_error=$3,updated_at=now()
      WHERE symbol=$1 AND archive_date=$2 AND """+_fence(CLAIM,4),
      job["symbol"],job["archive_date"],str(error)[:4000],int(job["attempts"]))

async def recover_stale_archive_jobs(pool,stale_minutes=30,max_attempts=5):
    return await pool.execute("""UPDATE trade_archive_backfill SET
      status=CASE WHEN attempts<$2 THEN 'retry' ELSE 'failed' END,
      last_error=COALESCE(last_error,'recovered stale archive worker'),updated_at=now()
      WHERE status='running' AND updated_at<now()-($1*interval '1 minute')""",
      int(stale_minutes),int(max_attempts))
