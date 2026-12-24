"""Market history for backtests, supplied as plain versioned records.

Relocated from Grid ``grid/backtest/market_store.py``. In Grid the module also
read Grid's own PostgreSQL tables (``ohlcv_1m``, ``candles_1m``,
``derivatives_metrics``) via asyncpg in ``load_from_grid``. Math must not read
another module's tables, so that reader is replaced by a typed input boundary:
``load_market_history`` accepts one ``math.backtest.market-history.v1``
document (plain JSON-compatible records, see ``MARKET_HISTORY_SCHEMA``) and
builds the same ``MemoryMarketStore`` with the same per-row conversion
``load_from_grid`` applied. Producing that document from Grid's history is the
Grid side of the boundary (a versioned export), not Math code.

Datasets (names and row shapes unchanged from Grid):

- ``candles``: 1m OHLCV records (``candles_1m``), rolled up to the requested
  timeframe on read.
- ``public_trade_aggregates``: 1m buy/sell volume and trade count
  (``trade_aggregates_1m``). Minutes without trades have no row.
- ``mark_price``, ``index_price``, ``open_interest``, ``funding``,
  ``premium_index``, ``long_short_ratio``: point values per timestamp
  (``derivatives``).
"""
from __future__ import annotations

import dataclasses

import math
from dataclasses import asdict, dataclass

from .coverage import Coverage, TimeRange

MINUTE_MS = 60_000
TIMEFRAME_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
                "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "6h": 21_600_000,
                "12h": 43_200_000, "1d": 86_400_000}
MAX_ROWS = 2_000_000


@dataclass(frozen=True)
class Candle:
    symbol: str
    timeframe: str
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    turnover: float | None = None
    complete: bool = True
    # A minute with no trades on the exchange, known from a complete source (Grid
    # marks it): a flat candle at the previous close with volume 0. It covers the
    # minute for readiness; it is not a fabricated price move.
    quiet: bool = False
    # Source quality from a v2 document (GOOD / ARCHIVE_VERIFIED / QUIET / KLINE /
    # DEGRADED, Grid ``grid.minute_source``); None for v1. A rolled-up candle
    # carries the worst quality of its minutes.
    quality: str | None = None


# Ordered best -> worst. DEGRADED minutes are present (coverage, readiness) but
# are not used to generate signals unless a caller asks (``include_degraded``).
QUALITIES = ("GOOD", "ARCHIVE_VERIFIED", "QUIET", "KLINE", "DEGRADED")
_QUALITY_RANK = {q: i for i, q in enumerate(QUALITIES)}


def worst_quality(qualities):
    known = [q for q in qualities if q is not None]
    return max(known, key=_QUALITY_RANK.__getitem__) if known else None


def timeframe_ms(timeframe):
    if timeframe not in TIMEFRAME_MS:
        raise ValueError(f"unsupported timeframe {timeframe!r}")
    return TIMEFRAME_MS[timeframe]


def _in_range(t, start_ms, end_ms):
    return (start_ms is None or t >= start_ms) and (end_ms is None or t <= end_ms)


def roll_up(minutes, timeframe):
    """1m candles (sorted) -> candles of ``timeframe``; partial buckets are incomplete."""
    step = timeframe_ms(timeframe)
    if step == MINUTE_MS:
        return list(minutes)
    out, bucket = [], []

    def flush():
        first, last = bucket[0], bucket[-1]
        turnovers = [c.turnover for c in bucket]
        out.append(Candle(first.symbol, timeframe, first.open_time // step * step, first.open,
                          max(c.high for c in bucket), min(c.low for c in bucket), last.close,
                          sum(c.volume for c in bucket),
                          None if None in turnovers else sum(turnovers),
                          len(bucket) == step // MINUTE_MS and all(c.complete for c in bucket),
                          quality=worst_quality(c.quality for c in bucket)))

    for candle in minutes:
        if bucket and candle.open_time // step != bucket[0].open_time // step:
            flush()
            bucket = []
        bucket.append(candle)
    if bucket:
        flush()
    return out


