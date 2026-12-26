"""Schedule scalping replay only where both exchange archives are available."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import tempfile

from .archive_download import download_verified
from .config import settings
from .download_retry import wait_or_stop
from . import orderbook_archive as book, orderbook_archive_store as store
from .runtime_gate import market_work_allowed
from .strategy_journal import SCALP, run_math, store_trades

log = logging.getLogger("book_tape_archive")

# Only completed periods, with historic crossings tested before the replay day.
# A level formed during the day carries its own close time to Math.
LEVEL_SQL = """WITH candles AS MATERIALIZED (
    SELECT ts,high,low FROM ohlcv_1m WHERE symbol=$1 AND ts>=$2 AND ts<$4
  ), frames(name,width,n) AS (VALUES ('1h',interval '1 hour',60),
    ('4h',interval '4 hours',240),('1d',interval '1 day',1440)),
  bars AS (
    SELECT f.name, f.width, date_bin(f.width,c.ts,'2000-01-01 00:00+00'::timestamptz) AS bucket,
      max(c.high) AS high,min(c.low) AS low
    FROM candles c CROSS JOIN frames f GROUP BY 1,2,3,f.n HAVING count(*)=f.n
  ), levels AS (
    SELECT b.name,b.bucket+b.width AS available,q.kind,q.price
    FROM bars b CROSS JOIN LATERAL (VALUES ('HIGH',b.high),('LOW',b.low)) q(kind,price)
  )
  SELECT (extract(epoch FROM l.available)*1000)::bigint,l.name,l.kind,l.price
  FROM levels l WHERE l.available<$4 AND l.price>0 AND NOT EXISTS (
    SELECT 1 FROM candles c WHERE c.ts>=l.available AND c.ts<$3
    AND (l.kind='HIGH' AND c.high>=l.price OR l.kind='LOW' AND c.low<=l.price))
  ORDER BY l.available,l.name,l.kind"""


async def seed(pool):
    await pool.execute("""INSERT INTO orderbook_archive_days(strategy_id,strategy_version,symbol,day,priority)
      SELECT $1,$2,f.symbol,f.day,b.priority FROM orderbook_archive_files f
      JOIN orderbook_archive_days b ON b.symbol=f.symbol AND b.day=f.day
        AND b.strategy_id=$3 AND b.strategy_version=$4 AND b.status='done'
      JOIN trade_archive_backfill t ON t.symbol=f.symbol AND t.archive_date=f.day
        AND t.status='done' AND t.source_uri IS NOT NULL
      JOIN archive_compaction_manifests m ON m.symbol=f.symbol AND m.archive_date=f.day
        AND m.status IN ('VERIFIED','COMPACTED')
      ON CONFLICT DO NOTHING""", *SCALP, *book.DENSITY)


async def process(pool, job, root, math=run_math, fetch=download_verified):
    symbol, day = job["symbol"], job["day"]
    start = datetime.combine(day, datetime.min.time(), timezone.utc)
    day_ms = int(start.timestamp() * 1000)
    source_book = store.archive_path(root, symbol, day)
    if not source_book.is_file():
        raise book.LocalArchiveMissing("retained order book is missing from this archive node")
    receipt = await pool.fetchrow("""SELECT f.bytes,f.sha256,t.source_uri,m.source_sha256
      FROM orderbook_archive_files f JOIN trade_archive_backfill t ON t.symbol=f.symbol AND t.archive_date=f.day
      JOIN archive_compaction_manifests m ON m.symbol=f.symbol AND m.archive_date=f.day
      WHERE f.symbol=$1 AND f.day=$2 AND m.status IN ('VERIFIED','COMPACTED')""", symbol, day)
    if receipt is None:
        raise book.LocalArchiveMissing("verified tape manifest is missing")
    work = Path(tempfile.mkdtemp(prefix=book.WORK_PREFIX, dir=root))
    try:
        local_book, local_tape = work / "book.zip", work / "tape.gz"
        os.link(source_book, local_book)
        old = await asyncio.to_thread(store.inspect, local_book)
        if (old["bytes"], old["sha256"]) != (receipt["bytes"], receipt["sha256"]):
            raise RuntimeError("retained order book does not match the database receipt")
        tape = Path(root) / "trade-history" / symbol / f"{day.isoformat()}.gz"
        if tape.is_file():
            os.link(tape, local_tape)
            fetched = await asyncio.to_thread(store.inspect, local_tape)
        else:
            fetched = await asyncio.wait_for(
                fetch(receipt["source_uri"], work, expected_sha256=receipt["source_sha256"],
                      max_bytes=book.MAX_BOOK_BYTES), book.DOWNLOAD_SECONDS)
            os.replace(fetched["path"], local_tape)
        if fetched["sha256"] != receipt["source_sha256"]:
            raise RuntimeError("retained trade archive does not match the manifest")
        (work / "day.json").write_text(json.dumps({"schema":"math.journal.scalp-day.v1", "symbol":symbol,
                                                  "day_ms":day_ms}))
        async with pool.acquire() as con:
            await con.copy_from_query(LEVEL_SQL, symbol, start - timedelta(days=7), start, start + timedelta(days=1),
                                      output=str(work / "levels.csv"), format="csv")
        result = await math("journal-scalp-day", work)
        if (result["strategy_id"], result["strategy_version"], result["symbol"], result["day_ms"]) != (
                *SCALP, symbol, day_ms):
            raise RuntimeError("Math scalp replay returned another strategy or UTC day")
        async with book.published(pool, job, SCALP) as publish, pool.acquire() as con:
            async with con.transaction():
                done = await con.execute("""UPDATE orderbook_archive_days SET status='done',updated_at=now(),
                  last_error=NULL,retry_at=NULL,bytes=$6,sha256=$7,messages=$8,gaps=$9,densities=$10,reached=$11,
                  pulled=$12,trades=$13,first_ts=to_timestamp($14/1000.0),last_ts=to_timestamp($15/1000.0)"""
                  + book._OWNED, *SCALP, symbol, day, job["claim_generation"], fetched["bytes"], fetched["sha256"],
                  result["messages"],result["gaps"],result["densities"],result["reached"],result["pulled"],
                  result["trades"],float(result["first_ms"]),float(result["last_ms"]))
                if done != "UPDATE 1":
                    raise RuntimeError("scalp replay lost its day claim")
                await store_trades(con, SCALP, symbol, work / "trades.csv")
                await publish(local_tape, tape, fetched)
        return result
    finally:
        await asyncio.to_thread(shutil.rmtree, work, ignore_errors=True)


async def run(pool, root, stop, idle_seconds=300):
    while not stop.is_set():
        try:
            if settings.orderbook_scalp_enabled and await market_work_allowed(pool):
                await book.recover_stale(pool, SCALP)
                await seed(pool)
                await book.run_lane(pool, root, stop, process, strategy=SCALP,
                                    local=lambda: store.local_days(root))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("book and tape archive replay failed")
        await wait_or_stop(stop, idle_seconds)
