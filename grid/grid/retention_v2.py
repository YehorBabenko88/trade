import asyncio,logging
from datetime import datetime,time,timedelta,timezone
from .footprint_lock import lock_day
log=logging.getLogger("retention_v2")
# Whole-day footprint deletes can outrun the pool's 30 s command timeout.
DAY_TIMEOUT=900

TABLE_TS={"market_events":"event_ts","orderbook_snapshots":"ts","footprint_1m":"ts",
          "candles_1m":"ts","derivatives_metrics":"ts",
          # D-2: derived tables written per minute by the feature/level pipelines.
          # Their required consumer is history_analysis (watermark = analyzed_through).
          "market_features_1m":"ts","level_events":"event_ts","poc_lifecycle":"source_ts"}
# Rows a dataset keeps whatever their age: level events that ML samples reference
# (foreign key), POCs that are still open (restored into the live tracker).
KEEP_SQL={"level_events":"NOT EXISTS (SELECT 1 FROM ml_event_samples s WHERE s.event_id=t.id)",
          "poc_lifecycle":"t.status='ACCEPTED'"}
# Preserve captured L2 while the matching timestamp has no uninterrupted
# compressed exchange archive. A completed simulation alone is insufficient:
# old replays removed the ZIP after processing.
BOOK_ARCHIVED_DAYS = """orderbook_archive_files f JOIN orderbook_archive_days d
    ON d.symbol=f.symbol AND d.day=f.day AND d.sha256=f.sha256 AND d.bytes=f.bytes
    AND d.strategy_id='density_bounce' AND d.status='done' AND d.gaps=0"""
BOOK_COVERAGE = f"""(t.event_type<>'orderbook_snapshot' OR EXISTS (
  SELECT 1 FROM {BOOK_ARCHIVED_DAYS}
  WHERE f.symbol=t.symbol AND f.day=(t.event_ts AT TIME ZONE 'UTC')::date
    AND t.event_ts>=d.first_ts AND t.event_ts<=d.last_ts))"""
KEEP_SQL["market_events"] = BOOK_COVERAGE
# market_event_blocks packs live events into compressed blocks; the packer is a
# required consumer, so a row at or before its watermark is in a block. While it is
# active, a packed order book snapshot may go even without an exchange archive. A
# row that arrived after the packer's last late-row scan (worker WAL replay into an
# already packed window) stays until the scan has merged it into its block.
PACKER_ACTIVE = """EXISTS (SELECT 1 FROM retention_consumers pc WHERE pc.dataset='market_events'
    AND pc.consumer='event_block_pack' AND pc.required AND pc.active)"""
PACK_LATE = f"""(NOT {PACKER_ACTIVE}
  OR t.ingest_ts<(SELECT ps.late_scan_from FROM market_event_pack_state ps WHERE ps.singleton))"""
KEEP_SQL["market_events"] = f"{PACK_LATE} AND ({PACKER_ACTIVE} OR {BOOK_COVERAGE})"
DERIVED_DATASETS=("market_features_1m","level_events","poc_lifecycle")
DERIVED_CONSUMER="history_analysis"
# historical_levels: one row per period and side, small. Active levels are kept;
# inactive ones beyond the newest LEVELS_MAX_PER_SERIES per (symbol, timeframe) go.
LEVELS_MAX_PER_SERIES=100_000

# Kept book snapshots must not be read again on every pass, so market_events goes in
# parts: everything else through its own partial index, and snapshots day by day,
# only days with an archive (all of them at once while the packer is active).
MARKET_EVENTS_SQL=["""CREATE INDEX IF NOT EXISTS market_events_not_book_idx
  ON market_events(symbol,event_ts) WHERE event_type<>'orderbook_snapshot'"""]
BOOK_DAYS_SQL=f"""SELECT f.symbol,min(d.first_ts) AS first_ts,max(d.last_ts) AS last_ts
  FROM {BOOK_ARCHIVED_DAYS}
  WHERE d.first_ts<now()-($1::int*interval '1 day')
    AND d.last_ts>=(SELECT min(event_ts) FROM market_events WHERE symbol=f.symbol)
  GROUP BY f.symbol,f.day ORDER BY f.symbol,f.day"""

FOOTPRINT_DELETE_LOCK=0x46504432  # one footprint deletion at a time across the fleet
DAY=timedelta(days=1)
FOOTPRINT_DELETE_DAYS_PER_PASS=20