class MemoryMarketStore:
    """The read interface the backtest engine uses (formerly SQLiteMarketStore)."""

    def __init__(self):
        self._candles = {}   # (symbol, timeframe) -> {open_time: Candle}
        self._rows = {}      # (symbol, dataset, timeframe) -> [dict] sorted by open_time

    def add_candles(self, candles):
        for candle in candles:
            self._candles.setdefault((candle.symbol, candle.timeframe), {})[candle.open_time] = candle
        return self

    def _sorted_candles(self, symbol, timeframe):
        rows = self._candles.get((symbol, timeframe))
        return None if rows is None else [rows[t] for t in sorted(rows)]

    def add_rows(self, symbol, dataset, rows, timeframe="1m"):
        merged = {int(r["open_time"]): dict(r, t=int(r["open_time"]))
                  for r in self._rows.get((symbol, dataset, timeframe), [])}
        merged.update({int(r["open_time"]): dict(r, t=int(r["open_time"])) for r in rows})
        self._rows[(symbol, dataset, timeframe)] = [merged[t] for t in sorted(merged)]
        return self

    def iter_candles(self, symbol, timeframe="1m", batch_size=None, start_ms=None, end_ms=None,
                     include_degraded=False):
        """Complete candles in range. ``DEGRADED`` ones (v2 quality) are skipped
        unless ``include_degraded``: they are present for coverage, not for signals."""
        candles = self._sorted_candles(symbol, timeframe)
        if candles is None and timeframe != "1m" and (symbol, "1m") in self._candles:
            candles = roll_up(self._sorted_candles(symbol, "1m"), timeframe)
        for candle in candles or ():
            if (candle.complete and _in_range(candle.open_time, start_ms, end_ms)
                    and (include_degraded or candle.quality != "DEGRADED")):
                yield candle

    def iter_public_trade_aggregates(self, symbol, timeframe="1m", start_ms=None, end_ms=None):
        for row in self._rows.get((symbol, "public_trade_aggregates", timeframe), ()):
            if _in_range(row["open_time"], start_ms, end_ms):
                yield dict(row)

    def iter_rows(self, symbol, dataset, timeframe="1m", start_ms=None, end_ms=None):
        for row in self._rows.get((symbol, dataset, timeframe), ()):
            if _in_range(row["open_time"], start_ms, end_ms):
                yield dict(row)

    def frozen_rows(self, symbol, dataset, timeframe, start_ms, end_ms):
        """Export detached rows to Math's existing strict research snapshot builder.

        No point-value-to-OHLC conversion, fabricated turnover or event-history
        completeness. The snapshot builder independently checks quality and grid.
        """
        if dataset == "candles":
            # v1 rows keep their former shape (no ``quality`` key).
            return [{k: v for k, v in asdict(c).items() if k != "quality" or v is not None}
                    for c in self.iter_candles(symbol, timeframe, start_ms=start_ms, end_ms=end_ms)]
        if dataset == "public_trade_aggregates":
            return list(self.iter_public_trade_aggregates(
                symbol, timeframe, start_ms=start_ms, end_ms=end_ms))
        raise ValueError("DATASET_ADAPTER_UNAVAILABLE")

    def coverage(self, symbol, dataset="candles", timeframe="1m", step_ms=MINUTE_MS,
                 start_ms=None, end_ms=None):
        if dataset == "candles":
            # Coverage counts DEGRADED minutes as present (they exist; only signals skip them).
            times = [c.open_time for c in self.iter_candles(symbol, timeframe, start_ms=start_ms, end_ms=end_ms,
                                                             include_degraded=True)]
        else:
            times = [r["open_time"] for r in self.iter_rows(symbol, dataset, timeframe, start_ms, end_ms)]
        if not times:
            return Coverage(None, None, 0, ())
        gaps = tuple(TimeRange(a + step_ms, b - step_ms) for a, b in zip(times, times[1:]) if b - a > step_ms)
        return Coverage(times[0], times[-1], len(times), gaps)


MARKET_HISTORY_SCHEMA = "math.backtest.market-history.v1"
# v2 = v1 + an optional per-candle ``quality`` (one of ``QUALITIES``). Both accepted.
MARKET_HISTORY_SCHEMA_V2 = "math.backtest.market-history.v2"
MARKET_HISTORY_SCHEMAS = (MARKET_HISTORY_SCHEMA, MARKET_HISTORY_SCHEMA_V2)
_SECTIONS = ("candles_1m", "trade_aggregates_1m", "derivatives")
_DERIVATIVE_FIELDS = ("open_interest", "funding_rate", "mark_price", "index_price", "premium_index",
                      "long_short_buy_ratio", "long_short_sell_ratio")


