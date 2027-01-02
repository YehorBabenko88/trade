from .exact_numeric import exact_row
from datetime import timezone
from .footprint_compaction import mark_stale
from .footprint_lock import PrunedFootprintDay, lock_day, raw_day_pruned

# Features made from a minute that lacked more than this share of its volume are no
# longer fit for learning once the complete minute is known.
MISSED_SHARE=.01


async def _incomplete_live_minute(conn,row):
    """Missed share of the volume when the archive holds more trades than the stored minute, else None."""
    stored=await conn.fetchrow(
        "SELECT trade_count,COALESCE(buy_volume,0)+COALESCE(sell_volume,0) AS volume FROM candles_1m WHERE symbol=$1 AND ts=$2",
        row["symbol"],row["ts"])
    if stored is None:
        return 1.0
    if int(row["trade_count"])<=int(stored["trade_count"] or 0):
        return None
    whole=float(row["buy_volume"])+float(row["sell_volume"])
    return 1-float(stored["volume"])/whole if whole>0 else 0.0


async def store_derived_minute(conn,row):
    day = row["ts"].astimezone(timezone.utc).date()
    await lock_day(conn, row["symbol"], day)
    if await raw_day_pruned(conn, row["symbol"], day):
        raise PrunedFootprintDay("archive day was pruned; restore the complete raw day before rewriting")
    # A minute that features were made from is replaced only when the live stream
    # had missed trades of it (the exchange's file holds more). The features then
    # stay as they were, but are marked unfit when they missed much: models never
    # learn from a minute that did not look like that.
    consumed=await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM market_features_1m WHERE symbol=$1 AND ts=$2)",
        row["symbol"],row["ts"],
    )
    missed=await _incomplete_live_minute(conn,row) if consumed else None
    if consumed and missed is None:
        # Existing downstream consumption is valid compaction evidence only when
        # the canonical minute still has materialized footprint rows.
        return int(await conn.fetchval(
            "SELECT count(*) FROM footprint_1m WHERE symbol=$1 AND ts=$2",
            row["symbol"],row["ts"],
        ) or 0)
    accepted=await conn.fetchval("""INSERT INTO candles_1m
      (symbol,ts,open,high,low,close,buy_volume,sell_volume,delta,trade_count,poc_price,quality_status,quality_reasons)
      VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'ARCHIVE', '[]'::jsonb)
      ON CONFLICT(symbol,ts) DO UPDATE SET open=EXCLUDED.open,high=EXCLUDED.high,low=EXCLUDED.low,
      close=EXCLUDED.close,buy_volume=EXCLUDED.buy_volume,sell_volume=EXCLUDED.sell_volume,
      delta=EXCLUDED.delta,trade_count=EXCLUDED.trade_count,poc_price=EXCLUDED.poc_price,
      quality_status='ARCHIVE',quality_reasons='[]'::jsonb
      WHERE EXCLUDED.trade_count >= candles_1m.trade_count
      RETURNING TRUE""",
      *exact_row((row["symbol"],row["ts"],row["open"],row["high"],row["low"],row["close"],
      row["buy_volume"],row["sell_volume"],row["delta"],row["trade_count"],row["poc_price"])))
    if not accepted:
        # A more complete canonical live minute won the trade_count fence.
        return int(await conn.fetchval(
            "SELECT count(*) FROM footprint_1m WHERE symbol=$1 AND ts=$2",
            row["symbol"],row["ts"],
        ) or 0)
    if missed is not None and missed>MISSED_SHARE:
        await conn.execute("""UPDATE market_features_1m SET eligible=false,quality_status='DEGRADED',
          features=features||'{"eligible":false,"data_quality":"DEGRADED","corrected_by_archive":true}'::jsonb
          WHERE symbol=$1 AND ts=$2""",row["symbol"],row["ts"])
    # Footprint is one versioned object with its candle. Replace the complete
    # minute so levels from an older/live aggregation cannot survive as ghosts.
    await conn.execute("DELETE FROM footprint_1m WHERE symbol=$1 AND ts=$2",row["symbol"],row["ts"])
    # A compacted day whose minute changed must be recomputed before retention.
    await mark_stale(conn,row["symbol"],row["ts"])
    values=[]
    for price,x in row["levels"].items():
        buy=x["buy"];sell=x["sell"]
        values.append(exact_row((row["symbol"],row["ts"],price,buy,sell,buy-sell,buy+sell,x["buy_count"],x["sell_count"])))
    if values:
        await conn.executemany("""INSERT INTO footprint_1m
          (symbol,ts,price,buy_volume,sell_volume,delta,volume,buy_count,sell_count)
          VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""",values)
    return len(values)

async def materialize_archive(pool,aggregates):
    candles=levels=0;min_ts=max_ts=None
    async with pool.acquire() as c:
        async with c.transaction():
            for row in aggregates:
                materialized_levels=await store_derived_minute(c,row)
                if not materialized_levels:
                    raise RuntimeError("archive minute has no verified canonical footprint")
                candles+=1;levels+=materialized_levels
                min_ts=row["ts"] if min_ts is None else min(min_ts,row["ts"])
                max_ts=row["ts"] if max_ts is None else max(max_ts,row["ts"])
    return {"derived_candles":candles,"derived_footprint_rows":levels,"min_ts":min_ts,"max_ts":max_ts}

async def materialize_archive_stream(pool,aggregates,batch_minutes=30):
    candles=levels=source_rows=0;min_ts=max_ts=None;batch=[]
    async def flush(items):
        nonlocal candles,levels,source_rows,min_ts,max_ts
        if not items:return
        async with pool.acquire() as c:
            async with c.transaction():
                for row in items:
                    materialized_levels=await store_derived_minute(c,row)
                    if not materialized_levels:
                        raise RuntimeError("archive minute has no verified canonical footprint")
                    candles+=1;levels+=materialized_levels;source_rows+=int(row["trade_count"])
                    min_ts=row["ts"] if min_ts is None else min(min_ts,row["ts"])
                    max_ts=row["ts"] if max_ts is None else max(max_ts,row["ts"])
    for row in aggregates:
        batch.append(row)
        if len(batch)>=int(batch_minutes):
            await flush(batch);batch=[]
    await flush(batch)
    return {"source_rows":source_rows,"derived_candles":candles,
            "derived_footprint_rows":levels,"min_ts":min_ts,"max_ts":max_ts}
