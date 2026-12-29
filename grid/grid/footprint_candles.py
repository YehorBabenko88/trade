"""Read-only footprint of a window of candles, for Terminan's cluster curtain.

``GET /market/v1/footprint-candles`` rolls the stored minute footprint
(``footprint_1m``) up to candles of one timeframe and to price levels of one
step: every cell is ``(candle, floor(price / step) * step)`` with the buy and
sell volume traded there. The answer is bounded on both axes:

* at most ``MAX_CANDLES`` candles and ``MAX_SPAN_MINUTES`` minutes;
* at most ``MAX_LEVELS`` price levels in one candle and ``MAX_CELLS`` cells in
  all. A coarser ``step`` fits more; the refusal says which step would.

Bad parameters and windows that do not fit are refused with a typed error
(``{"detail": {"error": CODE, ...}}``, HTTP 400 or 422); a slow read answers
503 ``TIMEOUT``. Only the read token is needed. ``covered_through_ms`` is the
end of the newest stored minute in the window: trades after it are not in the
footprint yet, so a live view adds them from the tape without counting a trade
twice.

Minutes are kept for a month. Older candles of 5m and longer come from
``cluster_bars`` (``grid.cluster_history``), whose levels are about one basis
point of the price and wider on longer candles. ``cell_step`` is the step the
cells of the whole answer have: the asked one, or the coarser one those levels
need. Nothing here is a signal to trade: ``trading_authorized`` is false.
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Header, HTTPException

from .market_api import validate_symbol

SCHEMA = "grid.footprint-candles.v1"
TIMEFRAMES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240}
MAX_CANDLES = 200
MAX_LEVELS = 400
MAX_CELLS = 40_000
MAX_SPAN_MINUTES = 7 * 1440
MAX_STEP_DECIMALS = 12
MAX_STEP = Decimal("1e9")
MAX_TIMESTAMP_MS = 253_402_300_799_999
STATEMENT_TIMEOUT_MS = 4000
# Stored cluster timeframe a candle is made of.
CLUSTER_TF = {"5m": "5m", "15m": "15m", "30m": "15m", "1h": "1h", "2h": "1h", "4h": "4h"}
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

NEWEST_SQL = "SELECT max(ts) FROM footprint_1m WHERE symbol=$1 AND ts < $2"
CELLS_SQL = """
SELECT date_bin($2::interval, ts, TIMESTAMPTZ '1970-01-01 00:00:00+00') AS bucket,
       floor(price / $5::numeric) * $5::numeric AS level,
       sum(coalesce(buy_volume, 0)) AS buy, sum(coalesce(sell_volume, 0)) AS sell,
       sum(coalesce(buy_count, 0)) AS buy_n, sum(coalesce(sell_count, 0)) AS sell_n