class MarketHistoryError(ValueError):
    """A market-history document was refused; ``code`` names the reason."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _int(value, code):
    if type(value) is not int or value < 0:
        raise MarketHistoryError(code, repr(value))
    return value


def _num(value, field):
    """Finite number from int/float/decimal string (Grid stores NUMERIC); bools refused."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise MarketHistoryError("INVALID_NUMBER", field)
    try:
        out = float(value)
    except (ValueError, OverflowError) as exc:
        raise MarketHistoryError("INVALID_NUMBER", field) from exc
    if not math.isfinite(out):
        raise MarketHistoryError("NONFINITE_NUMBER", field)
    return out


def _opt(value, field):
    return None if value is None else _num(value, field)


def _rows(history, section, start_ms, end_ms, *, minute, v2=False):
    rows = history.get(section, [])
    if not isinstance(rows, list):
        raise MarketHistoryError("INVALID_SECTION", section)
    if len(rows) > MAX_ROWS:
        raise MarketHistoryError("ROW_LIMIT", section)
    seen, out = set(), []
    for row in rows:
        if not isinstance(row, dict):
            raise MarketHistoryError("INVALID_ROW", section)
        allowed = {'candles_1m': {'open_time','open','high','low','close','volume','turnover','quiet'}
                                 | ({'quality'} if v2 else set()),
                   'trade_aggregates_1m': {'open_time','buy_volume','sell_volume','trade_count'},
                   'derivatives': {'open_time',*_DERIVATIVE_FIELDS}}[section]
        extra=set(row)-allowed
        if extra:
            raise MarketHistoryError("UNKNOWN_FIELD", ",".join(sorted(map(str,extra))))
        t = _int(row.get("open_time"), "INVALID_OPEN_TIME")
        if minute and t % MINUTE_MS:
            raise MarketHistoryError("OFF_GRID_OPEN_TIME", f"{section} {t}")
        if not history["start_ms"] <= t <= history["end_ms"]:
            raise MarketHistoryError("ROW_OUTSIDE_WINDOW", f"{section} {t}")
        if t in seen:
            raise MarketHistoryError("DUPLICATE_OPEN_TIME", f"{section} {t}")
        seen.add(t)
        if _in_range(t, start_ms, end_ms):
            out.append((t, row))
    return sorted(out, key=lambda item: item[0])


