import asyncio,time,aiohttp
from .download_retry import retry_delay,wait_or_stop
from .runtime_gate import market_work_allowed

async def seed_backfill(pool,symbols,timeframe="1"):
    async with pool.acquire() as c:
        async with c.transaction():
            for x in symbols:
                symbol=x["symbol"] if isinstance(x,dict) else str(x)
                await c.execute("""INSERT INTO market_backfill_state(symbol,timeframe,status)
                  VALUES($1,$2,'queued') ON CONFLICT(symbol,timeframe) DO NOTHING""",symbol,str(timeframe))

async def claim_backfill(pool):
    async with pool.acquire() as c:
        async with c.transaction():
            row=await c.fetchrow("""SELECT b.*,
              COALESCE(NULLIF(i.metadata->>'launch_time','')::bigint,0) AS launch_time_ms
              FROM market_backfill_state b
              LEFT JOIN instruments i ON i.symbol=b.symbol
              WHERE b.status IN ('queued','retry') AND COALESCE(i.status,'Retired')='Trading'
                AND b.timeframe ~ '^[0-9]+$'
              ORDER BY b.updated_at
              FOR UPDATE OF b SKIP LOCKED LIMIT 1""")
            if not row:return None
            await c.execute("""UPDATE market_backfill_state SET status='running',
              attempts=attempts+1,updated_at=now(),last_error=NULL
              WHERE symbol=$1 AND timeframe=$2""",row["symbol"],row["timeframe"])
            return dict(row)

async def fetch_kline_page(base_url,symbol,interval="1",end_ms=None,limit=1000):
    params={"category":"linear","symbol":symbol,"interval":str(interval),"limit":int(limit)}
    if end_ms:params["end"]=int(end_ms)
    async with aiohttp.ClientSession() as s:
        async with s.get(base_url+"/v5/market/kline",params=params,timeout=30) as r:
            r.raise_for_status();j=await r.json()
    if j.get("retCode")!=0:raise RuntimeError(f"Bybit kline: {j.get('retMsg')}")
    return j.get("result",{}).get("list",[])

async def store_kline_page(pool,symbol,rows):
    if not rows:return None
    from datetime import datetime,timezone
    parsed=[]
    for r in rows:
        ts=datetime.fromtimestamp(int(r[0])/1000,timezone.utc)
        parsed.append((symbol,ts,r[1],r[2],r[3],r[4],r[5],r[6] if len(r)>6 else None))
    async with pool.acquire() as c:
        async with c.transaction():
            await c.executemany("""INSERT INTO ohlcv_1m(symbol,ts,open,high,low,close,volume,turnover)
              VALUES($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT(symbol,ts) DO NOTHING""",parsed)
    return min(x[1] for x in parsed),max(x[1] for x in parsed)

async def checkpoint(pool,symbol,timeframe,oldest,newest,next_end_ms):
    """Keep the cursor after every stored page, so a failure never restarts the history."""
    await pool.execute("""UPDATE market_backfill_state SET
      oldest_loaded_ts=LEAST(COALESCE(oldest_loaded_ts,$3),$3),
      newest_loaded_ts=GREATEST(COALESCE(newest_loaded_ts,$4),$4),
      next_end_ms=$5,updated_at=now() WHERE symbol=$1 AND timeframe=$2""",
      symbol,timeframe,oldest,newest,next_end_ms)

async def reopen_forward_gaps(pool,lag_minutes=15):
    """Requeue finished histories whose newest stored candle is older than ``lag_minutes``.

    The backward walk ends at the first run's start. Without this, minutes after
    it (later downtime, stopped PC) never reach ohlcv_1m."""
    return await pool.execute("""UPDATE market_backfill_state SET status='queued',updated_at=now()
      WHERE status='done' AND timeframe ~ '^[0-9]+$' AND newest_loaded_ts IS NOT NULL
        AND newest_loaded_ts<now()-($1*interval '1 minute')""",int(lag_minutes))

async def missing_ranges(pool,symbol,limit=200):
    """Unstored minutes between stored ones: [(first ms, last ms)], oldest first."""
    rows=await pool.fetch("""SELECT prev,ts FROM (SELECT ts,lag(ts) OVER (ORDER BY ts) AS prev
      FROM ohlcv_1m WHERE symbol=$1) x WHERE ts-prev>interval '1 minute' ORDER BY ts LIMIT $2""",symbol,int(limit))
    return [(int(r["prev"].timestamp()*1000)+60_000,int(r["ts"].timestamp()*1000)-60_000) for r in rows]

