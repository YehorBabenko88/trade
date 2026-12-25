"""Turn cached archive data into Math ``market-history.v2`` documents.

* Bybit minutes (derived from trades by Grid's archive parser): every minute
  of the window gets a candle; a minute without trades is a QUIET flat candle
  at the previous close (Grid ``minute_source`` semantics), trades are
  ``ARCHIVE_VERIFIED``. Buy/sell volumes go to ``trade_aggregates_1m``.
* Binance USD-M klines (proxy market): candles with quality ``KLINE``; taker
  buy volume gives buy/sell aggregates.
* Funding: Binance ``fundingRate`` (calc_time as published, verified zips).
  Bybit's funding history is not in its public archive and api.bybit.com is
  unreachable, so Bybit runs use Binance funding as a labelled proxy.
"""
from __future__ import annotations

import datetime as dt
import os

import survey_data as D

MINUTE = 60_000


def _month_range(start: dt.date, end: dt.date):
    return sorted({d.strftime("%Y-%m") for d in D.days(start, end)})


def funding_rows(cache, symbol, start: dt.date, end: dt.date):
    """[(calc_time_ms, rate)] from verified Binance fundingRate zips (missing months skipped)."""
    out = []
    for m in _month_range(start - dt.timedelta(days=1), end):
        _, path = D.binance_paths(cache, "fundingRate", symbol, m)
        if os.path.exists(path):
            out.extend(D.read_binance_funding(path))
    return sorted(out)


def bybit_days_available(cache, symbol, start: dt.date, end: dt.date):
    return [d for d in D.days(start, end) if os.path.exists(D.bybit_minute_path(cache, symbol, d))]


def longest_bybit_window(cache, symbols, start, end):
    """Longest run of consecutive days (ending at the latest common day) present for ALL symbols."""
    common = None
    for s in symbols:
        have = set(bybit_days_available(cache, s, start, end))
        common = have if common is None else common & have
    if not common:
        return None
    last = max(common)
    first = last
    while first - dt.timedelta(days=1) in common:
        first -= dt.timedelta(days=1)
    return first, last


def _ms(day: dt.date):
    return int(dt.datetime.combine(day, dt.time(), dt.timezone.utc).timestamp() * 1000)


def history_document(cache, source, symbol, start: dt.date, end: dt.date, *, with_funding=True):
    lo, hi = _ms(start), _ms(end) + 86_400_000 - MINUTE
    candles, aggs = [], []
    if source == "bybit":
        prev_close = None
        for day in D.days(start, end):
            rows = {r[0]: r for r in D.read_bybit_minutes(D.bybit_minute_path(cache, symbol, day))}
            for t in range(_ms(day), _ms(day) + 86_400_000, MINUTE):
                r = rows.get(t)
                if r is None:
                    if prev_close is None:
                        continue
                    candles.append({"open_time": t, "open": prev_close, "high": prev_close, "low": prev_close,
                                    "close": prev_close, "volume": 0.0, "quiet": True, "quality": "QUIET"})
                    continue
                _, o, h, l, c, buy, sell, n, _poc = r
                candles.append({"open_time": t, "open": o, "high": h, "low": l, "close": c, "volume": buy + sell,
                                "quality": "ARCHIVE_VERIFIED"})
                aggs.append({"open_time": t, "buy_volume": buy, "sell_volume": sell, "trade_count": n})
                prev_close = c
    elif source == "binance":
        for m in _month_range(start, end):
            _, path = D.binance_paths(cache, "klines", symbol, m)
            for t, o, h, l, c, v, qv, n, tb in D.read_binance_klines(path):
                if not lo <= t <= hi:
                    continue
                candles.append({"open_time": t, "open": o, "high": h, "low": l, "close": c, "volume": v,
                                "turnover": qv, "quality": "KLINE"})
                aggs.append({"open_time": t, "buy_volume": tb, "sell_volume": max(0.0, v - tb), "trade_count": n})
    else:
        raise ValueError(source)
    doc = {"schema": "math.backtest.market-history.v2", "symbol": symbol, "start_ms": lo, "end_ms": hi,
           "candles_1m": candles, "trade_aggregates_1m": aggs}
    if with_funding:
        doc["derivatives"] = [{"open_time": t, "funding_rate": r} for t, r in funding_rows(cache, symbol, start, end)
                              if lo <= t <= hi]
    return doc