async def register_consumer(pool,dataset,consumer,required=True,active=True):
    await pool.execute("""INSERT INTO retention_consumers(dataset,consumer,required,active)
      VALUES($1,$2,$3,$4)
      ON CONFLICT(dataset,consumer) DO UPDATE SET required=EXCLUDED.required,
      active=EXCLUDED.active,updated_at=now()""",dataset,consumer,bool(required),bool(active))

async def cleanup_dataset_safe(pool,dataset,retention_days,batch_size=10000,max_batches=20,*,gate=None):
    """``gate``: optional ``async gate(executor) -> bool`` checked before every
    batch/day; a False answer (fleet not ACTIVE) ends the pass early."""
    if dataset not in TABLE_TS:raise ValueError("unsupported dataset")
    if any(type(x) is not int for x in (retention_days,batch_size,max_batches)) or retention_days<0 or batch_size<1 or max_batches<1:
        raise ValueError("retention_days must be nonnegative; batch_size and max_batches positive")
    if dataset=="footprint_1m":
        return await delete_compacted_days(pool,retention_days,max_days=min(max_batches,FOOTPRINT_DELETE_DAYS_PER_PASS),gate=gate)
    if dataset!="market_events":
        return await _delete_batches(pool,dataset,retention_days,batch_size,max_batches,gate=gate)
    # The parts share the pass's batch budget; what is left waits for the next pass.
    left=[max_batches]
    deleted=await _delete_batches(pool,dataset,retention_days,batch_size,left,
                                  where="AND t.event_type<>'orderbook_snapshot'",gate=gate)
    if left[0]<1 or not await pool.fetchval("""SELECT count(*) FROM retention_consumers
          WHERE dataset='market_events' AND required=true AND active=true"""):
        return deleted
    book="AND t.event_type='orderbook_snapshot'"
    if await pool.fetchval(f"SELECT {PACKER_ACTIVE}"):
        return deleted+await _delete_batches(pool,dataset,retention_days,batch_size,left,where=book,gate=gate)
    for d in await pool.fetch(BOOK_DAYS_SQL,retention_days):
        if left[0]<1:break
        deleted+=await _delete_batches(pool,dataset,retention_days,batch_size,left,gate=gate,
            where=book+" AND t.symbol=$4 AND t.event_ts BETWEEN $5 AND $6",args=(d["symbol"],d["first_ts"],d["last_ts"]))
    return deleted


async def _delete_batches(pool,dataset,retention_days,batch_size,budget,*,where="",args=(),gate=None):
    """Delete batches of ``dataset`` rows that match ``where`` until none is left or
    ``budget`` (a number, or a one-item list that is counted down) is used up."""
    left=budget if isinstance(budget,list) else [budget]
    ts=TABLE_TS[dataset]; deleted=0
    keep=f"AND {KEEP_SQL[dataset]}" if dataset in KEEP_SQL else ""
    sql=f"""WITH safe AS (
      SELECT cw.symbol,min(cw.consumed_through) AS safe_through
      FROM retention_consumers rc
      JOIN consumer_watermarks cw
        ON cw.dataset=rc.dataset AND cw.consumer=rc.consumer
      WHERE rc.dataset=$3 AND rc.required=true AND rc.active=true
      GROUP BY cw.symbol
      HAVING count(*)=(SELECT count(*) FROM retention_consumers
                      WHERE dataset=$3 AND required=true AND active=true)
             AND bool_and(cw.consumed_through IS NOT NULL)
    ), doomed AS (
      SELECT t.tableoid,t.ctid FROM {dataset} t
      JOIN safe w ON w.symbol=t.symbol
      WHERE t.{ts}<now()-($1::int*interval '1 day') AND t.{ts}<=w.safe_through
      {where} {keep}
      AND NOT EXISTS (
        SELECT 1 FROM retention_holds h WHERE h.dataset=$3
        AND (h.symbol IS NULL OR h.symbol=t.symbol)
        AND (h.expires_at IS NULL OR h.expires_at>now())
        AND (h.from_ts IS NULL OR t.{ts}>=h.from_ts)
        AND (h.through_ts IS NULL OR t.{ts}<=h.through_ts)
      )
      LIMIT $2
    ) DELETE FROM {dataset} t USING doomed d WHERE t.tableoid=d.tableoid AND t.ctid=d.ctid"""
    async with pool.acquire() as c:
        # Stabilize required-consumer membership and retention holds for each delete
        # batch. Watermarks only rise, so they need no lock (see _delete_compacted_day).
        while left[0]>0:
            if gate is not None and not await gate(c):
                left[0]=0
                break
            left[0]-=1
            async with c.transaction():
                await c.execute("LOCK TABLE retention_consumers, retention_holds IN SHARE MODE")
                required = await c.fetchval(
                    "SELECT count(*) FROM retention_consumers "
                    "WHERE dataset=$1 AND required=true AND active=true", dataset
                )
                if not required:
                    log.info("retention blocked: no required consumers registered",
                             extra={"event":"retention_blocked","dataset":dataset})
                    break
                r=await c.execute(sql,int(retention_days),int(batch_size),dataset,*args)
            n=int(r.split()[-1]);deleted+=n
            if n<int(batch_size):break
            await asyncio.sleep(.05)
    return deleted


