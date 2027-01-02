"""Read-only market data API: the only way other modules read Grid's data.

Terminan consumes these endpoints instead of opening Grid's PostgreSQL or a
result store directly. Besides market data the router serves fleet nodes, an
explicitly configured read-only research result store
(``GRID_RESEARCH_RESULTS_DB``), derivatives metrics, a market overview and,
when a live hub is supplied, the live trade/order-book WebSocket. Higher timeframes are rolled up from the stored
1m candles; the POC of a rolled-up candle comes from the summed footprint
through Math's ``volume_profile_poc`` (footprint tie policy: lowest price).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Header, HTTPException, WebSocket, WebSocketDisconnect

from . import minute_source

API_VERSION = "grid.market.v1"
SYMBOL = re.compile(r"^[A-Z0-9]{2,30}$")
TIMEFRAMES = {
    "1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30,
    "1h": 60, "2h": 120, "4h": 240, "6h": 360, "12h": 720, "1d": 1440,
}
MAX_CANDLES = 1000
MAX_FOOTPRINT_MINUTES = 240
# Footprint rows are summed per (bucket, price) to find rolled-up POCs. Cap the
# span so one request cannot scan months of footprint data.
MAX_POC_MINUTES = 7 * 1440

# Minutes come from grid.minute_source (one precedence for every reader: GOOD or
# verified-archive trade candle, else exchange kline, else other trade candle;
# confirmed quiet minutes as flat candles). The newest minute is read first and
# passed to CANDLES_SQL as $4. Joining a ``latest`` CTE instead turns the time
# bound into a join filter, so PostgreSQL scans every minute of the symbol; as a
# parameter it is an index range scan.
LATEST_CANDLE_SQL = minute_source.LATEST_SQL  # $2: upper bound (inclusive)
_FAR_FUTURE = datetime(9999, 12, 31, tzinfo=timezone.utc)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# The step counts as seconds: a "1 day" follows the clock changes of the session's
# time zone, and the oldest candle would gain or lose an hour.
_STEP = "make_interval(secs => extract(epoch FROM $2::interval)::float8)"
_LO = ("date_bin($2::interval, $4::timestamptz, TIMESTAMPTZ '1970-01-01 00:00:00+00')"
       f" - {_STEP} * ($3::int - 1)")
_HI = f"date_bin($2::interval, $4::timestamptz, TIMESTAMPTZ '1970-01-01 00:00:00+00') + {_STEP}"

CANDLES_SQL = f"""
WITH rows AS (
  SELECT date_bin($2::interval, m.ts, TIMESTAMPTZ '1970-01-01 00:00:00+00') AS bucket, m.*
  FROM {minute_source.minutes_sql('$1', _LO, _HI)} m
)
SELECT bucket,
       (array_agg(open ORDER BY ts))[1] AS open,
       max(high) AS high, min(low) AS low,
       (array_agg(close ORDER BY ts DESC))[1] AS close,
       sum(volume) AS volume,
       sum(buy_volume) AS buy_volume, sum(sell_volume) AS sell_volume,
       sum(delta) AS delta, sum(trade_count) AS trade_count,
       count(*) AS minutes, max(ts) AS last_ts, min(ts) AS first_ts,
       (array_agg(poc_price ORDER BY ts))[1] AS first_poc,
       max(quality_rank) AS quality_rank
