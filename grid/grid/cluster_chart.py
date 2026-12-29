"""Read-only cluster patterns of a chart window, for Terminan's cluster curtain.

``GET /market/v1/cluster-patterns``: the stored patterns (``cluster_events``) of
the chart's own timeframe inside the window and those of the next two longer
timeframes, which the chart shows as price zones. ``known_ms`` is the close of
the pattern's bar: nothing is shown, or usable, before it. ``stats`` say what
followed the same pattern in the past; they are measurements, not a promise.
Nothing here is a signal to trade: ``trading_authorized`` is false.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Header

from .cluster_bars import TIMEFRAMES as STORED
from .footprint_candles import MAX_TIMESTAMP_MS, TIMEFRAMES, _ms, refuse
from .market_api import validate_symbol

SCHEMA = "grid.cluster-patterns.v1"
MAX_EVENTS = 3000
MAX_CANDLES = 1000
HIGHER = 2                  # longer timeframes shown as zones
HIGHER_BARS = 12            # a zone stays relevant for this many of its own bars
UTC = timezone.utc

OWN_SQL = """SELECT tf,ts,known_at,pattern,direction,price,strength,features FROM cluster_events
WHERE symbol=$1 AND tf=$2 AND ts>=$3 AND ts<$4 ORDER BY ts DESC LIMIT $5"""
STATS_SQL = """SELECT tf,pattern,direction,horizon_minutes,events,mean_bps,ci_low_bps,ci_high_bps,usual_bps,hit_rate
FROM cluster_pattern_stats WHERE symbol=$1 AND tf=ANY($2::text[]) ORDER BY 1,2,3,4"""


def timeframes(chart_tf):
    """(own stored timeframe or None, the longer ones shown as zones)."""
    longer = [tf for tf, m in STORED.items() if m > TIMEFRAMES[chart_tf]]
    return (chart_tf if chart_tf in STORED else None), longer[:HIGHER]


def event(r):
    f = r["features"]
    return {"tf": r["tf"], "t": _ms(r["ts"]), "known_ms": _ms(r["known_at"]), "pattern": r["pattern"], "direction": r["direction"],
            "price": r["price"], "strength": round(r["strength"], 3), "features": json.loads(f) if isinstance(f, str) else f}


async def read(pool, symbol, chart_tf, start_ms, end_ms):
    if chart_tf not in TIMEFRAMES:
        refuse(400, "INVALID_TIMEFRAME", allowed=list(TIMEFRAMES))
    if type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms < end_ms <= MAX_TIMESTAMP_MS:
        refuse(400, "INVALID_WINDOW")
    if end_ms - start_ms > MAX_CANDLES * TIMEFRAMES[chart_tf] * 60_000:
        refuse(422, "WINDOW_TOO_LONG", max_candles=MAX_CANDLES)
    start, end = (datetime.fromtimestamp(x / 1000, UTC) for x in (start_ms, end_ms))
    own, longer = timeframes(chart_tf)
    events, truncated = [], False
    async with pool.acquire() as con, con.transaction(readonly=True):
        await con.execute("SET LOCAL statement_timeout = 4000")
        for tf in ([own] if own else []) + longer:
            since = start if tf == own else start - timedelta(minutes=STORED[tf] * HIGHER_BARS)
            rows = await con.fetch(OWN_SQL, symbol, tf, since, end, MAX_EVENTS + 1)
            truncated |= len(rows) > MAX_EVENTS
            events += [event(r) for r in reversed(rows[:MAX_EVENTS]) if _ms(r["known_at"]) <= end_ms or tf == own]
        stats = [dict(r) for r in await con.fetch(STATS_SQL, symbol, ([own] if own else []) + longer)]
    return {"own": own, "longer": longer, "zone_bars": HIGHER_BARS, "events": events, "stats": stats, "truncated": truncated}


def build_router(get_pool, read_auth):
    router = APIRouter()

    @router.get("/market/v1/cluster-patterns")
    async def cluster_patterns(symbol: str, timeframe: str, start_ms: int, end_ms: int, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        validate_symbol(symbol)
        body = await read(get_pool(), symbol, timeframe, start_ms, end_ms)
        return {"schema": SCHEMA, "symbol": symbol, "timeframe": timeframe, **body,
                "research_only": True, "trading_authorized": False, "execution_authority": False}

    return router