class FootprintDayChanged(Exception):
    """The stored minutes no longer match what was compacted."""


async def delete_compacted_days(pool,retention_days,now=None,*,max_days=FOOTPRINT_DELETE_DAYS_PER_PASS,gate=None):
    """Delete minute footprint of whole UTC days past ``retention_days``.

    A day goes only when its compaction record is current and still matches the
    stored minutes exactly (rows, minutes, volume), every required consumer has
    passed it and no hold touches it. Each day is one transaction, so a day is
    either complete or gone. A day that no longer matches is marked stale and
    kept for the next compaction pass. Returns the number of deleted rows.
    """
    cutoff=(now or datetime.now(timezone.utc))-timedelta(days=retention_days)
    deleted=days=0
    async with pool.acquire() as c:
        symbols=[r["symbol"] for r in await c.fetch("SELECT DISTINCT symbol FROM volume_profile_1d ORDER BY symbol")]
        for symbol in symbols:
            if days >= max_days:
                break
            current={r["day"] for r in await c.fetch(
                "SELECT day FROM volume_profile_1d WHERE symbol=$1 AND NOT stale",symbol)}
            cursor=datetime(1970,1,1,tzinfo=timezone.utc)
            while True:
                # One index probe per stored day.
                ts=await c.fetchval("SELECT min(ts) FROM footprint_1m WHERE symbol=$1 AND ts>=$2",symbol,cursor)
                if ts is None:break
                day=ts.astimezone(timezone.utc).date()
                start=datetime.combine(day,time(0),tzinfo=timezone.utc);cursor=start+DAY
                if cursor>cutoff:break
                if day not in current:continue
                if gate is not None and not await gate(c):
                    return deleted
                try:
                    async with c.transaction():
                        n=await _delete_compacted_day(c,symbol,day,start,cursor)
                except FootprintDayChanged:
                    async with c.transaction():
                        await lock_day(c, symbol, day)
                        await c.execute("UPDATE volume_profile_1d SET stale=true WHERE symbol=$1 AND day=$2 AND NOT raw_pruned",symbol,day)
                    log.warning("stored footprint differs from its compaction record; day kept",
                                extra={"event":"footprint_day_changed","component":f"{symbol} {day}"})
                    continue
                if n is None:return deleted
                if n:
                    deleted+=n;days+=1
                    if days >= max_days:
                        break
                    await asyncio.sleep(.02)
    if deleted:
        log.info("compacted footprint deleted",extra={"event":"footprint_deleted",
                 "component":str({"days":days,"rows":deleted})})
    return deleted