FROM rows GROUP BY bucket ORDER BY bucket
"""


def _bucket_start(ts, step):
    return _EPOCH + ((ts - _EPOCH) // step) * step


async def fetch_candle_rows(con, symbol, step, count, end=None, latest=None):
    """Aggregated buckets ending at the symbol's newest minute, or at the
    newest minute at or before ``end`` ([] if none), with confirmed quiet
    minutes folded in (grid.minute_source.apply_quiet_to_buckets).
    ``latest`` names the last minute itself, for a part of a longer history."""
    if latest is None:
        latest = await con.fetchval(LATEST_CANDLE_SQL, symbol, _FAR_FUTURE if end is None else end)
    if latest is None:
        return []
    rows = [dict(r) for r in await con.fetch(CANDLES_SQL, symbol, step, count, latest)]
    lo = _bucket_start(latest, step) - step * (count - 1)
    n = int(step / minute_source.MINUTE)
    by_bucket = {r["bucket"]: r for r in rows}
    candidates, b = set(), lo
    while b <= latest:
        r = by_bucket.get(b)
        if r is None or int(r["minutes"]) < minute_source.bucket_minutes(b, n, latest):
            candidates.add(minute_source.day_of(b))
        b += step
    if not candidates:
        return rows
    quiet = await minute_source.quiet_days(con, symbol, min(candidates), max(candidates), only=candidates)
    if not quiet:
        return rows
    last = await minute_source.prev_close(con, symbol, lo)
    return minute_source.apply_quiet_to_buckets(rows, step, lo, latest, quiet, last)


CLOSED_BUCKETS_TTL = 600.0
CLOSED_BUCKETS_OLD_TTL = 6 * 3600.0
CLOSED_BUCKETS_STEP = timedelta(hours=4)
CLOSED_BUCKETS_PART = timedelta(days=60)


async def fetch_candle_rows_cached(con, symbol, step, count, cache):
    """``fetch_candle_rows`` up to the newest minute, with the closed buckets of
    long timeframes kept in parts of ``CLOSED_BUCKETS_PART``: 1000 days are 1.4M
    minutes, and rolled up in one statement they outlast a busy disk's reader,
    who then starts from nothing. The newest two buckets are always read, the
    part before them every ``CLOSED_BUCKETS_TTL`` seconds and older ones, which
    only a late correction changes, after some hours, not all at once. Requests
    for the same part wait for one reading of it."""
    if step < CLOSED_BUCKETS_STEP or count <= 2:
        return await fetch_candle_rows(con, symbol, step, count)
    latest = await con.fetchval(LATEST_CANDLE_SQL, symbol, _FAR_FUTURE)
    if latest is None:
        return []
    cut = _bucket_start(latest, step) - step
    first = cut - step * (count - 2)
    if len(cache) >= 512:
        cache.clear()
    parts, top = [], cut
    while top > first:
        start = _bucket_start(top - step, CLOSED_BUCKETS_PART)
        key = (symbol, step, start)
        async with cache.setdefault(("lock", *key), asyncio.Lock()):
            hit = cache.get(key)
            if hit is None or hit[0] != top or hit[1] < time.monotonic():
                number = (start - _EPOCH) // CLOSED_BUCKETS_PART
                ttl = CLOSED_BUCKETS_TTL if top == cut else CLOSED_BUCKETS_OLD_TTL * (1 + number % 16 / 16)
                hit = top, time.monotonic() + ttl, await fetch_candle_rows(
                    con, symbol, step, (top - start) // step, latest=top - minute_source.MINUTE)
                cache[key] = hit
        parts.append(hit[2])
        top = start
    rows = [r for part in reversed(parts) for r in part if r["bucket"] >= first]
    return rows + await fetch_candle_rows(con, symbol, step, 2)


# Both queries return one row per bucket: its price of the largest volume, the
# lowest one of equals. That is the row Math's volume_profile_poc picks from the
# whole profile; millions of rows need not leave the database for it.
FOOTPRINT_PROFILE_SQL = """
SELECT DISTINCT ON (bucket) bucket, price, volume FROM (
  SELECT date_bin($2::interval, ts, TIMESTAMPTZ '1970-01-01 00:00:00+00') AS bucket,
         price, sum(volume) AS volume
  FROM footprint_1m
  WHERE symbol=$1 AND ts >= $3 AND ts < $4 AND price > 0 AND volume >= 0
  GROUP BY 1, 2) p
