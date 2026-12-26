"""Evaluate a frozen strategy over the WHOLE stored history, chunk by chunk.

``experiment_protocol`` loads one bounded window (``MAX_BARS``) and screens /
walks forward inside it. The final evaluation of a candidate must cover all
the history there is: this module streams the history in chunks of
``chunk_bars`` bars, each loaded with ``warmup_bars`` of earlier bars so every
causal feature is identical to a single pass, and carries the account state
(equity, open position, pending order, last mark) from chunk to chunk through
``experiment_protocol.simulate(carry=...)``. Only one chunk of bars is in
memory at a time; per-bar returns are reduced to streaming statistics and a
daily series.

The result states the evaluated range explicitly (``evaluated.first_bar_ms``
/ ``last_bar_ms`` / ``bars``): a reader can see that the whole history was
covered and not a window of it.

Research only: no orders, ``trading_authorized=false``.
"""
from __future__ import annotations

import math

from . import experiment_protocol as ep
from .exit_policy import TP_BELOW_MIN_NET, exit_summary
from .strategy_spec import apply_params, chain_lookback, normalize_spec

SCHEMA = "math.experiment.full-history.v1"
DEFAULT_CHUNK_BARS = 20_000
DAY_MS = 86_400_000


class FullHistoryError(ValueError):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def warmup_bars(doc):
    """Bars of history every causal series needs before its first value."""
    feats = [chain_lookback(f) if "chain" in f else int(f.get("window", 1)) for f in doc["features"]]
    warm = max([doc["sizing"]["vol_lookback_bars"], 32, *feats]) * 4 + 8
    if "LevelSet" in _sources(doc):
        from math_research_methods.levels_source import warmup_bars as level_warmup
        warm = max(warm, level_warmup(ep.TIMEFRAME_MS[doc["data"]["timeframe"]]) + max(feats))
    return warm


def _sources(doc):
    """Typed sources the chain features of a spec read."""
    from .book_strategies import chain_input_types
    return set().union(*(chain_input_types(f["chain"]) for f in doc["features"] if "chain" in f))


class _Stream:
    """Streaming moments, compounding, drawdown and daily sums of bar returns."""

    def __init__(self):
        self.n = 0
        self.mean = 0.0
        self.m2 = 0.0
        self.log_growth = 0.0
        self.peak = 0.0
        self.max_dd = 0.0
        self.days = {}

    def add(self, t, r):
        self.n += 1
        delta = r - self.mean
        self.mean += delta / self.n
        self.m2 += delta * (r - self.mean)
        self.log_growth += math.log1p(r) if r > -1 else -math.inf
        self.peak = max(self.peak, self.log_growth)
        self.max_dd = max(self.max_dd, 1 - math.exp(self.log_growth - self.peak))
        k = t // DAY_MS
        self.days[k] = self.days.get(k, 0.0) + r

    def view(self, step):
        sd = math.sqrt(self.m2 / (self.n - 1)) if self.n > 1 else 0.0
        bpy = ep.YEAR_MS / step
        return {"bars": self.n, "mean_return": self.mean, "volatility": sd,
                "sharpe": self.mean / sd if sd > 0 else 0.0,
                "sharpe_annual": self.mean / sd * math.sqrt(bpy) if sd > 0 else 0.0,
                "total_return": math.exp(self.log_growth) - 1.0, "max_drawdown": self.max_dd}


def _count_bars(store, symbol, tf, start_ms, end_ms):
    n, first, last = 0, None, None
    for c in store.iter_candles(symbol, tf, start_ms=start_ms, end_ms=end_ms):
        n += 1
        first = c.open_time if first is None else first
        last = c.open_time
    return n, first, last


def _chunk_data(store, symbol, doc, tf, step, lo_ms, hi_ms, warm):
    """SymbolData for bars [lo_ms - warm bars, hi_ms] and the local index of lo_ms."""
    candles = list(store.iter_candles(symbol, tf, start_ms=lo_ms - warm * step, end_ms=hi_ms))
    d = ep.SymbolData(symbol, candles, step)
    first = next((i for i, t in enumerate(d.t) if t >= lo_ms), len(d.t))
    if doc["data"]["requires"]["trades"]:
        d.tape = ep.trade_tape(store, symbol, step, d.t[0] if d.t else lo_ms, hi_ms + step)
    if doc["data"]["requires"]["funding"]:
        from math_research_methods.inputs import derivative_rows
        d.derivatives = derivative_rows(store, symbol, (d.t[0] if d.t else lo_ms) - ep.FUNDING_INTERVAL_MS,
                                        hi_ms + step)
    d.features = ep.compute_features(d, None, doc["features"]) if doc["features"] else {}
    d.vol = ep._rolling_std(d.r, doc["sizing"]["vol_lookback_bars"])
    d.trend = ep._rolling_sum(d.r, 32)
    d.funding = [(int(r["open_time"]), float(r["value"]))
                 for r in store.iter_rows(symbol, "funding", start_ms=lo_ms - ep.FUNDING_INTERVAL_MS,
                                          end_ms=hi_ms + step + ep.FUNDING_TIME_TOLERANCE_MS)]
    return d, first