FROM footprint_1m
WHERE symbol=$1 AND ts >= $3 AND ts < $4 AND price > 0
GROUP BY 1, 2 ORDER BY 1, 2 LIMIT $6
"""

CLUSTER_NEWEST_SQL = "SELECT max(ts) FROM cluster_bars WHERE symbol=$1 AND tf=$2 AND ts <= $3"
CLUSTER_SQL = """SELECT ts, step, first_level, buys, sells FROM cluster_bars
WHERE symbol=$1 AND tf=$2 AND ts >= $3 AND ts < $4 ORDER BY ts"""


def refuse(status, code, **extra):
    raise HTTPException(status, {"error": code, **extra})


def parse_step(text):
    """The price step as a Decimal: finite, positive, at most 12 decimals."""
    if not isinstance(text, str) or not 1 <= len(text) <= 32:
        refuse(400, "INVALID_STEP")
    try:
        step = Decimal(text)
    except InvalidOperation:
        refuse(400, "INVALID_STEP")
    if not step.is_finite() or step <= 0 or step > MAX_STEP or -step.as_tuple().exponent > MAX_STEP_DECIMALS:
        refuse(400, "INVALID_STEP")
    return step.normalize()


def parse_window(timeframe, limit, end_ms):
    if timeframe not in TIMEFRAMES:
        refuse(400, "INVALID_TIMEFRAME", allowed=list(TIMEFRAMES))
    if type(limit) is not int or not 1 <= limit <= MAX_CANDLES:
        refuse(400, "INVALID_LIMIT", max_candles=MAX_CANDLES)
    minutes = TIMEFRAMES[timeframe]
    if limit * minutes > MAX_SPAN_MINUTES:
        refuse(422, "WINDOW_TOO_LONG", max_minutes=MAX_SPAN_MINUTES)
    if end_ms is not None and (type(end_ms) is not int or not 0 < end_ms <= MAX_TIMESTAMP_MS):
        refuse(400, "INVALID_END")
    return timedelta(minutes=minutes)


def _bucket(ts, step):
    return _EPOCH + ((ts - _EPOCH) // step) * step


def _ms(ts):
    return int(ts.timestamp() * 1000)


def _text(value):
    """A Decimal as plain text without exponent or trailing zeros."""
    value = Decimal(value)
    if value == value.to_integral_value():
        return str(value.quantize(Decimal(1)))
    return format(value.normalize(), "f")


def common_step(step, others):
    """The least step that is a multiple of ``step`` and of every stored one."""
    for other in {Decimal(repr(float(x))).normalize() for x in others}:
        unit = Decimal(1).scaleb(min(step.as_tuple().exponent, other.as_tuple().exponent, 0))
        step = (Decimal(math.lcm(int(step / unit), int(other / unit))) * unit).normalize()
    return step


def rebin(rows, stored, step_tf, step):
    """Cells of both sources on one grid of candles and price levels of ``step``."""
    cells = {}

    def add(bucket, price, buy, sell, buy_n=0, sell_n=0):
        c = cells.setdefault((bucket, price // step * step), [Decimal(0), Decimal(0), 0, 0])
        for i, x in enumerate((buy, sell, buy_n, sell_n)):
            c[i] += x

    for r in rows:
        add(r["bucket"], Decimal(r["level"]), Decimal(r["buy"]), Decimal(r["sell"]), int(r["buy_n"]), int(r["sell_n"]))
    for r in stored:
        bucket, own = _bucket(r["ts"], step_tf), Decimal(repr(r["step"]))
        for i, (buy, sell) in enumerate(zip(r["buys"], r["sells"])):
            if buy or sell:
                add(bucket, (r["first_level"] + i) * own, Decimal(f"{buy:.4f}"), Decimal(f"{sell:.4f}"))
    return [{"bucket": b, "level": p, "buy": c[0], "sell": c[1], "buy_n": c[2], "sell_n": c[3]}
            for (b, p), c in sorted(cells.items())]


def shape(rows, step, limit_levels=MAX_LEVELS):
    """Cells grouped per candle, levels by price ascending; refuses a candle
    with more than ``limit_levels`` levels (pure; tested without a database)."""
    candles, order = {}, []
    for r in rows:
        t = _ms(r["bucket"])
        c = candles.get(t)
        if c is None:
            c = candles[t] = {"t": t, "levels": [], "buy_n": 0, "sell_n": 0}
            order.append(t)
        buy, sell = Decimal(r["buy"] or 0), Decimal(r["sell"] or 0)
        if buy < 0 or sell < 0 or buy + sell <= 0:
            continue
        c["levels"].append([_text(r["level"]), _text(buy), _text(sell)])
        c["buy_n"] += int(r["buy_n"] or 0)
        c["sell_n"] += int(r["sell_n"] or 0)
    out = []
    for t in sorted(order):
        c = candles[t]
        if len(c["levels"]) > limit_levels:
            factor = -(-len(c["levels"]) // limit_levels)
            refuse(422, "TOO_MANY_LEVELS", candle_t=t, levels=len(c["levels"]), max_levels=limit_levels,
                   suggested_step=_text(step * factor))
        c["levels"].sort(key=lambda x: Decimal(x[0]))
        out.append(c)
    return out


async def read(pool, symbol, timeframe, limit, step_text, end_ms=None):
    step_tf = parse_window(timeframe, limit, end_ms)
    step = parse_step(step_text)
    upper = datetime.max.replace(tzinfo=timezone.utc) if end_ms is None else _EPOCH + timedelta(milliseconds=end_ms)
    try:
        async with pool.acquire() as con:
            async with con.transaction(isolation="repeatable_read", readonly=True):
                await con.execute(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
                newest = await con.fetchval(NEWEST_SQL, symbol, upper)
                tf = CLUSTER_TF.get(timeframe)
                if newest is None and tf:
                    minutes = timedelta(minutes=TIMEFRAMES[tf])
                    newest = await con.fetchval(CLUSTER_NEWEST_SQL, symbol, tf, upper - minutes)
                    if newest is not None:      # the last minute of that stored bar
                        newest += minutes - timedelta(minutes=1)
                if newest is None:
                    return {"candles": [], "start_ms": None, "end_ms": None, "covered_through_ms": None}, step
                # The window ends with the bucket of the newest stored minute
                # (before end_ms), which is also how far the footprint reaches.
                end = _bucket(newest, step_tf) + step_tf
                start = end - step_tf * limit
                rows = await con.fetch(CELLS_SQL, symbol, step_tf, start, newest + timedelta(minutes=1), step,
                                       MAX_CELLS + 1)
                stored = []
                # Candles before the first kept minute. The first one may have lost
                # minutes to retention: the stored bar replaces it as a whole.
                first = rows[0]["bucket"] if rows else end
                if tf and first >= start and (not rows or first > start):
                    stored = await con.fetch(CLUSTER_SQL, symbol, tf, start, first + step_tf if rows else end)
                    whole = {_bucket(r["ts"], step_tf) for r in stored}
                    if first in whole and first != _bucket(newest, step_tf):
                        rows = [r for r in rows if r["bucket"] != first]
                    else:
                        stored = [r for r in stored if _bucket(r["ts"], step_tf) != first or not rows]
    except asyncio.CancelledError:
        raise
    except HTTPException:
        raise
    except Exception as exc:  # asyncpg QueryCanceledError and friends: no details to the caller
        if type(exc).__name__ == "QueryCanceledError":
            refuse(503, "TIMEOUT")
        raise
    if len(rows) > MAX_CELLS:
        refuse(422, "TOO_MANY_CELLS", max_cells=MAX_CELLS, suggested_step=_text(step * 4))
    if stored:
        step = common_step(step, [r["step"] for r in stored])
        rows = rebin(rows, stored, step_tf, step)
    return {"candles": shape(rows, step), "start_ms": _ms(start), "end_ms": _ms(end),
            "covered_through_ms": _ms(newest) + 60_000}, step


def build_router(get_pool, read_auth):
    router = APIRouter()

    @router.get("/market/v1/footprint-candles")
    async def footprint_candles(symbol: str, timeframe: str = "1m", limit: int = 60, step: str = "",
                                end_ms: int | None = None, x_grid_token: str = Header(default="")):
        """Footprint cells of ``limit`` candles ending with the bucket of the
        newest stored minute (before ``end_ms`` when given), at price ``step``."""
        read_auth(x_grid_token)
        validate_symbol(symbol)
        body, cell_step = await read(get_pool(), symbol, timeframe, limit, step, end_ms)
        return {"schema": SCHEMA, "symbol": symbol, "timeframe": timeframe, "step": _text(parse_step(step)),
                "cell_step": _text(cell_step),
                **body, "max_levels": MAX_LEVELS, "max_cells": MAX_CELLS,
                "research_only": True, "trading_authorized": False, "execution_authority": False}

    return router
