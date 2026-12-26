"""Read-only chart layers for Terminan's «Стратегии на графике» window.

One bounded time window of what Grid already stored next to the candles:

* ``levels``: historical levels (``historical_levels``) alive in the window,
  with timeframe, kind and the number of tests (strength);
* ``reactions``: level events (``level_events``: REJECTION, FALSE_BREAK,
  ACCEPTED_BREAK, RETEST_HOLD, ...);
* ``signals``: micro-agent signals (``micro_agent_signals``) except WARMUP;
* ``walls``: liquidity walls of the recorded book (``market_events``
  ``liquidity_wall``/``liquidity_wall_removed``), one row per side and price;
* ``patterns``: micro pattern candidates (``micro_pattern_candidates``).

Every layer is read in its own read-only transaction with a statement
timeout, so a slow layer answers ``{"error": "TIMEOUT"}`` and does not take
the others or the database down. Windows and row counts are bounded. Nothing
here is a signal to trade: ``trading_authorized`` is always false.
"""
from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timezone

from fastapi import APIRouter, Header, HTTPException

from .market_api import validate_symbol

SCHEMA = "grid.chart-layers.v1"
LAYERS = ("levels", "reactions", "signals", "walls", "patterns")
DAY_MS = 86_400_000
MAX_WINDOW_MS = 92 * DAY_MS          # levels, reactions, signals, patterns
MAX_WALL_WINDOW_MS = 2 * DAY_MS      # walls are stored once per book snapshot
MAX_ROWS = 2000
DEFAULT_ROWS = 500
STATEMENT_TIMEOUT_MS = 4000
MAX_TIMESTAMP_MS = 253_402_300_799_999
# micro_agent_signals is indexed by (symbol, agent, event_ts): naming the agents
# keeps the read on the index (grid.micro_agents).
AGENTS = ("oi", "delta", "book_velocity", "large_order", "volume")
OUTCOME_KEYS = 8

LEVELS_SQL = """SELECT timeframe,level_kind,price::float8 AS price,source_ts,available_ts,first_cross_ts,
  test_count,active FROM historical_levels WHERE symbol=$1 AND coalesce(available_ts,source_ts)<$3
  AND (first_cross_ts IS NULL OR first_cross_ts>=$2)
  ORDER BY CASE timeframe WHEN '1D' THEN 0 WHEN '1d' THEN 0 WHEN '4H' THEN 1 WHEN '4h' THEN 1 ELSE 2 END,
  test_count DESC,source_ts DESC LIMIT $4"""
REACTIONS_SQL = """SELECT timeframe,level_kind,level_price::float8 AS level_price,event_ts,event_type,direction,outcome
  FROM level_events WHERE symbol=$1 AND event_ts>=$2 AND event_ts<$3 ORDER BY event_ts DESC LIMIT $4"""
SIGNALS_SQL = """SELECT event_ts,agent,state,score,direction FROM micro_agent_signals
  WHERE symbol=$1 AND agent=ANY($5::text[]) AND event_ts>=$2 AND event_ts<$3 AND state<>'WARMUP'
  ORDER BY event_ts DESC LIMIT $4"""
WALLS_SQL = """SELECT payload->>'side' AS side,(payload->>'price')::float8 AS price,
  min(event_ts) FILTER (WHERE event_type='liquidity_wall') AS first_ts,
  max(event_ts) FILTER (WHERE event_type='liquidity_wall') AS last_ts,
  max(event_ts) FILTER (WHERE event_type='liquidity_wall_removed') AS removed_ts,
  max((payload->>'qty')::float8) AS max_qty,max((payload->>'ratio')::float8) AS max_ratio,
  max((payload->>'lifetime_ms')::float8) AS lifetime_ms
  FROM market_events WHERE symbol=$1 AND event_ts>=$2 AND event_ts<$3
  AND event_type IN ('liquidity_wall','liquidity_wall_removed')
  AND payload->>'side' IS NOT NULL AND payload->>'price' ~ '^[0-9]+(\\.[0-9]+)?([eE][-+]?[0-9]+)?$'
  GROUP BY 1,2 ORDER BY max((payload->>'ratio')::float8) DESC NULLS LAST LIMIT $4"""
PATTERNS_SQL = """SELECT event_ts,pattern_key,direction,strength,outcome_ready,outcome FROM micro_pattern_candidates
  WHERE symbol=$1 AND event_ts>=$2 AND event_ts<$3 ORDER BY event_ts DESC LIMIT $4"""
TABLES = {"levels": "historical_levels", "reactions": "level_events", "signals": "micro_agent_signals",
          "walls": "market_events", "patterns": "micro_pattern_candidates"}


def _ms(value):
    return None if value is None else int(value.timestamp() * 1000)