ORDER BY bucket, volume DESC, price
"""

# Hourly profiles (grid.footprint_compaction) keep rolled-up POCs for buckets of
# one hour or longer once the minute footprint is past retention.
HOURLY_PROFILE_SQL = """
SELECT DISTINCT ON (bucket) bucket, price, volume FROM (
  SELECT date_bin($2::interval, h.ts, TIMESTAMPTZ '1970-01-01 00:00:00+00') AS bucket,
         h.price, sum(h.volume) AS volume
  FROM footprint_profile_1h h
  JOIN volume_profile_1d d ON d.symbol=h.symbol AND d.day=(h.ts AT TIME ZONE 'UTC')::date AND NOT d.stale
  WHERE h.symbol=$1 AND h.ts >= $3 AND h.ts < $4 AND h.price > 0 AND h.volume >= 0
  GROUP BY 1, 2) p
ORDER BY bucket, volume DESC, price
"""
POC_TTL = 3600.0          # a closed bucket is read again after an hour (late minutes from the archive)
POC_BUDGET = 1.5          # seconds of reading per request and source; older buckets follow with the next request
POC_ALL = 2.5             # seconds after which a request reads no more profiles, the candles themselves included
POC_CHUNK = timedelta(hours=6)


async def fetch_pocs(con, sql, symbol, step, start, end, cache, budget=POC_BUDGET):
    """``{bucket: {price: volume}}`` of ``sql`` for the buckets from ``start`` to ``end``, the newest first.

    ``cache`` keeps closed buckets (empty ones too). A week of footprint takes longer to read than a
    client waits: a request reads for about ``budget`` seconds, at least one chunk (none when nothing is left of the
    budget), and leaves what is older for the next one; until then those candles have no POC or their last known one."""
    known = cache.setdefault((sql, symbol, step), {})
    began, settled = time.monotonic(), datetime.now(timezone.utc) - step - timedelta(minutes=2)
    chunk = max(1, POC_CHUNK // step)
    buckets = [start + step * i for i in range((end - start) // step)]
    found = {}
    for i in range(len(buckets), 0, -chunk):
        part = buckets[max(0, i - chunk):i]
        now = time.monotonic()
        need = [b for b in part if b not in known or known[b][0] < now]
        if need and budget > 0 and (not found or now - began < budget):
            fresh = group_profiles(await con.fetch(sql, symbol, step, need[0], need[-1] + step))
            for b in part:
                if need[0] <= b <= need[-1]:
                    found[b] = fresh.get(b, {})
                    if b <= settled:
                        known[b] = now + POC_TTL, found[b]
        for b in part:
            if b not in found:
                found[b] = known[b][1] if b in known else {}
    if len(known) > 20_000:
        cache.clear()
    return {b: p for b, p in found.items() if p}

MAX_DAILY_LEVELS = 1000

FOOTPRINT_SQL = """
SELECT ts, price, buy_volume, sell_volume, delta, volume, buy_count, sell_count
FROM footprint_1m
WHERE symbol=$1 AND ts > $2 AND ts <= $3
ORDER BY ts, price
"""
FOOTPRINT_BY_PRICE_SQL = """
SELECT max(ts) AS ts, price, sum(buy_volume) AS buy_volume, sum(sell_volume) AS sell_volume,
       sum(delta) AS delta, sum(volume) AS volume, sum(buy_count) AS buy_count, sum(sell_count) AS sell_count
FROM footprint_1m
WHERE symbol=$1 AND ts > $2 AND ts <= $3
GROUP BY price ORDER BY price DESC
"""

NODES_SQL = """
SELECT node_id, hostname, last_seen, cpu_pct, ram_pct, disk_free, assigned_symbols
FROM nodes ORDER BY node_id LIMIT 200
"""

RESULTS_SQL = """
SELECT run_id, symbol, strategy_id, strategy_version, created_at, metrics
FROM research_results WHERE symbol=? ORDER BY created_at DESC LIMIT ?
"""
MAX_RESULTS = 200
RESULTS_PATH_ENV = "GRID_RESEARCH_RESULTS_DB"

FOOTPRINT_WINDOW_SQL = """
SELECT ts, price, buy_volume, sell_volume, delta, volume, buy_count, sell_count
FROM footprint_1m
WHERE symbol=$1 AND ts >= $2 AND ts < $3
ORDER BY ts, price
"""

DERIVATIVES_SQL = """
SELECT ts, mark_price, index_price, open_interest, funding_rate, extra FROM (
  SELECT * FROM derivatives_metrics WHERE symbol=$1 ORDER BY ts DESC LIMIT $2) d