def evaluate_full_history(spec, frozen, store, symbol, start_ms=None, end_ms=None, *,
                          chunk_bars=DEFAULT_CHUNK_BARS, collect_returns=False):
    """Simulate ``spec`` with the frozen model ``frozen`` (``final_model`` of a
    protocol result: params, model, thresholds) on every stored bar of
    ``symbol`` in [start_ms, end_ms] (default: all of it)."""
    doc = normalize_spec(spec).document()
    if doc["data"]["peer_symbol"] is not None or doc["entry"]["mode"] == "event_tokens":
        raise FullHistoryError("FULL_HISTORY_UNSUPPORTED", "peer series and event tokens need request data")
    missing = sorted(_sources(doc) & {"BookFeatures", "FootprintSeries"})
    if missing:                          # without them every signal is empty: not a result of zero trades
        raise FullHistoryError("FULL_HISTORY_UNSUPPORTED", f"needs {', '.join(missing)}")
    if type(chunk_bars) is not int or chunk_bars < 16:
        raise FullHistoryError("BAD_CHUNK")
    cand = apply_params(doc, frozen["params"])
    model = dict(frozen["model"])
    thresholds = frozen["thresholds"]
    tf = cand["data"]["timeframe"]
    step = ep.TIMEFRAME_MS[tf]
    total, first_ms, last_ms = _count_bars(store, symbol, tf, start_ms, end_ms)
    if total < 3:
        raise FullHistoryError("NO_HISTORY", symbol)
    warm = warmup_bars(cand)
    hi_global = total - 1
    carry = {}
    stream = _Stream()
    trades, returns, chunks = [], [], 0
    ordinal, lo_ms = 0, first_ms
    capital = cand["sizing"]["capital"]
    while ordinal <= hi_global:
        hi_ms = lo_ms + (chunk_bars - 1) * step
        d, first = _chunk_data(store, symbol, cand, tf, step, lo_ms, min(hi_ms, last_ms), warm)
        stop = len(d.t) - 1
        if first > stop:
            break
        base = ordinal - first
        rets, tr, _ = ep.simulate(cand, model, d, first, hi_global - base, capital, thresholds,
                                  carry=carry, base=base, stop=stop)
        for t in sorted(rets):
            stream.add(t, rets[t])
            if collect_returns:
                returns.append((t, rets[t]))
        trades += tr
        chunks += 1
        ordinal += stop - first + 1
        lo_ms = d.t[stop] + step
        if carry.get("ruined"):
            break
    view = stream.view(step)
    net = math.fsum(t["net_pnl"] for t in trades)
    exits = exit_summary(trades)
    flags = carry.get("flags", {})
    exits["skipped"] = {TP_BELOW_MIN_NET: flags.get("skipped_" + TP_BELOW_MIN_NET, 0)}
    out = {"schema": SCHEMA, "symbol": symbol, "timeframe": tf,
           "evaluated": {"first_bar_ms": first_ms, "last_bar_ms": last_ms, "bars": view["bars"],
                         "stored_bars": total, "whole_history": view["bars"] == total,
                         "chunks": chunks, "chunk_bars": chunk_bars, "warmup_bars": warm},
           "metrics": dict(view, trades=len(trades), net_pnl=net,
                           fees=math.fsum(t["fees"] for t in trades),
                           hit_rate=(sum(1 for t in trades if t["net_pnl"] > 0) / len(trades)) if trades else None),
           "daily_returns": [[k * DAY_MS, v] for k, v in sorted(stream.days.items())],
           "exits": exits, "execution_assumptions": flags, "final_equity": carry.get("equity"),
           "trades_sample": [ep._trade_view(t) for t in trades[:200]], **ep.AUTHORITY}
    if collect_returns:
        out["returns"] = returns
        out["trades"] = trades
    return out
