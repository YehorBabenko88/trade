"""How price moved after bounces and breaks of higher-timeframe levels.

Joins ``level_events`` with the exchange 1m closes: the return from the close
of the event minute (the first moment the event is known) to the close
``horizon`` minutes later, signed so that a positive value means the level did
what the event suggests: away from the level after a bounce or a false break,
in the direction of the break otherwise. Returns are before fees. Events of
one week are treated as one observation in ``t``. Research only.
"""
from __future__ import annotations

import math
import time

from fastapi import APIRouter, Header, HTTPException

from .market_api import validate_symbol

HORIZONS = (15, 60, 240)
CACHE_SECONDS = 600
ROUND_TRIP_FEE_BPS = 11.0       # taker 0.055 % on entry and exit

REACTIONS_SQL = """SELECT timeframe,event_type,week,count(*) AS n,sum(r) AS total,count(*) FILTER (WHERE r>0) AS wins FROM (
  SELECT e.timeframe,e.event_type,date_trunc('week',e.event_ts,'UTC') AS week,
    ((b.close/a.close-1)*10000 * CASE WHEN (e.direction='UP')=(e.event_type<>'FALSE_BREAK') THEN 1 ELSE -1 END)::float8 AS r
  FROM level_events e
  JOIN ohlcv_1m a ON a.symbol=e.symbol AND a.ts=e.event_ts
  JOIN ohlcv_1m b ON b.symbol=e.symbol AND b.ts=e.event_ts+$2::int*interval '1 minute'
  WHERE e.symbol=$1 AND e.direction IS NOT NULL AND a.close>0
    AND e.event_type IN ('REJECTION','FALSE_BREAK','ACCEPTED_BREAK','RETEST_HOLD')) x
  GROUP BY 1,2,3"""


def reactions(rows):
    groups = {}
    for r in rows:
        groups.setdefault((r["event_type"], r["timeframe"]), []).append((r["n"], r["total"], r["wins"]))
    out = []
    for (event, timeframe), weeks in sorted(groups.items()):
        n, total, g = sum(w[0] for w in weeks), sum(w[1] for w in weeks), len(weeks)
        mean = total / n
        spread = sum((w[1] - mean * w[0]) ** 2 for w in weeks)
        t = total / math.sqrt(spread * g / (g - 1)) if g > 1 and spread > 0 else None
        out.append({"event_type": event, "timeframe": timeframe, "events": n, "weeks": g, "mean_bps": mean,
                    "share_expected": sum(w[2] for w in weeks) / n, "t": t,
                    "covers_fees": mean > ROUND_TRIP_FEE_BPS})
    return out


def build_router(get_pool, read_auth):
    router = APIRouter()
    cache = {}

    @router.get("/market/v1/level-reactions")
    async def level_reactions(symbol: str, horizon: int = 60, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        validate_symbol(symbol)
        if horizon not in HORIZONS:
            raise HTTPException(400, f"horizon must be one of {HORIZONS}")
        made, rows = cache.get((symbol, horizon), (None, None))
        if made is None or time.monotonic() - made > CACHE_SECONDS:
            rows = reactions(await get_pool().fetch(REACTIONS_SQL, symbol, horizon))
            cache[symbol, horizon] = time.monotonic(), rows
        return {"schema": "grid.level-reactions.v1", "symbol": symbol, "horizon_minutes": horizon,
                "round_trip_fee_bps": ROUND_TRIP_FEE_BPS, "rows": rows, "trading_authorized": False}

    return router
