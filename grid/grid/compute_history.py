"""Grid -> Math market history documents (``math.backtest.market-history.v2``, v1 on request).

Grid owns market data; Math owns the computation. For a ``math.backtest.v1``
compute job Grid hands Math one history document per symbol, built here from
Grid's own PostgreSQL tables. The mapping is the one the former in-Grid reader
``grid/backtest/market_store.py:load_from_grid`` applied, and the document
shape is the one Math's ``python/math_backtest/market_store.py:
load_market_history`` accepts (closed key sets, inclusive window, 1m sections
on the minute grid, no duplicates, finite numbers, at most ``MAX_ROWS`` rows
per section):

- ``candles_1m``          <- one merged minute per row by the shared source
  precedence of ``grid.minute_source`` (GOOD or verified-archive trade candle,
  else exchange kline, else other trade candle), with v2 ``quality``; confirmed
  quiet minutes are flat candles ``quiet: true`` (quality QUIET)
- ``trade_aggregates_1m`` <- ``candles_1m`` (buy_volume, sell_volume, trade_count)
- ``derivatives``         <- ``derivatives_metrics`` (open_interest, funding_rate,
  mark_price, index_price, and ``extra`` premium_index / long_short_buy_ratio /
  long_short_sell_ratio)

``NUMERIC`` values are emitted as decimal strings (Math parses them); values
from ``extra`` JSON keep their JSON number type. NULL columns are omitted. The
output is canonical JSON bytes (sorted keys, compact, ASCII, no NaN), so the
same stored data always yields the same bytes and the same SHA-256 on every
node. Nothing here imports Math code.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from . import minute_source

MARKET_HISTORY_SCHEMA_V1 = "math.backtest.market-history.v1"
# v2 adds a per-candle ``quality`` (GOOD / ARCHIVE_VERIFIED / QUIET / KLINE /
# DEGRADED, see grid.minute_source). Math accepts both. Grid sends v2; a fleet
# whose Math nodes are older than v2 sets GRID_MARKET_HISTORY_SCHEMA=v1, and a
# reader can ask ``/market/v1/history?schema=v1``. v1 is the same rows without
# ``quality``.
MARKET_HISTORY_SCHEMA_V2 = "math.backtest.market-history.v2"
MARKET_HISTORY_SCHEMAS = (MARKET_HISTORY_SCHEMA_V1, MARKET_HISTORY_SCHEMA_V2)
MARKET_HISTORY_SCHEMA = MARKET_HISTORY_SCHEMA_V2
SCHEMA_ENV = "GRID_MARKET_HISTORY_SCHEMA"
MINUTE_MS = 60_000
MAX_ROWS = 2_000_000
MAX_SAFE_INT = 2 ** 53 - 1
SYMBOL_RE = re.compile(r"[A-Za-z0-9]{1,64}")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def history_schema(requested=None):
    """The document schema to emit: ``requested`` ('v1'/'v2' or a full name),
    else ``GRID_MARKET_HISTORY_SCHEMA``, else v2."""
    import os
    value = requested if requested is not None else os.environ.get(SCHEMA_ENV, "").strip() or "v2"
    names = {"v1": MARKET_HISTORY_SCHEMA_V1, "v2": MARKET_HISTORY_SCHEMA_V2,
             MARKET_HISTORY_SCHEMA_V1: MARKET_HISTORY_SCHEMA_V1, MARKET_HISTORY_SCHEMA_V2: MARKET_HISTORY_SCHEMA_V2}
    if value not in names:
        raise HistoryError("UNSUPPORTED_SCHEMA", repr(value))
    return names[value]
_MS = timedelta(milliseconds=1)

# One merged minute per row by the shared precedence (grid.minute_source): a
# GOOD or verified-archive trade candle, else the exchange kline, else any other
# trade candle (quality DEGRADED). LIMIT MAX_ROWS+1 so an over-limit window is
# refused instead of silently truncated.
OHLCV_SQL = f"""
SELECT ts, open, high, low, close, volume, turnover, quality FROM {minute_source.minutes_sql(inclusive=True)} x
ORDER BY ts LIMIT $4
"""
TRADE_AGG_SQL = """
SELECT ts, buy_volume, sell_volume, trade_count FROM candles_1m
WHERE symbol=$1 AND ts >= $2 AND ts <= $3 ORDER BY ts LIMIT $4
"""
DERIVATIVES_SQL = """
SELECT ts, open_interest, funding_rate, mark_price, index_price, extra FROM derivatives_metrics
WHERE symbol=$1 AND ts >= $2 AND ts <= $3 ORDER BY ts LIMIT $4
"""
_EXTRA_FIELDS = ("premium_index", "long_short_buy_ratio", "long_short_sell_ratio")
# Quiet minutes (no trades, known from a verified archive day whose trade
# candles are still stored) and the previous close: grid.minute_source.
QUIET_DAYS_SQL = minute_source.QUIET_DAYS_SQL
PREV_CLOSE_SQL = minute_source.PREV_CLOSE_SQL


class HistoryError(ValueError):
    """Grid refused to produce a history document; ``code`` names the reason."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def canonical_json(value) -> bytes:
    """Canonical JSON bytes: sorted keys, compact separators, ASCII, NaN refused."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ms_of(ts) -> int:
    if not isinstance(ts, datetime) or ts.tzinfo is None:
        raise HistoryError("INVALID_TIMESTAMP", repr(ts))
    delta = ts - _EPOCH
    if delta % _MS:
        raise HistoryError("SUBMILLISECOND_TIMESTAMP", ts.isoformat())
    return delta // _MS


def dt_of(ms: int) -> datetime:
    return _EPOCH + timedelta(milliseconds=int(ms))


def _number(value, field):
    """A stored value as a JSON-safe finite number (Decimal -> decimal string)."""
    if isinstance(value, bool):
        raise HistoryError("INVALID_NUMBER", field)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise HistoryError("NONFINITE_NUMBER", field)
        return str(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise HistoryError("NONFINITE_NUMBER", field)
        return value
    if isinstance(value, str):
        try:
            parsed = Decimal(value)
        except ArithmeticError as exc:
            raise HistoryError("INVALID_NUMBER", field) from exc
        if not parsed.is_finite():
            raise HistoryError("NONFINITE_NUMBER", field)
        return value
    raise HistoryError("INVALID_NUMBER", field)


def _check_window(symbol, start_ms, end_ms):
    if type(symbol) is not str or not SYMBOL_RE.fullmatch(symbol):
        raise HistoryError("INVALID_SYMBOL", repr(symbol))
    for v in (start_ms, end_ms):
        if type(v) is not int or not 0 <= v <= MAX_SAFE_INT:
            raise HistoryError("INVALID_WINDOW", repr(v))
    if end_ms < start_ms:
        raise HistoryError("INVALID_WINDOW", "end_ms precedes start_ms")


def _limited(rows, section):
    rows = list(rows)
    if len(rows) > MAX_ROWS:
        raise HistoryError("ROW_LIMIT", section)
    return rows


def history_from_rows(symbol, start_ms, end_ms, ohlcv_rows, trade_rows, derivative_rows,
                      quiet_days=(), prev_close=None, schema=None):
    """Build the history document from rows of the three Grid tables (pure)."""
    _check_window(symbol, start_ms, end_ms)
    schema = history_schema(schema)

    def keyed(rows, section, minute):
        out = {}
        for r in _limited(rows, section):
            t = ms_of(r["ts"])
            if not start_ms <= t <= end_ms:
                raise HistoryError("ROW_OUTSIDE_WINDOW", f"{section} {t}")
            if minute and t % MINUTE_MS:
                raise HistoryError("OFF_GRID_OPEN_TIME", f"{section} {t}")
            if t in out:
                raise HistoryError("DUPLICATE_OPEN_TIME", f"{section} {t}")
            out[t] = r
        return [(t, out[t]) for t in sorted(out)]

    candles = []
    for t, r in keyed(ohlcv_rows, "candles_1m", True):
        row = {"open_time": t}
        for f in ("open", "high", "low", "close", "volume"):
            if r[f] is None:
                raise HistoryError("MISSING_VALUE", f"candles_1m {f} {t}")
            row[f] = _number(r[f], f)
        if r["turnover"] is not None:
            row["turnover"] = _number(r["turnover"], "turnover")
        quality = _quality_of(r)
        if quality is not None:
            row["quality"] = quality
        candles.append(row)
    candles = _with_quiet_minutes(candles, start_ms, end_ms, set(quiet_days), prev_close)
    if schema == MARKET_HISTORY_SCHEMA_V1:
        candles = [{k: v for k, v in c.items() if k != "quality"} for c in candles]
    aggregates = []
    for t, r in keyed(trade_rows, "trade_aggregates_1m", True):
        count = r["trade_count"]
        if type(count) is not int or count < 0:
            raise HistoryError("INVALID_NUMBER", "trade_count")
        aggregates.append({"open_time": t, "buy_volume": _number(r["buy_volume"], "buy_volume"),
                           "sell_volume": _number(r["sell_volume"], "sell_volume"),
                           "trade_count": count})
    derivatives = []
    for t, r in keyed(derivative_rows, "derivatives", False):
        extra = r["extra"]
        if extra is None:
            extra = {}
        elif isinstance(extra, str):
            extra = json.loads(extra)
        if not isinstance(extra, dict):
            raise HistoryError("INVALID_EXTRA", f"derivatives {t}")
        row = {"open_time": t}
        for f in ("open_interest", "funding_rate", "mark_price", "index_price"):
            if r[f] is not None:
                row[f] = _number(r[f], f)
        for f in _EXTRA_FIELDS:
            if extra.get(f) is not None:
                row[f] = _number(extra[f], f)
        if len(row) > 1:
            derivatives.append(row)
    return {"schema": schema, "symbol": symbol, "start_ms": start_ms,
            "end_ms": end_ms, "candles_1m": candles, "trade_aggregates_1m": aggregates,
            "derivatives": derivatives}


def _quality_of(row):
    try:
        quality = row["quality"]
    except (KeyError, IndexError):
        return None
    if quality is not None and quality not in minute_source.QUALITIES:
        raise HistoryError("INVALID_QUALITY", repr(quality))
    return quality


def _with_quiet_minutes(candles, start_ms, end_ms, quiet_days, prev_close):
    last = None if prev_close is None else _number(prev_close, "close")
    return minute_source.fill_quiet_rows(candles, start_ms, end_ms, quiet_days, last)


async def _quiet_days(con, args):
    """Days of the window whose quiet minutes are known; none if that cannot be read."""
    return await minute_source.quiet_days(con, args[0], args[1], args[2])


async def build_market_history(con, symbol, start_ms, end_ms, schema=None):
    """Read one symbol's inclusive window from Grid's tables; return the document."""
    _check_window(symbol, start_ms, end_ms)
    schema = history_schema(schema)
    if hasattr(con, "acquire"):
        async with con.acquire() as c:
            return await build_market_history(c, symbol, start_ms, end_ms, schema)
    args = (symbol, dt_of(start_ms), dt_of(end_ms), MAX_ROWS + 1)

    async def read():
        quiet = await _quiet_days(con, args[:3])
        prev = await con.fetchval(PREV_CLOSE_SQL, symbol, args[1]) if quiet else None
        return (await con.fetch(OHLCV_SQL, *args), await con.fetch(TRADE_AGG_SQL, *args),
                await con.fetch(DERIVATIVES_SQL, *args), quiet, prev)
    in_tx = getattr(con, "is_in_transaction", None)
    if in_tx is not None and not in_tx():
        # One snapshot for all three tables: a concurrent writer cannot make the
        # document mix candles from one moment with derivatives from another.
        async with con.transaction(isolation="repeatable_read", readonly=True):
            ohlcv, trades, derivatives, quiet, prev = await read()
    else:
        ohlcv, trades, derivatives, quiet, prev = await read()
    return history_from_rows(symbol, start_ms, end_ms, ohlcv, trades, derivatives, quiet, prev, schema)


async def market_history_bytes(con, symbol, start_ms, end_ms, schema=None):
    """Canonical bytes and SHA-256 of one symbol's history document."""
    data = canonical_json(await build_market_history(con, symbol, start_ms, end_ms, schema))
    return data, sha256_hex(data)