async def repair_missing_minutes(pool,base_url,pause=.08):
    """Fetch again every minute missing inside a finished 1m history.

    The walks only move the edges of a history; a page the exchange served
    incompletely would stay a hole forever. Stored candles are never replaced.
    Returns {symbol: (minutes missing before, minutes missing after)}."""
    out={}
    for r in await pool.fetch("""SELECT symbol FROM market_backfill_state
          WHERE timeframe='1' AND status='done' ORDER BY symbol"""):
        symbol=r["symbol"];gaps=await missing_ranges(pool,symbol)
        if not gaps:continue
        for first,last in gaps:
            end=last
            while end>=first and await market_work_allowed(pool):
                rows=[x for x in await fetch_kline_page(base_url,symbol,"1",end+59_999) if first<=int(x[0])<=end]
                if not rows:break
                await store_kline_page(pool,symbol,rows)
                end=min(int(x[0]) for x in rows)-60_000
                await asyncio.sleep(float(pause))
        count=lambda ranges:sum((b-a)//60_000+1 for a,b in ranges)
        out[symbol]=(count(gaps),count(await missing_ranges(pool,symbol)))
    return out

def _closed_end_ms(interval):
    # Bybit includes the forming candle without a cutoff. A stored partial
    # candle would later look closed and conflict with a complete row.
    interval_ms=int(interval)*60_000
    return int(time.time()*1000)//interval_ms*interval_ms-1

async def fill_forward_gap(pool,base_url,symbol,interval,newest,max_pages=500,pause=.08):
    """Fill (newest, last closed candle] walking back from the top.

    Returns the newest stored candle time once the whole gap is stored, else None.
    newest_loaded_ts may only move after the gap is complete: a partial walk would
    otherwise hide the unfilled minutes below it."""
    newest_ms=int(newest.timestamp()*1000)
    end_ms=_closed_end_ms(interval);top=None
    if end_ms<=newest_ms+int(interval)*60_000-1:return newest
    for _ in range(int(max_pages)):
        rows=await fetch_kline_page(base_url,symbol,interval,end_ms)
        if not rows:return top or newest
        lo,hi=await store_kline_page(pool,symbol,rows)
        top=hi if top is None else max(top,hi)
        lo_ms=int(lo.timestamp()*1000)
        if lo_ms<=newest_ms or len(rows)<1000:return top
        if lo_ms-1>=end_ms:raise RuntimeError(f"OHLCV forward fill stalled for {symbol}")
        end_ms=lo_ms-1
        if not await market_work_allowed(pool):return None
        await asyncio.sleep(float(pause))
    return None

async def backfill_symbol(pool,base_url,state,max_pages=50,pause=.08):
    symbol=state["symbol"];end_ms=state.get("next_end_ms");oldest=newest=None
    interval=state.get("timeframe","1")
    if state.get("newest_loaded_ts") is not None:
        filled=await fill_forward_gap(pool,base_url,symbol,interval,state["newest_loaded_ts"],pause=pause)
        if filled is None:
            # Paused or page limit: keep the claim queued, newest unchanged.
            await pool.execute("""UPDATE market_backfill_state SET status='queued',updated_at=now(),
              last_error=NULL WHERE symbol=$1 AND timeframe=$2""",symbol,interval)
            return {"symbol":symbol,"oldest":None,"newest":None,"complete":False,"pages":0}
        newest=filled
    if end_ms is None:
        end_ms=_closed_end_ms(interval)
    launch_ms=int(state.get("launch_time_ms") or 0)
    complete=False;pages=0
    for _ in range(int(max_pages)):
        rows=await fetch_kline_page(base_url,symbol,interval,end_ms)
        pages+=1
        if not rows:
            complete=True
            break
        lo,hi=await store_kline_page(pool,symbol,rows)
        oldest=lo if oldest is None else min(oldest,lo);newest=hi if newest is None else max(newest,hi)
        lo_ms=int(lo.timestamp()*1000)
        next_end=lo_ms-1
        if launch_ms and lo_ms<=launch_ms:
            complete=True;end_ms=next_end;break
        if len(rows)<1000:
            complete=True;end_ms=next_end;break
        if end_ms is not None and next_end>=int(end_ms):
            raise RuntimeError(f"OHLCV backfill stalled for {symbol}")
        end_ms=next_end
        await checkpoint(pool,symbol,state.get("timeframe","1"),lo,hi,end_ms)
        if not await market_work_allowed(pool):break
        await asyncio.sleep(float(pause))
    status="done" if complete else "queued"
    await pool.execute("""UPDATE market_backfill_state SET status=$3,
      oldest_loaded_ts=CASE WHEN $4::timestamptz IS NULL THEN oldest_loaded_ts
        ELSE LEAST(COALESCE(oldest_loaded_ts,$4),$4) END,
      newest_loaded_ts=CASE WHEN $5::timestamptz IS NULL THEN newest_loaded_ts
        ELSE GREATEST(COALESCE(newest_loaded_ts,$5),$5) END,
      next_end_ms=$6,updated_at=now(),last_error=NULL WHERE symbol=$1 AND timeframe=$2""",
      symbol,state.get("timeframe","1"),status,oldest,newest,end_ms)
    return {"symbol":symbol,"oldest":oldest,"newest":newest,"complete":complete,"pages":pages}

async def run_backfill_worker(pool,base_url,stop_event=None,max_pages=50):
    from .data_capabilities import set_capability
    stop_event=stop_event or asyncio.Event();done=chunks=failed=streak=0
    while not stop_event.is_set() and await market_work_allowed(pool):
        state=await claim_backfill(pool)
        if not state:break
        try:
            r=await backfill_symbol(pool,base_url,state,max_pages=max_pages)
            chunks+=1;streak=0
            if r["complete"]:
                done+=1
                await set_capability(pool,state["symbol"],"ohlcv_history","READY",
                                     {"source":"bybit_rest","backfill":"complete"})
            else:
                await set_capability(pool,state["symbol"],"ohlcv_history","PARTIAL",
                                     {"source":"bybit_rest","backfill":"continuing"})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failed+=1;streak+=1
            await pool.execute("""UPDATE market_backfill_state SET status='retry',last_error=$3,
              updated_at=now() WHERE symbol=$1 AND timeframe=$2""",
              state["symbol"],state.get("timeframe","1"),str(exc)[:4000])
            await wait_or_stop(stop_event,retry_delay(streak))
    return {"completed":done,"chunks":chunks,"failed":failed}