def load_market_history(history, store=None, *, start_ms=None, end_ms=None):
    """Load one symbol's market-history document (v1 or v2) into a MemoryMarketStore.

    Replaces Grid's ``load_from_grid(con, symbol, start_ms, end_ms)``: the same
    conversion per row, but over caller-supplied records instead of Grid's
    tables. The document's ``[start_ms, end_ms]`` window is inclusive; rows
    outside it, off the minute grid (1m sections), duplicated, non-finite or
    over ``MAX_ROWS`` refuse the whole document (fail closed). ``start_ms`` /
    ``end_ms`` optionally narrow what is loaded (inclusive).
    """
    if not isinstance(history, dict) or history.get("schema") not in MARKET_HISTORY_SCHEMAS:
        raise MarketHistoryError("UNSUPPORTED_SCHEMA", repr(getattr(history, "get", lambda _k: None)("schema")))
    unknown = set(history) - {"schema", "symbol", "start_ms", "end_ms", *_SECTIONS}
    if unknown:
        raise MarketHistoryError("UNKNOWN_FIELD", ",".join(sorted(unknown)))
    symbol = history.get("symbol")
    if not isinstance(symbol, str) or not symbol:
        raise MarketHistoryError("INVALID_SYMBOL")
    lo = _int(history.get("start_ms"), "INVALID_WINDOW")
    hi = _int(history.get("end_ms"), "INVALID_WINDOW")
    if hi < lo:
        raise MarketHistoryError("INVALID_WINDOW", "end_ms precedes start_ms")
    if start_ms is not None:
        _int(start_ms,"INVALID_WINDOW")
    if end_ms is not None:
        _int(end_ms,"INVALID_WINDOW")
    if start_ms is not None and end_ms is not None and end_ms < start_ms:
        raise MarketHistoryError("INVALID_WINDOW","end_ms precedes start_ms")
    store = store or MemoryMarketStore()
    candles = []
    v2 = history["schema"] == MARKET_HISTORY_SCHEMA_V2
    for t, r in _rows(history, "candles_1m", None, None, minute=True, v2=v2):
        quality = r.get("quality")
        if quality is not None and quality not in QUALITIES:
            raise MarketHistoryError("INVALID_QUALITY", str(t))
        if "quality" in r and quality is None:
            raise MarketHistoryError("INVALID_QUALITY", str(t))
        candles.append(Candle(symbol, "1m", t, _num(r.get("open"), "open"), _num(r.get("high"), "high"),
                              _num(r.get("low"), "low"), _num(r.get("close"), "close"),
                              _num(r.get("volume"), "volume"), _opt(r.get("turnover"), "turnover"),
                              quality=quality))
        if "quiet" in r:
            if r["quiet"] is not True:
                raise MarketHistoryError("INVALID_QUIET", str(t))
            if not (candles[-1].open == candles[-1].high == candles[-1].low == candles[-1].close
                    and candles[-1].volume == 0 and not candles[-1].turnover):
                raise MarketHistoryError("INVALID_QUIET", f"quiet minute {t} must be flat with volume 0")
            if quality not in (None, "QUIET"):
                raise MarketHistoryError("INVALID_QUIET", f"quiet minute {t} has quality {quality}")
            candles[-1] = dataclasses.replace(candles[-1], quiet=True)
        elif quality == "QUIET":
            raise MarketHistoryError("INVALID_QUALITY", f"QUIET minute {t} must be marked quiet")
        candle = candles[-1]
        if (not 0 < candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high
                or candle.volume < 0 or (candle.turnover is not None and candle.turnover < 0)):
            raise MarketHistoryError("INVALID_OHLCV")
    aggregates = []
    for t, r in _rows(history, "trade_aggregates_1m", None, None, minute=True):
        buy, sell = _num(r.get("buy_volume"), "buy_volume"), _num(r.get("sell_volume"), "sell_volume")
        if buy < 0 or sell < 0:
            raise MarketHistoryError("INVALID_NUMBER", "trade_volume")
        count = r.get("trade_count")
        if type(count) is not int or count < 0:
            raise MarketHistoryError("INVALID_NUMBER", "trade_count")
        aggregates.append({"open_time": t, "buy_volume": buy, "sell_volume": sell,
                           "delta": buy - sell, "turnover": None, "trade_count": count,
                           "vwap": None, "max_trade": None})
    series = {"mark_price": [], "index_price": [], "open_interest": [], "funding": [],
              "premium_index": [], "long_short_ratio": []}
    for t, r in _rows(history, "derivatives", None, None, minute=False):
        for field in _DERIVATIVE_FIELDS:
            if r.get(field) is None:
                continue
            number = _num(r[field], field)
            if ((field in ('mark_price', 'index_price') and number <= 0)
                    or (field in ('open_interest', 'long_short_buy_ratio', 'long_short_sell_ratio') and number < 0)):
                raise MarketHistoryError("INVALID_NUMBER", field)
        extra = set(r) - {"open_time", *_DERIVATIVE_FIELDS}
        if extra:
            raise MarketHistoryError("UNKNOWN_FIELD", ",".join(sorted(extra)))
        if r.get("premium_index") is not None:
            series["premium_index"].append({"open_time": t, "value": _num(r["premium_index"], "premium_index")})
        if r.get("long_short_buy_ratio") is not None:
            buy = _num(r["long_short_buy_ratio"], "long_short_buy_ratio")
            sell = _num(0 if r.get("long_short_sell_ratio") is None else r["long_short_sell_ratio"], "long_short_sell_ratio")
            series["long_short_ratio"].append({"open_time": t, "buy_ratio": buy, "sell_ratio": sell,
                                               "long_short_ratio": _num(buy / sell, "long_short_ratio") if sell else None})
        for dataset, column in (("mark_price", "mark_price"), ("index_price", "index_price"),
                                ("open_interest", "open_interest"), ("funding", "funding_rate")):
            if r.get(column) is not None:
                series[dataset].append({"open_time": t, "value": _num(r[column], column)})
    # Validate the entire document before changing the caller's store. A bad
    # derivative or aggregate must not leave otherwise valid candles behind.
    candles = [c for c in candles if _in_range(c.open_time, start_ms, end_ms)]
    aggregates = [r for r in aggregates if _in_range(r["open_time"], start_ms, end_ms)]
    series = {key: [r for r in rows if _in_range(r["open_time"], start_ms, end_ms)] for key, rows in series.items()}
    store.add_candles(candles)
    store.add_rows(symbol, "public_trade_aggregates", aggregates)
    for dataset, rows in series.items():
        store.add_rows(symbol, dataset, rows)
    return store
