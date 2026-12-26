"""Typed sources from Grid's ``math.backtest.market-history.v1`` document as of t.

Only closed bars (``open_time + step <= as_of_ms``) are used. The bar grid is
regular; a missing bar is ``None`` in every source and is never interpolated.

Book snapshots are not part of the history document. They are accepted as a
separate ``math.book-snapshots.v1`` document::

  {"schema": "math.book-snapshots.v1", "symbol": "BTCUSDT",
   "snapshots": [{"t": ms, "bid": 1.0, "ask": 1.1, "bid_size": 3.0, "ask_size": 2.0}, ...]}

:func:`book_document_from_grid_rows` converts Grid ``orderbook_snapshots`` rows
(``ts, best_bid, best_ask, bid_depth, ask_depth``). Grid would have to add this
document (or a ``book_snapshots`` section) to what it sends; today Grid's
history document carries candles, 1m trade aggregates and derivatives only.
A bar's snapshot is the last one with ``open_time <= t < open_time + step``.

``book_features`` (rows of :mod:`.book_features`: archive replay, live
snapshots or Binance ``bookDepth``) becomes a ``BookFeatures`` source joined
as of each bar close (:func:`.book_features.book_features_asof`). A
``LevelSet`` source is always built from the bars (:mod:`.levels_source`), plus
optional stored ``levels`` rows; ``footprint`` rows become a
``FootprintSeries``.

The ``derivatives`` section becomes a ``DerivativesSeries`` (see
:func:`derivatives_asof`): per bar, the latest observation of each field
strictly before the bar close and not older than its staleness bound.
"""
from __future__ import annotations

import math
from datetime import datetime

from math_backtest.market_store import load_market_history

from . import typesys as T

STEPS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000}
BOOK_SCHEMA = "math.book-snapshots.v1"
MAX_BARS = 4096
MAX_SNAPSHOTS = 200_000


def _ms(value):
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    if type(value) is int:
        return value
    raise ValueError("BOOK_TIME")


def book_document_from_grid_rows(symbol, rows):
    """Grid ``orderbook_snapshots`` rows (mappings) -> ``math.book-snapshots.v1``."""
    snaps = []
    for r in rows:
        if r.get("best_bid") is None or r.get("best_ask") is None:
            continue
        snaps.append({"t": _ms(r["ts"]), "bid": float(r["best_bid"]), "ask": float(r["best_ask"]),
                      "bid_size": float(r.get("bid_depth") or 0), "ask_size": float(r.get("ask_depth") or 0)})
    snaps.sort(key=lambda s: s["t"])
    return {"schema": BOOK_SCHEMA, "symbol": symbol, "snapshots": snaps}


def _check_book(doc, symbol):
    if (type(doc) is not dict or doc.get("schema") != BOOK_SCHEMA or doc.get("symbol") != symbol
            or not set(doc) <= {"schema", "symbol", "snapshots"} or type(doc.get("snapshots")) is not list
            or len(doc["snapshots"]) > MAX_SNAPSHOTS):
        raise ValueError("BOOK_DOCUMENT")
    out = []
    for s in doc["snapshots"]:
        if type(s) is not dict or set(s) != {"t", "bid", "ask", "bid_size", "ask_size"} or type(s["t"]) is not int:
            raise ValueError("BOOK_SNAPSHOT")
        vals = [s[k] for k in ("bid", "ask", "bid_size", "ask_size")]
        if any(type(v) not in (int, float) or isinstance(v, bool) or not math.isfinite(v) for v in vals):
            raise ValueError("BOOK_SNAPSHOT")
        out.append({"t": s["t"], "bid": float(s["bid"]), "ask": float(s["ask"]),
                    "bid_size": float(s["bid_size"]), "ask_size": float(s["ask_size"])})
    return sorted(out, key=lambda s: s["t"])


# market_store dataset -> DerivativesSeries field
DERIVATIVE_DATASETS = {"funding": "funding_rate", "open_interest": "open_interest",
                       "long_short_ratio": "long_short_ratio", "premium_index": "premium_index"}


def derivative_rows(store, symbol, start_ms=None, end_ms=None):
    """{field: sorted [(t, value)]} from a MemoryMarketStore."""
    out = {}
    for dataset, field in DERIVATIVE_DATASETS.items():
        rows = []
        for r in store.iter_rows(symbol, dataset, start_ms=start_ms, end_ms=end_ms):
            v = r.get("long_short_ratio") if dataset == "long_short_ratio" else r.get("value")
            if type(v) in (int, float) and not isinstance(v, bool) and math.isfinite(v):
                rows.append((int(r["open_time"]), float(v)))
        if rows:
            out[field] = sorted(rows)
    return out


def derivatives_asof(times, step, rows, as_of_ms=None):
    """DerivativesSeries over bar open ``times``: for each bar and field the
    latest observation with ``t < bar close`` (and ``t < as_of_ms``) no older
    than ``typesys.DERIVATIVE_MAX_AGE_MS``; a bar with no current field is None.

    An observation stamped exactly at the close belongs to the next bar: it is
    not assumed to be known at the close."""
    import bisect
    out = [None] * len(times)
    if not rows:
        return out
    keys = {f: [t for t, _ in r] for f, r in rows.items()}
    for i, t in enumerate(times):
        close = t + step
        if as_of_ms is not None:
            close = min(close, as_of_ms)
        value = {}
        for field in T.DERIVATIVE_FIELDS:
            r = rows.get(field)
            if not r:
                value[field] = None
                continue
            k = bisect.bisect_left(keys[field], close) - 1
            value[field] = r[k][1] if k >= 0 and close - r[k][0] <= T.DERIVATIVE_MAX_AGE_MS[field] else None
        if any(v is not None for v in value.values()):
            out[i] = value
    return out