ORDER BY ts
"""

# Last price and the price 24h earlier come from the shared minute source (M-1):
# the newest minute of either table, trade candle or kline, by its precedence.
# Turnover exists only in exchange klines: ``turnover_24h`` sums the klines of
# the last 24h (null when none were stored).
OVERVIEW_SQL = f"""
SELECT s.symbol, last.ts, last.close, prev.close AS close_24h, vol.turnover, oi.open_interest
FROM unnest($1::text[]) AS s(symbol)
LEFT JOIN LATERAL {minute_source.last_minute_sql('s.symbol', "'infinity'::timestamptz", '<=')} last ON true
LEFT JOIN LATERAL {minute_source.last_minute_sql('s.symbol', "last.ts - interval '24 hours'", '<=')} prev ON true
LEFT JOIN LATERAL (SELECT sum(turnover) AS turnover FROM ohlcv_1m o
                   WHERE o.symbol=s.symbol AND o.ts > last.ts - interval '24 hours') vol ON true
LEFT JOIN LATERAL (SELECT open_interest FROM derivatives_metrics d WHERE d.symbol=s.symbol
                   AND d.open_interest IS NOT NULL ORDER BY ts DESC LIMIT 1) oi ON true
"""
MAX_OVERVIEW_SYMBOLS = 500
MAX_LIVE_SYMBOLS = 20

INSTRUMENTS_SQL = """
SELECT symbol, status, tick_size FROM instruments ORDER BY symbol LIMIT 5000
"""


def validate_symbol(symbol):
    if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol):
        raise HTTPException(400, "invalid symbol")
    return symbol


def validate_timeframe(timeframe):
    if timeframe not in TIMEFRAMES:
        raise HTTPException(400, "unsupported timeframe")
    return TIMEFRAMES[timeframe]


def bounded(value, upper):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise HTTPException(400, "invalid limit") from None
    if not 1 <= number <= upper:
        raise HTTPException(400, f"limit must be 1..{upper}")
    return number


def _ts(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _num(value):
    return None if value is None else str(value)


def _field(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def shape_candles(rows, minutes, profiles=None):
    """Turn aggregated rows into API candles.

    ``closed`` means the bucket is closed in the stored data: a later bucket
    exists, or the bucket's last minute is stored. ``full`` means every minute
    of the bucket is present (stored or confirmed quiet): this is what Math's
    ``Candle.complete`` means (audit S-3). ``complete`` is kept as a deprecated
    alias of ``closed`` for existing clients. ``minutes`` counts stored plus
    quiet minutes; ``quiet_minutes`` the confirmed quiet ones (a 1m candle that
    is quiet also has ``quiet: true``). ``quality`` is the worst minute quality
    of the bucket (grid.minute_source).
    For 1m the stored POC is used; for rolled-up buckets the POC comes from
    ``profiles`` ({bucket: {price: volume}}) via Math, or is null when the
    footprint is missing.
    """
    from market_profile_math import volume_profile_poc

    out = []
    last_minute = timedelta(minutes=minutes - 1)
    for index, row in enumerate(rows):
        if index < len(rows) - 1:
            closed = True
        else:
            last_ts = row["last_ts"]
            closed = last_ts is not None and last_ts >= row["bucket"] + last_minute
        buy = row["buy_volume"]
        sell = row["sell_volume"]
        volume = _field(row, "volume")
        if volume is None:
            volume = None if buy is None and sell is None else (buy or Decimal(0)) + (sell or Decimal(0))
        if minutes == 1:
            poc = row["first_poc"]
        else:
            profile = (profiles or {}).get(row["bucket"])
            poc = volume_profile_poc(profile) if profile else None
        quiet_minutes = int(_field(row, "quiet_minutes", 0) or 0)
        rank = _field(row, "quality_rank")
        candle = {
            "t": int(row["bucket"].timestamp() * 1000),
            "o": _num(row["open"]), "h": _num(row["high"]),
            "l": _num(row["low"]), "c": _num(row["close"]),
            "v": _num(volume), "buy_v": _num(buy), "sell_v": _num(sell),
            "delta": _num(row["delta"]), "trades": row["trade_count"],
            "poc": _num(poc),
            "minutes": int(row["minutes"]),
            "quiet_minutes": quiet_minutes,
            "quality": None if rank is None else minute_source.QUALITIES[int(rank)],
            "closed": closed,
            "full": int(row["minutes"]) == minutes,
            "complete": closed,
        }
        if minutes == 1 and quiet_minutes:
            candle["quiet"] = True
        out.append(candle)
    return out


def group_profiles(rows):
    profiles = {}
    for row in rows:
        volume = row["volume"]
        if volume is None or volume < 0 or row["price"] is None or row["price"] <= 0:
            continue
        profile = profiles.setdefault(row["bucket"], {})
        profile[row["price"]] = profile.get(row["price"], Decimal(0)) + volume
    return profiles


def read_results(path, symbol, limit):
    """Read a research result store read-only. Missing store -> []."""
    if not path or not os.path.isfile(path):
        return []
    con = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True, timeout=5)
    try:
        rows = con.execute(RESULTS_SQL, (symbol, limit)).fetchall()
    finally:
        con.close()
    out = []
    for run_id, sym, strategy_id, version, created_at, metrics in rows:
        try:
            metrics = json.loads(metrics)
        except (TypeError, ValueError):
            metrics = None
        out.append({"run_id": run_id, "symbol": sym, "strategy_id": strategy_id,
                    "strategy_version": version, "created_at": created_at, "metrics": metrics})
    return out


def _footprint_rows(rows):
    return [{"t": int(r["ts"].timestamp() * 1000), "price": _num(r["price"]),
             "buy_v": _num(r["buy_volume"]), "sell_v": _num(r["sell_volume"]),
             "delta": _num(r["delta"]), "v": _num(r["volume"]),
             "buy_n": r["buy_count"], "sell_n": r["sell_count"]} for r in rows]


def _symbols(text, upper):
    symbols = [validate_symbol(s) for s in (text or "").split(",") if s]
    if not 1 <= len(symbols) <= upper:
        raise HTTPException(400, f"1..{upper} symbols required")
    return list(dict.fromkeys(symbols))


HISTORY_ANALYSIS_SQL = """
SELECT symbol, analyzed_through, minutes, frontier, frontier_reason, updated_at
FROM history_analysis_state WHERE $1::text IS NULL OR symbol=$1 ORDER BY symbol
"""


def _ms(value):
    return None if value is None else int(value.timestamp() * 1000)


def history_analysis_row(row):
    return {"symbol": row["symbol"], "analyzed_through": _ms(row["analyzed_through"]),
            "minutes": int(row["minutes"]), "frontier": _ms(row["frontier"]),
            "frontier_reason": row["frontier_reason"], "updated_at": _ms(row["updated_at"])}


def history_end(end_ms, now):
    """Last minute of a history window: ``end_ms`` or the last closed minute.

    ``end_ms`` must be a minute-aligned UTC millisecond stamp no later than the
    last closed minute: an open or future minute would be served as complete.
    """
    latest = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
    if end_ms is None:
        return latest
    if end_ms < 0 or end_ms % 60_000:
        raise HTTPException(400, "end_ms must be a minute-aligned UTC millisecond timestamp")
    if end_ms > _ms(latest):
        raise HTTPException(400, "end_ms must not be after the last closed minute")
    return _ts(end_ms)


def build_router(get_pool, authenticate, results_path=None, live_hub=None):
    """Routes under /market/v1. ``authenticate(token)`` raises on failure."""
    router = APIRouter(prefix="/market/v1")

    @router.get('/series-research')
    async def series_research(symbol:str,x_grid_token:str=Header(default='')):
        authenticate(x_grid_token);validate_symbol(symbol)
        from .series_research import latest
        result=await latest(get_pool(),symbol)
        return {'schema':'grid.series.research.v1','symbol':symbol,'state':'READY' if result else 'WAITING',
                'result':result,'execution_authority':False}

    @router.get('/history')
    async def history(symbol:str,minutes:int=60,end_ms:int|None=None,schema:str|None=None,
                      x_grid_token:str=Header(default='')):
        """The ``minutes`` closed minutes ending at ``end_ms`` (inclusive, default now-1min).

        ``schema`` = ``v1`` or ``v2`` picks the document version (default:
        ``GRID_MARKET_HISTORY_SCHEMA``, else v2; v1 is for Math older than v2)."""
        authenticate(x_grid_token)
        validate_symbol(symbol)
        from .compute_history import HistoryError, history_schema
        try:version=history_schema(schema)
        except HistoryError:raise HTTPException(400,"schema must be v1 or v2") from None
        span=bounded(minutes,240)
        from .compute_history import build_market_history
        end=history_end(end_ms,datetime.now(timezone.utc))
        start=end-timedelta(minutes=span-1)
        if start<_ts(0):raise HTTPException(400,"history window starts before the epoch")
        return await build_market_history(get_pool(),symbol,int(start.timestamp()*1000),int(end.timestamp()*1000),version)

    @router.get("/history-analysis")
    async def history_analysis(symbol: str | None = None, x_grid_token: str = Header(default="")):
        """Progress of the history-analysis job per symbol; [] before its table exists."""
        authenticate(x_grid_token)
        if symbol is not None:
            validate_symbol(symbol)
        async with get_pool().acquire() as con:
            async with con.transaction(isolation="repeatable_read", readonly=True):
                if await con.fetchval("SELECT to_regclass('history_analysis_state')") is None:
                    rows = []
                else:
                    rows = await con.fetch(HISTORY_ANALYSIS_SQL, symbol)
        return {"api": API_VERSION, "rows": [history_analysis_row(r) for r in rows]}

    @router.get('/paper-input')
    async def paper_input(symbol:str,x_grid_token:str=Header(default='')):
        authenticate(x_grid_token)
        validate_symbol(symbol)
        from .observations import read_paper_input
        async with get_pool().acquire() as con:
            async with con.transaction(isolation='repeatable_read',readonly=True):
                try:return await read_paper_input(con,symbol,datetime.now(timezone.utc))
                except ValueError as exc:raise HTTPException(409,str(exc)) from None

    @router.get('/observations')
    async def observations(symbol:str,seconds:int=60,x_grid_token:str=Header(default='')):
        authenticate(x_grid_token);validate_symbol(symbol);span=bounded(seconds,3600)
        from .observations import read_observations_with_coverage
        end=datetime.now(timezone.utc)
        async with get_pool().acquire() as con:
            async with con.transaction(isolation='repeatable_read',readonly=True):
                return await read_observations_with_coverage(con,symbol,end-timedelta(seconds=span),end)

    @router.get("/instruments")
    async def instruments(x_grid_token: str = Header(default="")):
        authenticate(x_grid_token)
        async with get_pool().acquire() as con:
            rows = await con.fetch(INSTRUMENTS_SQL)
        return {"api": API_VERSION, "instruments": [
            {"symbol": r["symbol"], "status": r["status"], "tick_size": _num(r["tick_size"])}
            for r in rows]}

    closed_buckets, closed_pocs = {}, {}

    @router.get("/candles")
    async def candles(symbol: str, timeframe: str = "1m", limit: int = 300, poc: str = "1",
                      end_ms: int | None = None, x_grid_token: str = Header(default="")):
        """``poc=0`` skips the footprint profile queries: rolled-up candles then
        carry ``poc: null`` (1m candles keep their stored POC). Default ``1``.
        ``end_ms`` (UTC ms) pages back through history: the ``limit`` buckets
        ending with the bucket of the newest stored minute at or before it."""
        authenticate(x_grid_token)
        validate_symbol(symbol)
        minutes = validate_timeframe(timeframe)
        if poc not in ("0", "1"):
            raise HTTPException(400, "poc must be 0 or 1")
        with_poc = poc == "1"
        count = bounded(limit, MAX_CANDLES)
        if end_ms is not None and not 0 <= end_ms <= 253402300799999:
            raise HTTPException(400, "invalid end_ms")
        end = None if end_ms is None else _ts(end_ms)
        step, began = timedelta(minutes=minutes), time.monotonic()
        async with get_pool().acquire() as con:
            async with con.transaction(isolation="repeatable_read", readonly=True):
                rows = (await fetch_candle_rows_cached(con, symbol, step, count, closed_buckets) if end is None
                        else await fetch_candle_rows(con, symbol, step, count, end))
                profiles = None
                if with_poc and minutes > 1 and rows:
                    end = rows[-1]["bucket"] + step
                    # Trim by whole buckets, including gaps between stored candles.
                    start = max(rows[0]["bucket"], end - step * (MAX_POC_MINUTES // minutes))
                    profiles = await fetch_pocs(con, FOOTPRINT_PROFILE_SQL, symbol, step, start, end, closed_pocs,
                                                 min(POC_BUDGET, POC_ALL - (time.monotonic() - began)))
                    if minutes >= 60 and minutes % 60 == 0:
                        # Whole-hour profiles cover the same buckets exactly. They fill
                        # older buckets and days whose minutes retention has deleted
                        # (always whole days, so stored minutes are never partial).
                        hourly = await fetch_pocs(con, HOURLY_PROFILE_SQL, symbol, step, rows[0]["bucket"], end, closed_pocs,
                                                   min(1.0, POC_ALL - (time.monotonic() - began)))
                        profiles = {**hourly, **profiles}
        return {"api": API_VERSION, "symbol": symbol, "timeframe": timeframe,
                "candles": shape_candles(rows[-count:], minutes, profiles)}

    @router.get("/volume-profile")
    async def volume_profile(symbol: str, days: int = 30, x_grid_token: str = Header(default="")):
        """Daily POC and 70 % value area of compacted days, newest first."""
        authenticate(x_grid_token)
        validate_symbol(symbol)
        from .footprint_compaction import daily_levels
        async with get_pool().acquire() as con:
            rows = await daily_levels(con, symbol, bounded(days, MAX_DAILY_LEVELS))
        return {"api": API_VERSION, "symbol": symbol, "days": [
            {"day": r["day"].isoformat(), "poc": _num(r["poc"]), "vah": _num(r["vah"]),
             "val": _num(r["val"]), "v": _num(r["volume"]), "buy_v": _num(r["buy_volume"]),
             "sell_v": _num(r["sell_volume"]), "value_area_v": _num(r["value_area_volume"]),
             "levels": r["price_levels"], "stale": r["stale"]} for r in rows]}

    @router.get("/footprint")
    async def footprint(symbol: str, minutes: int = 60, start_ms: int | None = None,
                        end_ms: int | None = None, x_grid_token: str = Header(default=""),
                        group_by_price: bool = False):
        """Latest ``minutes``, or the window [start_ms, end_ms) of at most 24h."""
        authenticate(x_grid_token)
        validate_symbol(symbol)
        async with get_pool().acquire() as con:
            if start_ms is None and end_ms is None:
                span = bounded(minutes, MAX_FOOTPRINT_MINUTES)
                sql = FOOTPRINT_BY_PRICE_SQL if group_by_price else FOOTPRINT_SQL
                newest = await con.fetchval("SELECT max(ts) FROM footprint_1m WHERE symbol=$1", symbol)
                rows = [] if newest is None else await con.fetch(sql, symbol, newest - timedelta(minutes=span), newest)
            else:
                if group_by_price:
                    raise HTTPException(400, "group_by_price requires the latest-minutes window")
                if start_ms is None or end_ms is None or not 0 <= start_ms < end_ms <= start_ms + 86_400_000:
                    raise HTTPException(400, "start_ms < end_ms within 24h required")
                rows = await con.fetch(FOOTPRINT_WINDOW_SQL, symbol, _ts(start_ms), _ts(end_ms))
        return {"api": API_VERSION, "symbol": symbol, "rows": _footprint_rows(rows)}

    @router.get("/derivatives")
    async def derivatives(symbol: str, limit: int = 300, x_grid_token: str = Header(default="")):
        authenticate(x_grid_token)
        validate_symbol(symbol)
        count = bounded(limit, MAX_CANDLES)
        async with get_pool().acquire() as con:
            rows = await con.fetch(DERIVATIVES_SQL, symbol, count)
        out = []
        for r in rows:
            extra = r["extra"] if isinstance(r["extra"], dict) else json.loads(r["extra"] or "{}")
            out.append({"t": int(r["ts"].timestamp() * 1000), "mark": _num(r["mark_price"]),
                        "index": _num(r["index_price"]), "oi": _num(r["open_interest"]),
                        "funding": _num(r["funding_rate"]), "premium": extra.get("premium_index"),
                        "ls_buy": extra.get("long_short_buy_ratio"),
                        "ls_sell": extra.get("long_short_sell_ratio")})
        return {"api": API_VERSION, "symbol": symbol, "rows": out}

    @router.get("/overview")
    async def overview(symbols: str = "", x_grid_token: str = Header(default="")):
        """Last price, 24h change and turnover, open interest per symbol.

        Without ``symbols``: every instrument with status Trading.
        """
        authenticate(x_grid_token)
        async with get_pool().acquire() as con:
            if symbols:
                names = _symbols(symbols, MAX_OVERVIEW_SYMBOLS)
            else:
                names = [r["symbol"] for r in await con.fetch(
                    "SELECT symbol FROM instruments WHERE status='Trading' ORDER BY symbol LIMIT $1",
                    MAX_OVERVIEW_SYMBOLS)]
            rows = await con.fetch(OVERVIEW_SQL, names) if names else []
        out = []
        for r in rows:
            close, prev = r["close"], r["close_24h"]
            change = (close - prev) / prev if close is not None and prev else None
            out.append({"symbol": r["symbol"], "t": int(r["ts"].timestamp() * 1000) if r["ts"] else None,
                        "last": _num(close), "change_24h": _num(change), "turnover_24h": _num(r["turnover"]),
                        "oi": _num(r["open_interest"])})
        return {"api": API_VERSION, "symbols": out}

    @router.websocket("/live")
    async def live(websocket: WebSocket, symbols: str = ""):
        """Live trades and order book; see grid.live_feed for the event format."""
        try:
            authenticate(websocket.headers.get("x-grid-token", ""))
            names = _symbols(symbols, MAX_LIVE_SYMBOLS)
        except HTTPException as exc:
            await websocket.close(code=4401 if exc.status_code == 401 else 4400)
            return
        if live_hub is None:
            await websocket.close(code=4503)
            return
        try:
            sub = live_hub.subscribe(names)
        except OverflowError:
            await websocket.close(code=4429)
            return
        await websocket.accept()
        try:
            while True:
                await websocket.send_json(await sub.queue.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            await live_hub.unsubscribe(sub)

    @router.get("/nodes")
    async def nodes(x_grid_token: str = Header(default="")):
        authenticate(x_grid_token)
        async with get_pool().acquire() as con:
            rows = await con.fetch(NODES_SQL)
        return {"api": API_VERSION, "nodes": [
            {"node_id": r["node_id"], "hostname": r["hostname"],
             "last_seen": r["last_seen"].isoformat() if r["last_seen"] else None,
             "cpu_pct": r["cpu_pct"], "ram_pct": r["ram_pct"],
             "disk_free_bytes": r["disk_free"], "assigned_symbols": r["assigned_symbols"] or 0}
            for r in rows]}

    @router.get("/research")
    async def research(symbol: str, limit: int = 50, x_grid_token: str = Header(default="")):
        authenticate(x_grid_token)
        validate_symbol(symbol)
        count = bounded(limit, MAX_RESULTS)
        # Backtests are computed by Math (scheduled through grid.compute_jobs);
        # Grid only serves an explicitly configured read-only result store.
        path = results_path if results_path is not None else os.environ.get(RESULTS_PATH_ENV, "")
        try:
            rows = await asyncio.to_thread(read_results, path, symbol, count)
        except sqlite3.Error:
            raise HTTPException(503, "research result store unavailable") from None
        return {"api": API_VERSION, "symbol": symbol, "results": rows}

    return router