def _dt(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _finite(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _outcome(raw):
    """At most a few finite numeric outcome fields; text and nesting are dropped."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key in sorted(raw):
        value = _finite(raw[key])
        if value is not None and isinstance(key, str) and len(key) <= 40:
            out[key] = value
            if len(out) == OUTCOME_KEYS:
                break
    return out


def _direction(value):
    if isinstance(value, str):
        return value.upper()[:8] or None
    number = _finite(value)
    return None if number is None else ("UP" if number > 0 else "DOWN" if number < 0 else "FLAT")


def shape(layer, rows):
    """Rows of one layer as JSON-ready dicts (pure; tested without a database)."""
    if layer == "levels":
        return [{"timeframe": r["timeframe"], "kind": r["level_kind"], "price": _finite(r["price"]),
                 "source_ms": _ms(r["source_ts"]), "available_ms": _ms(r["available_ts"] or r["source_ts"]),
                 "first_cross_ms": _ms(r["first_cross_ts"]), "tests": int(r["test_count"] or 0),
                 "active": bool(r["active"])} for r in rows if _finite(r["price"]) is not None]
    if layer == "reactions":
        return [{"t": _ms(r["event_ts"]), "event_type": r["event_type"], "timeframe": r["timeframe"],
                 "kind": r["level_kind"], "level_price": _finite(r["level_price"]),
                 "direction": _direction(r["direction"]), "outcome": _outcome(r["outcome"])} for r in rows]
    if layer == "signals":
        return [{"t": _ms(r["event_ts"]), "agent": r["agent"], "state": r["state"], "score": _finite(r["score"]),
                 "direction": _direction(r["direction"])} for r in rows]
    if layer == "walls":
        return [{"side": str(r["side"])[:8], "price": _finite(r["price"]), "first_ms": _ms(r["first_ts"]),
                 "last_ms": _ms(r["last_ts"]), "removed_ms": _ms(r["removed_ts"]), "max_qty": _finite(r["max_qty"]),
                 "max_ratio": _finite(r["max_ratio"]), "lifetime_ms": _finite(r["lifetime_ms"])}
                for r in rows if _finite(r["price"]) is not None]
    if layer == "patterns":
        return [{"t": _ms(r["event_ts"]), "pattern": r["pattern_key"], "direction": _direction(r["direction"]),
                 "strength": _finite(r["strength"]), "outcome_ready": bool(r["outcome_ready"]),
                 "outcome": _outcome(r["outcome"])} for r in rows]
    raise ValueError(layer)


def parse_layers(text):
    names = [x for x in (text or "").split(",") if x]
    if not names:
        return list(LAYERS)
    if len(names) > len(LAYERS) or any(x not in LAYERS for x in names):
        raise HTTPException(400, "unknown layer")
    return list(dict.fromkeys(names))


def window(start_ms, end_ms):
    if (type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms < end_ms <= MAX_TIMESTAMP_MS):
        raise HTTPException(400, "0 <= start_ms < end_ms required")
    if end_ms - start_ms > MAX_WINDOW_MS:
        raise HTTPException(400, f"window longer than {MAX_WINDOW_MS // DAY_MS} days")
    return start_ms, end_ms


async def read_layer(pool, layer, symbol, start_ms, end_ms, limit):
    """One layer in its own read-only transaction with a statement timeout."""
    if layer == "walls" and end_ms - start_ms > MAX_WALL_WINDOW_MS:
        return {"rows": [], "error": "WINDOW_TOO_LONG", "max_window_ms": MAX_WALL_WINDOW_MS}
    sql = {"levels": LEVELS_SQL, "reactions": REACTIONS_SQL, "signals": SIGNALS_SQL, "walls": WALLS_SQL,
           "patterns": PATTERNS_SQL}[layer]
    args = [symbol, _dt(start_ms), _dt(end_ms), limit + 1] + ([list(AGENTS)] if layer == "signals" else [])
    try:
        async with pool.acquire() as con:
            async with con.transaction(readonly=True):
                await con.execute(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
                if await con.fetchval("SELECT to_regclass($1)", TABLES[layer]) is None:
                    return {"rows": [], "missing": True}
                rows = await con.fetch(sql, *args)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # asyncpg QueryCanceledError and friends: no details to the caller
        timeout = type(exc).__name__ == "QueryCanceledError"
        return {"rows": [], "error": "TIMEOUT" if timeout else "UNAVAILABLE"}
    return {"rows": shape(layer, rows[:limit]), "truncated": len(rows) > limit}


def build_router(get_pool, read_auth):
    router = APIRouter()

    @router.get("/market/v1/chart-layers")
    async def chart_layers(symbol: str, start_ms: int, end_ms: int, layers: str = "", limit: int = DEFAULT_ROWS,
                           x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        validate_symbol(symbol)
        start_ms, end_ms = window(start_ms, end_ms)
        names = parse_layers(layers)
        limit = max(1, min(int(limit), MAX_ROWS))
        pool = get_pool()
        out = {}
        for name in names:
            out[name] = await read_layer(pool, name, symbol, start_ms, end_ms, limit)
        return {"schema": SCHEMA, "symbol": symbol, "start_ms": start_ms, "end_ms": end_ms, "layers": out,
                "research_only": True, "trading_authorized": False, "execution_authority": False}

    return router