def _candles(history, timeframe, as_of_ms):
    store = load_market_history(history)
    step = STEPS[timeframe]
    return store, [c for c in store.iter_candles(history["symbol"], timeframe) if c.open_time + step <= as_of_ms]


def build_sources(history, timeframe="1m", as_of_ms=None, peer_history=None, book=None, max_bars=2048, *,
                  book_features=None, levels=None, footprint=None):
    """Returns ``{"times": [open_ms], "step_ms", "symbol", "sources": {type: (unit, series)}}``.
    ``times`` covers the last ``max_bars`` grid bars that close by ``as_of_ms``."""
    if timeframe not in STEPS:
        raise ValueError("TIMEFRAME")
    if type(max_bars) is not int or not 16 <= max_bars <= MAX_BARS:
        raise ValueError("MAX_BARS")
    step = STEPS[timeframe]
    if type(history) is not dict:
        raise ValueError("HISTORY")
    if as_of_ms is None:
        end = history.get("end_ms")
        if type(end) is not int:
            raise ValueError("AS_OF")
        as_of_ms = end + 60_000
    if type(as_of_ms) is not int or not 0 <= as_of_ms < 2 ** 53:
        raise ValueError("AS_OF")
    store, candles = _candles(history, timeframe, as_of_ms)
    if not candles:
        raise ValueError("NO_CLOSED_BARS")
    last = candles[-1].open_time
    first = max(candles[0].open_time, last - (max_bars - 1) * step)
    times = list(range(first, last + 1, step))
    index = {t: i for i, t in enumerate(times)}
    n = len(times)
    close = [None] * n
    ohlc = [None] * n
    volume = [None] * n
    for c in candles:
        i = index.get(c.open_time)
        if i is not None:
            close[i] = c.close
            ohlc[i] = (c.open, c.high, c.low, c.close)
            volume[i] = c.volume
    returns = [None] + [None if a is None or b is None else (math.log(b) - math.log(a)) * 1e4
                        for a, b in zip(close, close[1:])]
    sources = {T.PRICE_SERIES: ("price", close), T.RETURN_SERIES: ("bps", returns),
               T.OHLC_SERIES: ("price", ohlc), T.VOLUME_SERIES: ("volume", volume)}
    # Trade tape: complete buckets only (every minute of the bar present).
    minutes = step // 60_000
    agg = {}
    for r in store.iter_public_trade_aggregates(history["symbol"], "1m"):
        if r["open_time"] + 60_000 > as_of_ms:
            continue
        b = r["open_time"] // step * step
        if b in index:
            acc = agg.setdefault(b, [0.0, 0.0, 0, 0])
            acc[0] += r["buy_volume"]
            acc[1] += r["sell_volume"]
            acc[2] += r["trade_count"]
            acc[3] += 1
    seen = {r["open_time"] for r in store.iter_public_trade_aggregates(history["symbol"], "1m")}
    for c in store.iter_candles(history["symbol"], "1m"):
        # A verified quiet minute (no trades on the exchange) covers its minute.
        b = c.open_time // step * step
        if c.quiet and c.open_time not in seen and c.open_time + 60_000 <= as_of_ms and b in index:
            agg.setdefault(b, [0.0, 0.0, 0, 0])[3] += 1
    if agg:
        tape = [None] * n
        for b, (buy, sell, count, m) in agg.items():
            if m == minutes:
                tape[index[b]] = (buy, sell, count)
        sources[T.TRADE_TAPE] = ("volume", tape)
    deriv = derivative_rows(store, history["symbol"])
    if deriv:
        sources[T.DERIVATIVES_SERIES] = ("dimensionless", derivatives_asof(times, step, deriv, as_of_ms))
    if peer_history is not None:
        if peer_history.get("symbol") == history["symbol"]:
            raise ValueError("PEER_SAME_SYMBOL")
        _, peer = _candles(peer_history, timeframe, as_of_ms)
        peer_close = {c.open_time: c.close for c in peer}
        sources[T.MULTI_SERIES] = ("price", [None if close[i] is None or t not in peer_close
                                             else (close[i], peer_close[t]) for i, t in enumerate(times)])
    if book is not None:
        snaps = _check_book(book, history["symbol"])
        series = [None] * n
        for s in snaps:
            # A snapshot taken at or after the bar close is not known at the close.
            b = s["t"] // step * step
            if b in index and s["t"] < min(b + step, as_of_ms):
                series[index[b]] = {k: s[k] for k in ("bid", "ask", "bid_size", "ask_size")}
        sources[T.BOOK_SNAPSHOT_SERIES] = ("price", series)
    from . import book_features as BF
    from . import levels_source as LS
    if book_features is not None:
        rows = [r for r in BF.check_rows(book_features) if r["t"] < as_of_ms]
        sources[T.BOOK_FEATURES] = ("dimensionless", BF.book_features_asof(times, step, rows, as_of_ms))
    op = [None if x is None else x[0] for x in ohlc]
    hi = [None if x is None else x[1] for x in ohlc]
    lo = [None if x is None else x[2] for x in ohlc]
    sources[T.LEVEL_SET] = ("price", LS.levels_asof(
        times, step, op, hi, lo, close, volume,
        stored=None if levels is None else [r for r in LS.check_level_rows(levels) if r["t"] < as_of_ms]))
    if footprint is not None:
        rows = [r for r in LS.check_footprint_rows(footprint) if r["t"] + 60_000 <= as_of_ms]
        sources[T.FOOTPRINT_SERIES] = ("volume", LS.footprint_asof(times, step, rows))
    return {"symbol": history["symbol"], "timeframe": timeframe, "step_ms": step, "as_of_ms": as_of_ms,
            "times": times, "sources": sources}
