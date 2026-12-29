"""Read-only candle patterns of a chart window, for Terminan's charts.

``GET /market/v1/candle-patterns``: ``pattern_library.candle_patterns`` of the
chart's own closed candles inside the window and of the next two longer
timeframes, computed from the same candles ``/market/v1/candles`` serves.
``known_ms`` is the close of the pattern's candle: nothing is shown before it.
A pattern needs its candles in a row; a gap yields none. Nothing here is a
signal to trade: ``trading_authorized`` is false.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Header, HTTPException

from .market_api import MAX_CANDLES, TIMEFRAMES, fetch_candle_rows, shape_candles, validate_symbol
from .pattern_library import candle_patterns

SCHEMA = "grid.candle-patterns.v1"
LONGER = ("15m", "1h", "4h", "1d")
WARMUP = 15                 # candles before a candle that its ATR reads
CACHE_SECONDS = 600
MAX_MS = 253_402_300_799_999
UTC = timezone.utc


def longer(timeframe):
    return [tf for tf in LONGER if TIMEFRAMES[tf] > TIMEFRAMES[timeframe]][:2]


def find(candles, tf, start_ms):
    """Patterns of the closed ``candles`` (API shape, ascending) that open at or after ``start_ms``."""
    width = TIMEFRAMES[tf] * 60_000
    rows = [{"t": c["t"], "open": float(c["o"]), "high": float(c["h"]), "low": float(c["l"]), "close": float(c["c"])}
            for c in candles if c["closed"]]
    out = []
    for i in range(WARMUP, len(rows)):
        bar = rows[i]
        if bar["t"] < start_ms or bar["t"] - rows[i - 2]["t"] != 2 * width:
            continue
        for p in candle_patterns(rows[i - WARMUP:i + 1]):
            first = i - (2 if p.pattern == "three_bar_reversal" else 0 if p.pattern in ("pin_bar", "range_expansion") else 1)
            span = rows[first:i + 1]
            out.append({"tf": tf, "t": bar["t"], "from_ms": rows[first]["t"], "known_ms": bar["t"] + width, "pattern": p.pattern,
                        "direction": p.direction, "price": p.price, "strength": round(p.strength, 3),
                        "high": max(b["high"] for b in span), "low": min(b["low"] for b in span)})
    return out


async def read(pool, symbol, timeframe, start_ms, end_ms, cache=None):
    if timeframe not in TIMEFRAMES:
        raise HTTPException(400, {"error": "INVALID_TIMEFRAME", "allowed": list(TIMEFRAMES)})
    if type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms < end_ms <= MAX_MS:
        raise HTTPException(400, {"error": "INVALID_WINDOW"})
    if end_ms - start_ms > (MAX_CANDLES - WARMUP - 1) * TIMEFRAMES[timeframe] * 60_000:
        raise HTTPException(422, {"error": "WINDOW_TOO_LONG", "max_candles": MAX_CANDLES - WARMUP - 1})
    cache = {} if cache is None else cache
    events = []
    for tf in [timeframe, *longer(timeframe)]:
        width = TIMEFRAMES[tf] * 60_000
        first, last = start_ms // width * width, (end_ms - 1) // width * width
        key, now = (symbol, tf, first, last), time.monotonic()
        hit = cache.get(key)
        if hit is None or hit[0] < now:
            count = (last - first) // width + 1 + WARMUP
            async with pool.acquire() as con, con.transaction(isolation="repeatable_read", readonly=True):
                await con.execute("SET LOCAL statement_timeout = 8000")
                rows = await fetch_candle_rows(con, symbol, timedelta(milliseconds=width), count,
                                               datetime.fromtimestamp((last + width) / 1000 - 60, UTC))
            candles = shape_candles(rows, TIMEFRAMES[tf])
            found = find(candles, tf, first)
            # The newest candle of the window may still be open: ask again soon.
            settled = bool(candles) and candles[-1]["t"] == last and candles[-1]["closed"]
            if len(cache) >= 256:
                cache.clear()
            hit = cache[key] = now + (CACHE_SECONDS if settled else 5), found
        events += hit[1]
    return {"own": timeframe, "longer": longer(timeframe), "events": events}


def build_router(get_pool, read_auth):
    router, cache = APIRouter(), {}

    @router.get("/market/v1/candle-patterns")
    async def patterns(symbol: str, timeframe: str, start_ms: int, end_ms: int, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        validate_symbol(symbol)
        body = await read(get_pool(), symbol, timeframe, start_ms, end_ms, cache)
        return {"schema": SCHEMA, "symbol": symbol, "timeframe": timeframe, **body,
                "research_only": True, "trading_authorized": False, "execution_authority": False}

    return router