async def _delete_compacted_day(c,symbol,day,start,end):
    """Rows deleted, 0 when the day must stay, None when no consumer is registered."""
    await c.execute("SELECT pg_advisory_xact_lock($1)",FOOTPRINT_DELETE_LOCK)
    await lock_day(c, symbol, day)
    # Consumer membership and holds are frozen for the transaction. Watermarks are
    # not locked: they only rise (GREATEST), so a concurrent write can only make a
    # stale read more conservative, and locking them stalled every live minute for
    # the length of a whole-day delete.
    await c.execute("LOCK TABLE retention_consumers, retention_holds IN SHARE MODE")
    gate=await c.fetchrow("""SELECT count(*) AS required,
      count(*) FILTER (WHERE cw.consumed_through>=$2) AS passed
      FROM retention_consumers rc LEFT JOIN consumer_watermarks cw
        ON cw.dataset=rc.dataset AND cw.consumer=rc.consumer AND cw.symbol=$1
      WHERE rc.dataset='footprint_1m' AND rc.required AND rc.active""",symbol,end-timedelta(microseconds=1))
    if not gate["required"]:
        log.info("retention blocked: no required consumers registered",
                 extra={"event":"retention_blocked","dataset":"footprint_1m"})
        return None
    if gate["passed"]<gate["required"]:return 0
    if await c.fetchval("""SELECT EXISTS(SELECT 1 FROM trade_archive_backfill
      WHERE symbol=$1 AND archive_date=$2 AND status IN ('queued','retry','running','failed'))""",symbol,day):
        return 0
    if await c.fetchval("""SELECT EXISTS(SELECT 1 FROM retention_holds
      WHERE dataset='footprint_1m' AND (symbol IS NULL OR symbol=$1)
      AND (expires_at IS NULL OR expires_at>now())
      AND (from_ts IS NULL OR from_ts<$3) AND (through_ts IS NULL OR through_ts>=$2))""",symbol,start,end):
        return 0
    # Count what is really deleted, in the same statement. Rows first, record
    # second: the order in which the archive materializer locks them.
    gone=await c.fetchrow("""WITH gone AS (
        DELETE FROM footprint_1m WHERE symbol=$1 AND ts>=$2 AND ts<$3 RETURNING ts,volume)
      SELECT count(*) AS rows,count(DISTINCT ts) AS minutes,COALESCE(sum(volume),0) AS volume FROM gone""",
      symbol,start,end,timeout=DAY_TIMEOUT)
    if not gone["rows"]:return 0
    record=await c.fetchrow("""SELECT raw_rows,raw_minutes,volume,profile_rows,buy_volume,sell_volume
      FROM volume_profile_1d WHERE symbol=$1 AND day=$2 AND NOT stale AND NOT raw_pruned FOR UPDATE""",symbol,day)
    if record is None or (gone["rows"],gone["minutes"],gone["volume"])!=(record["raw_rows"],record["raw_minutes"],record["volume"]):
        raise FootprintDayChanged  # rolls the deletion back
    profile=await c.fetchrow("""SELECT count(*) AS rows,COALESCE(sum(volume),0) AS volume,
      COALESCE(sum(buy_volume),0) AS buy_volume,COALESCE(sum(sell_volume),0) AS sell_volume
      FROM footprint_profile_1h WHERE symbol=$1 AND ts>=$2 AND ts<$3""",symbol,start,end,timeout=DAY_TIMEOUT)
    if (profile["rows"],profile["volume"],profile["buy_volume"],profile["sell_volume"]) != (
        record["profile_rows"],record["volume"],record["buy_volume"],record["sell_volume"]
    ):
        raise FootprintDayChanged
    await c.execute("UPDATE volume_profile_1d SET raw_pruned=true WHERE symbol=$1 AND day=$2",symbol,day)
    return gone["rows"]


BOUND_LEVELS_SQL="""WITH series AS (
  SELECT DISTINCT symbol,timeframe FROM historical_levels WHERE NOT active),
doomed AS (
  SELECT h.ctid FROM series s CROSS JOIN LATERAL (
    SELECT ctid FROM historical_levels h
    WHERE h.symbol=s.symbol AND h.timeframe=s.timeframe AND NOT h.active
    ORDER BY h.source_ts DESC OFFSET $1 LIMIT $2) h)
DELETE FROM historical_levels t USING doomed d WHERE t.ctid=d.ctid"""


async def bound_historical_levels(pool,max_per_series=LEVELS_MAX_PER_SERIES,batch_size=10000,max_batches=20,*,gate=None):
    """Keep at most ``max_per_series`` inactive levels per (symbol, timeframe), newest
    first; active levels are never deleted. Returns rows deleted."""
    if any(type(x) is not int for x in (max_per_series,batch_size,max_batches)) or max_per_series<0 or batch_size<1:
        raise ValueError("max_per_series nonnegative; batch_size positive")
    deleted=0
    for _ in range(max_batches):
        if gate is not None and not await gate(pool):
            break
        n=int((await pool.execute(BOUND_LEVELS_SQL,max_per_series,batch_size)).split()[-1])
        deleted+=n
        if n==0:break
        await asyncio.sleep(.02)
    return deleted


async def retention_backlog(pool,dataset,retention_days):
    """Planner estimate of rows past policy age; avoids a periodic full COUNT scan."""
    if dataset not in TABLE_TS:raise ValueError("unsupported dataset")
    ts=TABLE_TS[dataset]
    keep=f" AND {KEEP_SQL[dataset]}" if dataset in KEEP_SQL else ""
    plan=await pool.fetchval(
        f"EXPLAIN (FORMAT JSON) SELECT 1 FROM {dataset} t WHERE t.{ts}<now()-($1::int*interval '1 day'){keep}",
        int(retention_days))
    if isinstance(plan,str):
        import json
        plan=json.loads(plan)
    try:return max(0,int(plan[0]["Plan"]["Plan Rows"]))
    except (TypeError,KeyError,IndexError,ValueError):return 0
