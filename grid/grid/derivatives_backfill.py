"""Bybit derivatives history: mark/index/premium price, open interest, funding, long/short ratio.

Ported from Strattester's market-data downloader so that Grid is the only
module that talks to Bybit. Rows land in ``derivatives_metrics`` keyed by
(symbol, ts): mark/index prices, open interest and funding in their own
columns, premium index and the account long/short ratio in ``extra``.
Progress per (symbol, dataset) is kept in ``market_backfill_state`` with the
dataset name in ``timeframe`` (the kline backfill only claims numeric
intervals). Each page walks back in time from ``next_end_ms`` until the
instrument's launch or an empty page.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone

import aiohttp

from .download_retry import retry_delay, wait_or_stop
from .market_backfill import BackfillClaimLost, checkpoint, fenced_execute
from .runtime_gate import market_work_allowed

log = logging.getLogger("derivatives_backfill")

# name: (path, params builder, page limit, row parser -> (ts_ms, {column or extra key: value}))
_KLINE = lambda column: (lambda r: (int(r[0]), {column: r[4]}))


def _kline_params(symbol, end_ms, limit):
    params = {"category": "linear", "symbol": symbol, "interval": "1", "limit": limit}
    if end_ms is not None:
        params["end"] = int(end_ms)
    return params


def _time_params(extra):
    def build(symbol, end_ms, limit):
        params = {"category": "linear", "symbol": symbol, "limit": limit, **extra}
        if end_ms is not None:
            params["endTime"] = int(end_ms)
        return params
    return build


DATASETS = {
    "mark_price": ("/v5/market/mark-price-kline", _kline_params, 1000, _KLINE("mark_price")),
    "index_price": ("/v5/market/index-price-kline", _kline_params, 1000, _KLINE("index_price")),
    "premium_index": ("/v5/market/premium-index-price-kline", _kline_params, 1000, _KLINE("premium_index")),
    "open_interest": ("/v5/market/open-interest", _time_params({"intervalTime": "5min"}), 200,
                      lambda r: (int(r["timestamp"]), {"open_interest": r["openInterest"]})),
    "funding": ("/v5/market/funding/history", _time_params({}), 200,
                lambda r: (int(r["fundingRateTimestamp"]), {"funding_rate": r["fundingRate"]})),
    "long_short_ratio": ("/v5/market/account-ratio", _time_params({"period": "5min"}), 500,
                         lambda r: (int(r["timestamp"]), {"long_short_buy_ratio": r["buyRatio"],
                                                          "long_short_sell_ratio": r["sellRatio"]})),
}
COLUMNS = {"mark_price", "index_price", "open_interest", "funding_rate"}


async def fetch_page(base_url, dataset, symbol, end_ms=None):
    path, params, limit, _ = DATASETS[dataset]
    async with aiohttp.ClientSession() as session:
        async with session.get(base_url.rstrip("/") + path, params=params(symbol, end_ms, limit),
                               timeout=aiohttp.ClientTimeout(total=30)) as response:
            response.raise_for_status()
            body = await response.json()
    if body.get("retCode") != 0:
        raise RuntimeError(f"Bybit {dataset}: {body.get('retMsg')}")
    return body.get("result", {}).get("list", [])


def parse_rows(dataset, rows):
    """Bybit rows -> [(ts_ms, {column: Decimal-string})], invalid rows skipped."""
    parser = DATASETS[dataset][3]
    out = []
    for row in rows:
        try:
            ts, values = parser(row)
            values = {k: str(v) for k, v in values.items() if v not in (None, "")}
            float(next(iter(values.values())))
        except (KeyError, IndexError, TypeError, ValueError, StopIteration):
            continue
        if ts >= 0:
            out.append((ts, values))
    return out


async def store_rows(pool, symbol, parsed):
    if not parsed:
        return
    statements = []
    for ts, values in parsed:
        when = datetime.fromtimestamp(ts / 1000, timezone.utc)
        columns = {k: v for k, v in values.items() if k in COLUMNS}
        extra = {k: v for k, v in values.items() if k not in COLUMNS}
        statements.append((symbol, when, columns.get("mark_price"), columns.get("index_price"),
                           columns.get("open_interest"), columns.get("funding_rate"), json.dumps(extra)))
    async with pool.acquire() as con:
        async with con.transaction():
            await con.executemany("""
              INSERT INTO derivatives_metrics(symbol,ts,mark_price,index_price,open_interest,funding_rate,extra)
              VALUES($1,$2,$3::numeric,$4::numeric,$5::numeric,$6::numeric,$7::jsonb)
              ON CONFLICT(symbol,ts) DO UPDATE SET
                mark_price=COALESCE(EXCLUDED.mark_price,derivatives_metrics.mark_price),
                index_price=COALESCE(EXCLUDED.index_price,derivatives_metrics.index_price),
                open_interest=COALESCE(EXCLUDED.open_interest,derivatives_metrics.open_interest),
                funding_rate=COALESCE(EXCLUDED.funding_rate,derivatives_metrics.funding_rate),
                extra=derivatives_metrics.extra||EXCLUDED.extra""", statements)


async def seed(pool, symbols, datasets=tuple(DATASETS)):
    async with pool.acquire() as con:
        async with con.transaction():
            for item in symbols:
                symbol = item["symbol"] if isinstance(item, dict) else str(item)
                for dataset in datasets:
                    await con.execute("""INSERT INTO market_backfill_state(symbol,timeframe,status)
                      VALUES($1,$2,'queued') ON CONFLICT(symbol,timeframe) DO NOTHING""", symbol, dataset)


async def claim(pool):
    async with pool.acquire() as con:
        async with con.transaction():
            row = await con.fetchrow("""SELECT b.*,
              COALESCE(NULLIF(i.metadata->>'launch_time','')::bigint,0) AS launch_time_ms
              FROM market_backfill_state b LEFT JOIN instruments i ON i.symbol=b.symbol
              WHERE b.status IN ('queued','retry') AND b.timeframe = ANY($1::text[])
                AND COALESCE(i.status,'Retired')='Trading'
              ORDER BY b.updated_at FOR UPDATE OF b SKIP LOCKED LIMIT 1""", list(DATASETS))
            if not row:
                return None
            claim = await con.fetchval("""UPDATE market_backfill_state SET status='running',attempts=attempts+1,
              updated_at=now(),last_error=NULL WHERE symbol=$1 AND timeframe=$2 RETURNING attempts""",
                                       row["symbol"], row["timeframe"])
            return dict(row, claim=claim)


async def backfill(pool, base_url, state, *, max_pages=50, pause=0.08, fetch=fetch_page):
    symbol, dataset = state["symbol"], state["timeframe"]
    limit = DATASETS[dataset][2]
    end_ms = state.get("next_end_ms")
    launch_ms = int(state.get("launch_time_ms") or 0)
    complete, pages, oldest, newest = False, 0, None, None
    to_dt = lambda ms: None if ms is None else datetime.fromtimestamp(ms / 1000, timezone.utc)
    for _ in range(int(max_pages)):
        rows = await fetch(base_url, dataset, symbol, end_ms)
        pages += 1
        parsed = parse_rows(dataset, rows)
        if not parsed:
            complete = True
            break
        await store_rows(pool, symbol, parsed)
        lo = min(ts for ts, _ in parsed)
        hi = max(ts for ts, _ in parsed)
        oldest = lo if oldest is None else min(oldest, lo)
        newest = hi if newest is None else max(newest, hi)
        next_end = lo - 1
        if (launch_ms and lo <= launch_ms) or len(rows) < limit:
            complete, end_ms = True, next_end
            break
        if end_ms is not None and next_end >= int(end_ms):
            raise RuntimeError(f"{dataset} backfill stalled for {symbol}")
        end_ms = next_end
        await checkpoint(pool, symbol, dataset, to_dt(lo), to_dt(hi), end_ms, state)
        if not await market_work_allowed(pool):
            break
        await asyncio.sleep(pause)
    await fenced_execute(pool, state, """UPDATE market_backfill_state SET status=$3,
      oldest_loaded_ts=CASE WHEN $4::timestamptz IS NULL THEN oldest_loaded_ts
        ELSE LEAST(COALESCE(oldest_loaded_ts,$4),$4) END,
      newest_loaded_ts=CASE WHEN $5::timestamptz IS NULL THEN newest_loaded_ts
        ELSE GREATEST(COALESCE(newest_loaded_ts,$5),$5) END,
      next_end_ms=$6,updated_at=now(),last_error=NULL WHERE symbol=$1 AND timeframe=$2""",
                       symbol, dataset, "done" if complete else "queued", to_dt(oldest), to_dt(newest), end_ms)
    return {"symbol": symbol, "dataset": dataset, "complete": complete, "pages": pages}


async def extend_forward(pool, base_url, *, pause=0.08, fetch=fetch_page):
    """Load the rows after newest_loaded_ts; the backfill itself only walks back.

    Pages run from now back to the stored edge. The edge moves only once they
    meet it, so an interrupted run is repeated and never leaves a hidden gap.
    The edge row is written again: it may have been a still forming candle.
    """
    states = await pool.fetch("""SELECT b.symbol,b.timeframe,b.newest_loaded_ts
      FROM market_backfill_state b JOIN instruments i ON i.symbol=b.symbol
      WHERE b.newest_loaded_ts IS NOT NULL AND i.status='Trading'
        AND b.timeframe = ANY($1::text[]) ORDER BY b.newest_loaded_ts""", list(DATASETS))
    moved = 0
    for state in states:
        symbol, dataset = state["symbol"], state["timeframe"]
        edge = int(state["newest_loaded_ts"].timestamp() * 1000)
        end_ms = int(time.time() * 1000) // 60_000 * 60_000 - 1
        newest, reached = edge, False
        try:
            while not reached:
                if not await market_work_allowed(pool):
                    return moved
                rows = await fetch(base_url, dataset, symbol, end_ms)
                parsed = parse_rows(dataset, rows)
                if not parsed:
                    break
                lo = min(ts for ts, _ in parsed)
                fresh = [row for row in parsed if row[0] >= edge]
                if any(ts > edge for ts, _ in fresh):
                    await store_rows(pool, symbol, fresh)
                    newest = max(newest, max(ts for ts, _ in fresh))
                reached = lo <= edge
                if not reached and lo - 1 >= end_ms:
                    raise RuntimeError(f"{dataset} extension stalled for {symbol}")
                end_ms = lo - 1
                await asyncio.sleep(pause)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("derivatives extension failed", extra={
                "event": "derivatives_extension_failed", "component": f"{symbol}:{dataset}"})
            continue
        if reached and newest > edge:
            await pool.execute("""UPDATE market_backfill_state SET
              newest_loaded_ts=GREATEST(newest_loaded_ts,$3) WHERE symbol=$1 AND timeframe=$2""",
                               symbol, dataset, datetime.fromtimestamp(newest / 1000, timezone.utc))
            moved += 1
    return moved


async def run_worker(pool, base_url, stop_event=None, max_pages=50):
    stop_event = stop_event or asyncio.Event()
    done = failed = streak = 0
    while not stop_event.is_set() and await market_work_allowed(pool):
        state = await claim(pool)
        if not state:
            break
        try:
            done += (await backfill(pool, base_url, state, max_pages=max_pages))["complete"]
            streak = 0
        except asyncio.CancelledError:
            raise
        except BackfillClaimLost:
            log.warning("derivatives backfill claim lost", extra={
                "event": "derivatives_backfill_claim_lost", "component": f"{state['symbol']}:{state['timeframe']}"})
        except Exception as exc:
            failed += 1
            streak += 1
            try:
                await fenced_execute(pool, state, """UPDATE market_backfill_state SET status='retry',last_error=$3,
                  updated_at=now() WHERE symbol=$1 AND timeframe=$2""",
                                     state["symbol"], state["timeframe"], str(exc)[:4000])
            except BackfillClaimLost:
                pass
            await wait_or_stop(stop_event, retry_delay(streak))
    return {"completed": done, "failed": failed}
