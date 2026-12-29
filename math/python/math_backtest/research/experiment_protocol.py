"""Strict, reproducible experiment protocol: does a StrategySpec make money after costs?

One request evaluates one :class:`~.strategy_spec.StrategySpec` on stored
history (``math.backtest.market-history.v1`` documents) with:

* **Walk-forward folds.** The development window is cut into ``folds + 1``
  equal time chunks; fold ``k`` tests chunk ``k``. Model fitting (quantile /
  z-score thresholds, the linear forecast) and the parameter search use only
  bars before the test chunk whose labels END before
  ``test_start - embargo`` (purge of overlapping labels + embargo). Features
  and volatility estimates are causal (bar ``i`` uses bars ``<= i``), so data
  after a fold cannot change that fold.
* **Sealed final holdout.** The last ``holdout_fraction`` of the requested
  window (a time boundary computed from the window, not from the data) is
  dropped BEFORE any computation unless ``reveal_holdout`` is true. Grid
  records every reveal and refuses re-tuning the same lineage against it.
  :func:`planner_view` strips holdout numbers for planners/LLMs.
* **Execution model.** Signal at bar close, fill no earlier than the open of
  the bar ``latency_bars`` later; taker/maker fees; half spread and impact
  from the stored book (else bounded explicit assumptions, flagged);
  optional book participation cap (partial fills); funding for perpetuals
  from stored derivatives (else an explicit assumption, flagged); capital and
  leverage limits. Fill arithmetic is shared with Grid's paper terminal
  (``strategy_execution``).
* **Attempt ledger.** Every parameter set evaluated (failed ones too) is an
  attempt; the count feeds the Deflated Sharpe Ratio.
* **Baselines at comparable risk.** Flat, volatility-scaled buy-and-hold and
  a volatility-controlled moving-average trend, plus ablations (each math
  link removed or replaced by its parent). Comparisons are made after
  scaling every series to the same volatility.
* **Statistics.** Deflated Sharpe Ratio and Hansen SPA / White RC with a
  stationary bootstrap (``protocol_statistics``).

Verdicts: ``INSUFFICIENT_DATA``, ``REJECTED``, ``OOS_RESEARCH_CANDIDATE``,
``HOLDOUT_PASSED``. Results always carry ``trading_authorized=false``,
``execution_authority=false`` and ``qualified=false``.
"""
from __future__ import annotations

import bisect
import copy
import math
import statistics as stats
import time

from ..market_store import TIMEFRAME_MS, load_market_history
from .protocol_statistics import (annualized_sharpe, deflated_sharpe, max_drawdown, moments,
                                  risk_matched, sharpe, spa_test)
from .strategy_execution import bar_market_fill, book_at
from .exit_policy import DEFAULT_EXIT_POLICY, TP_BELOW_MIN_NET, ExitCosts, beyond, exit_summary, min_take_profit_price
from .strategy_spec import (SpecError, apply_params, canonical_bytes, chain_lookback, feature_key, method_closure,
                            normalize_spec, search_candidates, sha256_of)

PROTOCOL_VERSION = "math.experiment.protocol.v1"
REQUEST_SCHEMA = "math.experiment.request.v1"
RESULT_SCHEMA = "math.experiment.result.v1"
VERDICTS = ("INSUFFICIENT_DATA", "REJECTED", "OOS_RESEARCH_CANDIDATE", "HOLDOUT_PASSED")
YEAR_MS = 365 * 24 * 3_600_000
FUNDING_INTERVAL_MS = 8 * 3_600_000
MAX_BARS = 100_000
MAX_HISTORIES = 17
MAX_BOOKS = 50_000
MAX_EVENTS = 50_000
MAX_ABLATIONS = 4
DEFAULT_PROTOCOL = {"folds": 4, "holdout_fraction": 0.2, "embargo_bars": None, "min_train_bars": 200,
                    "min_trades": 30, "min_holdout_trades": 10, "bootstrap": 300, "seed": 0,
                    "baselines": True, "ablations": True, "fold_index": None, "dsr_threshold": 0.95,
                    "spa_alpha": 0.05}
AUTHORITY = {"trading_authorized": False, "execution_authority": False, "qualified": False}


class ProtocolError(ValueError):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# ------------------------------------------------------------------ request

def _int(v, code, lo, hi):
    if type(v) is not int or not lo <= v <= hi:
        raise ProtocolError(code, f"integer in [{lo}, {hi}]")
    return v


def _protocol(raw):
    raw = raw or {}
    if type(raw) is not dict or set(raw) - set(DEFAULT_PROTOCOL):
        raise ProtocolError("BAD_PROTOCOL", ",".join(sorted(set(raw) - set(DEFAULT_PROTOCOL))) if type(raw) is dict else "")
    p = dict(DEFAULT_PROTOCOL, **raw)
    _int(p["folds"], "BAD_FOLDS", 2, 12)
    hf = p["holdout_fraction"]
    if type(hf) not in (int, float) or not 0.05 <= hf <= 0.5:
        raise ProtocolError("BAD_HOLDOUT_FRACTION", "0.05..0.5")
    if p["embargo_bars"] is not None:
        _int(p["embargo_bars"], "BAD_EMBARGO", 0, 10_000)
    _int(p["min_train_bars"], "BAD_MIN_TRAIN", 20, 1_000_000)
    _int(p["min_trades"], "BAD_MIN_TRADES", 1, 1_000_000)
    _int(p["min_holdout_trades"], "BAD_MIN_TRADES", 1, 1_000_000)
    _int(p["bootstrap"], "BAD_BOOTSTRAP", 50, 5000)
    _int(p["seed"], "BAD_SEED", 0, 2 ** 31)
    if p["fold_index"] is not None:
        _int(p["fold_index"], "BAD_FOLD_INDEX", 1, p["folds"])
    for k in ("baselines", "ablations"):
        if type(p[k]) is not bool:
            raise ProtocolError("BAD_PROTOCOL", k)
    for k, lo, hi in (("dsr_threshold", 0.5, 0.999), ("spa_alpha", 0.001, 0.5)):
        if type(p[k]) not in (int, float) or not lo <= p[k] <= hi:
            raise ProtocolError("BAD_PROTOCOL", k)
    return p


def holdout_start_ms(start_ms, end_ms, step, holdout_fraction):
    """Holdout boundary from the requested window alone (never from the data)."""
    span = end_ms + step - start_ms
    return start_ms + int(span * (1.0 - holdout_fraction)) // step * step


# ------------------------------------------------------------------ data

class SymbolData:
    """Bars of one symbol on the spec's timeframe plus causal derived series."""

    def __init__(self, symbol, candles, step):
        self.symbol, self.step = symbol, step
        self.t = [c.open_time for c in candles]
        self.o = [c.open for c in candles]
        self.h = [c.high for c in candles]
        self.l = [c.low for c in candles]
        self.c = [c.close for c in candles]
        self.v = [getattr(c, "volume", 0.0) for c in candles]
        self.tape = None      # {open_ms: (buy, sell, count)} complete bars, when the spec requires trades
        self.derivatives = None  # {field: [(t, value)]} when the spec requires funding (stored derivatives)
        n = len(self.t)
        self.r = [0.0] + [(math.log(self.c[i]) - math.log(self.c[i - 1])) * 1e4 for i in range(1, n)]
        self.index = {t: i for i, t in enumerate(self.t)}
        self.features = {}
        self.peer = None
        self.vol = []
        self.trend = []
        self.funding = []
        self.books = []
        self.book_features = None   # per-minute BookFeatures rows (request or derived from ``books``)
        self.footprint = None       # footprint rows when the spec requires it
        self.stored_levels = None   # stored level rows (Grid historical_levels), optional
        self._levels = None
        self.events = []
        self.event_times = []
        self.regime_input = []
        self.regime_times = []

    def __len__(self):
        return len(self.t)

    def contiguous(self, i, w):
        return i - w >= 0 and self.t[i] - self.t[i - w] == w * self.step


def _rolling_std(r, w):
    n = len(r)
    out = [None] * n
    s = s2 = 0.0
    for i in range(n):
        s += r[i]
        s2 += r[i] * r[i]
        if i >= w:
            s -= r[i - w]
            s2 -= r[i - w] * r[i - w]
        if i >= w:
            m = s / w
            var = max(0.0, s2 / w - m * m) * w / (w - 1)
            out[i] = math.sqrt(var)
    return out


def _rolling_sum(r, w):
    out = [None] * len(r)
    s = 0.0
    for i in range(len(r)):
        s += r[i]
        if i >= w:
            s -= r[i - w]
        if i >= w:
            out[i] = s
    return out


def compute_features(data, peer, feats):
    """Causal feature series: value at bar ``i`` uses only data up to the CLOSE
    of bar ``i``. ``series_composition`` METHODS use the ``window`` returns
    ending at bar ``i``; registry chains are evaluated by the method registry
    (each step shifted by its availability lag)."""
    out = {}
    legacy = [f for f in feats if "chain" not in f]
    for f in feats:
        if "chain" in f:
            out[feature_key(f)] = chain_values(data, peer, f)
    if not legacy:
        return out
    from .series_composition import METHODS
    n = len(data)
    out.update({(f["method"], f["window"]): [None] * n for f in legacy})
    windows = {}
    for f in legacy:
        windows.setdefault(f["window"], []).append(f)
    for w, fs in windows.items():
        order = method_closure(sorted({f["method"] for f in fs}))
        for i in range(w, n):
            if not data.contiguous(i, w):
                continue
            values = {"returns": data.r[i - w + 1:i + 1], "peer_returns": None}
            if peer is not None:
                closes = [peer.get(data.t[j]) for j in range(i - w, i + 1)]
                if all(c is not None and c > 0 for c in closes):
                    values["peer_returns"] = [(math.log(b) - math.log(a)) * 1e4 for a, b in zip(closes, closes[1:])]
            for key in order:
                m = METHODS[key]
                if any(values.get(p) is None for p in m.parents):
                    values[key] = None
                    continue
                try:
                    v = m.evaluate(values)
                except (ValueError, ZeroDivisionError, TypeError, ArithmeticError, KeyError):
                    v = None
                if isinstance(v, float) and not math.isfinite(v):
                    v = None
                values[key] = v
            for f in fs:
                v = values.get(f["method"])
                out[(f["method"], f["window"])][i] = float(v) if isinstance(v, (int, float)) and math.isfinite(v) else None
    return out


def chain_sources(data, peer):
    """Typed registry sources on the bars of ``data`` (index = bar).

    A gap in the bar grid is not interpolated: the bar after a gap has no
    return, and every typed value of a missing peer bar / book / tape bar is
    ``None``. Book snapshots are used only when taken strictly before the bar
    close (the same rule as ``math_research_methods.inputs``)."""
    n = len(data)
    rets = [None] + [data.r[i] if data.t[i] - data.t[i - 1] == data.step else None for i in range(1, n)]
    sources = {"PriceSeries": ("price", list(data.c)), "ReturnSeries": ("bps", rets),
               "OHLCSeries": ("price", [(data.o[i], data.h[i], data.l[i], data.c[i]) for i in range(n)]),
               "VolumeSeries": ("volume", list(data.v))}
    if peer is not None:
        sources["MultiSeries"] = ("price", [None if peer.get(t) is None else (data.c[i], peer[t])
                                            for i, t in enumerate(data.t)])
    if data.tape is not None:
        sources["TradeTape"] = ("volume", [data.tape.get(t) for t in data.t])
    if data.derivatives is not None:
        from math_research_methods.inputs import derivatives_asof
        sources["DerivativesSeries"] = ("dimensionless", derivatives_asof(data.t, data.step, data.derivatives))
    if data.books:
        series = [None] * n
        for b in data.books:
            k = bisect.bisect_right(data.t, b["t"]) - 1
            if k >= 0 and b["t"] < data.t[k] + data.step:
                (bid, bq), (ask, aq) = b["bids"][0], b["asks"][0]
                series[k] = {"bid": float(bid), "ask": float(ask), "bid_size": float(bq), "ask_size": float(aq)}
        sources["BookSnapshotSeries"] = ("price", series)
    book_rows = book_feature_rows(data)
    if book_rows:
        from math_research_methods.book_features import book_features_asof
        sources["BookFeatures"] = ("dimensionless", book_features_asof(data.t, data.step, book_rows))
    sources["LevelSet"] = ("price", level_series(data))
    if data.footprint is not None:
        from math_research_methods.levels_source import footprint_asof
        sources["FootprintSeries"] = ("volume", footprint_asof(data.t, data.step, data.footprint))
    return sources


def book_feature_rows(data):
    """Per-minute BookFeatures rows: the request's ``book_features`` if given,
    else derived from the stored ``books`` snapshots (latest per bar)."""
    if data.book_features is None and data.books:
        from math_research_methods.book_features import rows_from_snapshots
        data.book_features = rows_from_snapshots(data.books)
    return data.book_features or []


def level_series(data):
    """LevelSet per bar, from the bars (and stored levels) up to each close."""
    if data._levels is None:
        from math_research_methods.levels_source import levels_asof
        data._levels = levels_asof(data.t, data.step, data.o, data.h, data.l, data.c, data.v,
                                   stored=data.stored_levels)
    return data._levels


def chain_values(data, peer, f):
    """Lag-shifted chain series over all bars (no bar cap: the protocol bounds bars)."""
    from math_research_methods import default_registry
    from math_research_methods.engine import run_method, shift
    registry = default_registry()
    sources = chain_sources(data, peer)
    try:
        plan = registry.plan(f["chain"], {t: u for t, (u, _) in sources.items()})
    except ValueError:
        return [None] * len(data)       # e.g. a book chain on data without books
    previous = None
    for b in plan.steps:
        spec = registry.get(b.method)
        inputs = [previous if s is None else sources[s][1] for s in b.sources]
        previous = shift(run_method(spec, inputs, b.params), b.lag_bars)
    return [float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None
            for v in previous]


def feature_values(d, doc, fid):
    """Series of spec feature ``fid`` on ``d`` (computed once per feature key)."""
    for f in doc["features"]:
        if f["id"] == fid:
            key = feature_key(f)
            if key not in d.features:
                d.features.update(compute_features(d, d.peer, [f]))
            return d.features[key]
    raise ProtocolError("UNKNOWN_FEATURE", fid)


def _series_rows(rows, key="t"):
    return sorted(rows, key=lambda r: r[key])


def load_request(request):
    """Validate a request and build per-symbol data (holdout dropped unless revealed)."""
    if type(request) is not dict:
        raise ProtocolError("BAD_REQUEST")
    allowed = {"schema", "spec", "histories", "symbols", "start_ms", "end_ms", "protocol", "books",
               "regimes", "events", "prior_attempts", "reveal_holdout", "book_features", "levels", "footprint"}
    if set(request) - allowed:
        raise ProtocolError("UNKNOWN_FIELD", ",".join(sorted(set(request) - allowed))[:120])
    if request.get("schema") != REQUEST_SCHEMA:
        raise ProtocolError("SCHEMA", repr(request.get("schema")))
    try:
        spec = normalize_spec(request.get("spec"))
    except SpecError as exc:
        raise ProtocolError("SPEC_" + exc.code, exc.detail) from None
    doc = spec.document()
    protocol = _protocol(request.get("protocol"))
    tf = doc["data"]["timeframe"]
    step = TIMEFRAME_MS[tf]
    start_ms, end_ms = request.get("start_ms"), request.get("end_ms")
    _int(start_ms, "BAD_WINDOW", 0, 2 ** 53 - 1)
    _int(end_ms, "BAD_WINDOW", 0, 2 ** 53 - 1)
    if end_ms <= start_ms or start_ms % step or end_ms % step:
        raise ProtocolError("BAD_WINDOW", f"window must be aligned to {tf} with start < end")
    prior = request.get("prior_attempts", 0)
    _int(prior, "BAD_PRIOR_ATTEMPTS", 0, 10_000_000)
    reveal = request.get("reveal_holdout", False)
    if type(reveal) is not bool:
        raise ProtocolError("BAD_REVEAL")
    if reveal and protocol["fold_index"] is not None:
        raise ProtocolError("BAD_REVEAL", "a fold job never reveals the holdout")
    histories = request.get("histories")
    if type(histories) is not list or not 1 <= len(histories) <= MAX_HISTORIES:
        raise ProtocolError("BAD_HISTORIES")
    stores = {}
    for h in histories:
        try:
            symbol = h.get("symbol") if type(h) is dict else None
            if symbol in stores:
                raise ProtocolError("DUPLICATE_HISTORY", str(symbol))
            stores[symbol] = load_market_history(h)
        except ValueError as exc:
            if isinstance(exc, ProtocolError):
                raise
            raise ProtocolError("HISTORY_INVALID", str(getattr(exc, "code", exc))[:60]) from None
    peer_symbol = doc["data"]["peer_symbol"]
    symbols = request.get("symbols") or doc["data"]["symbols"] or [s for s in stores if s != peer_symbol]
    if type(symbols) is not list or not symbols or len(symbols) > 16 or any(s not in stores for s in symbols):
        raise ProtocolError("BAD_SYMBOLS", "every symbol needs a history document")
    hold = holdout_start_ms(start_ms, end_ms, step, protocol["holdout_fraction"])
    last = end_ms if reveal else hold - step
    peer = None
    if peer_symbol is not None:
        if peer_symbol not in stores:
            raise ProtocolError("PEER_HISTORY_MISSING", peer_symbol)
        peer = {c.open_time: c.close for c in stores[peer_symbol].iter_candles(peer_symbol, tf, start_ms=start_ms,
                                                                               end_ms=last)}
    books, regimes, events = (request.get(k) or {} for k in ("books", "regimes", "events"))
    book_features, stored_levels, footprint = (request.get(k) or {} for k in ("book_features", "levels", "footprint"))
    for name, value in (("books", books), ("regimes", regimes), ("events", events),
                        ("book_features", book_features), ("levels", stored_levels), ("footprint", footprint)):
        if type(value) is not dict or any(type(v) is not list for v in value.values()):
            raise ProtocolError("BAD_" + name.upper())
    out = []
    for symbol in symbols:
        candles = list(stores[symbol].iter_candles(symbol, tf, start_ms=start_ms, end_ms=last))
        if len(candles) > MAX_BARS:
            raise ProtocolError("TOO_MANY_BARS", f"{len(candles)} > {MAX_BARS}")
        data = SymbolData(symbol, candles, step)
        data.peer = peer
        if doc["data"]["requires"]["trades"]:
            data.tape = trade_tape(stores[symbol], symbol, step, start_ms, last + step)
        data.books = [b for b in _series_rows(_check_books(books.get(symbol, []))) if b["t"] < last + step] \
            if len(books.get(symbol, [])) <= MAX_BOOKS else []
        if doc["data"]["requires"]["funding"]:
            from math_research_methods.inputs import derivative_rows
            data.derivatives = derivative_rows(stores[symbol], symbol, start_ms - FUNDING_INTERVAL_MS, last + step)
        _auxiliary(data, symbol, last + step, book_features, stored_levels, footprint, doc["data"]["requires"],
                   doc["features"])
        data.features = compute_features(data, peer, doc["features"]) if doc["features"] else {}
        L = doc["sizing"]["vol_lookback_bars"]
        data.vol = _rolling_std(data.r, L)
        data.trend = _rolling_sum(data.r, 32)
        data.funding = [(int(r["open_time"]), float(r["value"]))
                        for r in stores[symbol].iter_rows(symbol, "funding", start_ms=start_ms - FUNDING_INTERVAL_MS,
                                                          end_ms=last + step + FUNDING_TIME_TOLERANCE_MS)]
        rows = books.get(symbol, [])
        if len(rows) > MAX_BOOKS:
            raise ProtocolError("TOO_MANY_BOOKS")
        data.books = [b for b in _series_rows(_check_books(rows)) if b["t"] < last + step]
        rows = regimes.get(symbol, [])
        data.regime_input = [(int(r["t"]), str(r["label"])[:64]) for r in _series_rows(_check_rows(rows, "label"))
                             if r["t"] < last + step]
        data.regime_times = [t for t, _ in data.regime_input]
        rows = events.get(symbol, [])
        if len(rows) > MAX_EVENTS:
            raise ProtocolError("TOO_MANY_EVENTS")
        data.events = [(int(r["t"]), frozenset(map(str, r["tokens"])))
                       for r in _series_rows(_check_rows(rows, "tokens")) if r["t"] < last + step]
        data.event_times = [t for t, _ in data.events]
        out.append(data)
    return spec, doc, protocol, out, {"start_ms": start_ms, "end_ms": end_ms, "holdout_start_ms": hold,
                                      "last_bar_ms": last, "step": step, "reveal": reveal, "prior_attempts": prior}


# requires flag -> (refusal code, does the symbol have that data in the window)
REQUIRED_DATA = {
    "trades": ("NO_TRADE_HISTORY", lambda d: bool(d.tape)),
    "funding": ("NO_DERIVATIVES_HISTORY", lambda d: bool(d.derivatives)),
    "book": ("NO_BOOK_HISTORY", lambda d: bool(book_feature_rows(d)) or bool(d.books)),
    "footprint": ("NO_FOOTPRINT_HISTORY", lambda d: bool(d.footprint)),
}


def _auxiliary(data, symbol, hi_ms, book_features, stored_levels, footprint, requires, feats=()):
    """Per-symbol book features, stored levels and footprint (only rows known
    before ``hi_ms``: the holdout stays out). A spec that requires a kind of
    data the window does not have is refused (never run without it)."""
    from math_research_methods import book_features as BF
    from math_research_methods import levels_source as LS
    try:
        if symbol in book_features:
            data.book_features = [r for r in BF.check_rows(book_features[symbol]) if r["t"] < hi_ms]
        if symbol in stored_levels:
            data.stored_levels = [r for r in LS.check_level_rows(stored_levels[symbol]) if r["t"] < hi_ms]
        if requires.get("footprint") and symbol in footprint:
            data.footprint = [r for r in LS.check_footprint_rows(footprint[symbol]) if r["t"] + 60_000 <= hi_ms]
    except ValueError as exc:
        raise ProtocolError("BAD_AUXILIARY_DATA", str(exc)[:60]) from None
    consumed = _consumed_kinds(feats)
    for key, (code, present) in REQUIRED_DATA.items():
        if requires.get(key) and key in consumed and not present(data):
            raise ProtocolError(code, f"{symbol}: a feature reads {key} data and the window has none")


def _consumed_kinds(feats):
    """``requires`` kinds that some chain feature actually reads (a spec may
    also require ``funding`` only for funding costs, which fall back to a
    flagged assumption; that is not a missing input)."""
    from math_research_methods import default_registry
    from .strategy_spec import requires_for_types
    reg = default_registry()
    types = set()
    for f in feats:
        for k, step in enumerate(f.get("chain") or []):
            for j, port in enumerate(reg.get(step["method"]).inputs):
                if not (k > 0 and j == 0):
                    types.update(port.types)
    flags, _ = requires_for_types(types)
    return {k for k, v in flags.items() if v}


def data_coverage(doc, datas):
    """Share of bars with each required kind of data (reported, never imputed)."""
    out = {}
    for d in datas:
        n = len(d) or 1
        cov = {}
        if doc["data"]["requires"].get("book"):
            rows = book_feature_rows(d)
            if rows:
                from math_research_methods.book_features import book_features_asof, coverage
                cov["book"] = round(coverage(book_features_asof(d.t, d.step, rows)), 6)
            else:
                cov["book"] = 0.0
        if doc["data"]["requires"].get("trades"):
            cov["trades"] = round(sum(1 for t in d.t if t in (d.tape or {})) / n, 6)
        if doc["data"]["requires"].get("footprint"):
            cov["footprint"] = round(len({r["t"] // d.step * d.step for r in d.footprint or []} & set(d.t)) / n, 6)
        if cov:
            out[d.symbol] = cov
    return out


def trade_tape(store, symbol, step, lo_ms, hi_ms):
    """Complete bars of 1m public trade aggregates: {bar open: (buy, sell, count)}.

    A minute without an aggregate row counts as covered with zero trades only
    when it is a verified quiet minute (``quiet`` 1m candle: Grid knows from a
    complete archive day that nothing traded); any other missing minute leaves
    the bar incomplete."""
    per = step // 60_000
    acc = {}
    seen = set()
    for r in store.iter_public_trade_aggregates(symbol, "1m", start_ms=lo_ms, end_ms=hi_ms - 60_000):
        b = int(r["open_time"]) // step * step
        seen.add(int(r["open_time"]))
        a = acc.setdefault(b, [0.0, 0.0, 0, 0])
        a[0] += float(r["buy_volume"])
        a[1] += float(r["sell_volume"])
        a[2] += int(r["trade_count"])
        a[3] += 1
    for c in store.iter_candles(symbol, "1m", start_ms=lo_ms, end_ms=hi_ms - 60_000):
        if c.quiet and c.open_time not in seen:
            acc.setdefault(c.open_time // step * step, [0.0, 0.0, 0, 0])[3] += 1
    return {b: (a[0], a[1], a[2]) for b, a in acc.items() if a[3] == per}


def _check_rows(rows, key):
    for r in rows:
        if type(r) is not dict or type(r.get("t")) is not int or key not in r:
            raise ProtocolError("BAD_ROWS", key)
        if key == "tokens" and (type(r["tokens"]) is not list or len(r["tokens"]) > 64):
            raise ProtocolError("BAD_ROWS", key)
    return rows


def _check_books(rows):
    out = []
    for r in rows:
        if type(r) is not dict or type(r.get("t")) is not int:
            raise ProtocolError("BAD_BOOKS")
        sides = []
        for side in ("bids", "asks"):
            levels = r.get(side)
            if type(levels) is not list or len(levels) > 200:
                raise ProtocolError("BAD_BOOKS")
            clean = []
            for lv in levels:
                try:
                    p, q = float(lv[0]), float(lv[1])
                except (TypeError, ValueError, IndexError):
                    raise ProtocolError("BAD_BOOKS") from None
                if math.isfinite(p) and math.isfinite(q) and p > 0 and q > 0:
                    clean.append((p, q))
            sides.append(clean)
        bids = sorted(sides[0], key=lambda x: -x[0])
        asks = sorted(sides[1], key=lambda x: x[0])
        if bids and asks and bids[0][0] < asks[0][0]:
            out.append({"t": r["t"], "bids": bids, "asks": asks})
    return out


# ------------------------------------------------------------------ folds

def fold_bounds(meta, folds):
    """[(test_start_ms, test_end_ms_exclusive)] for k = 1..folds plus chunk 0 start."""
    step = meta["step"]
    lo, hi = meta["start_ms"], meta["holdout_start_ms"]
    span = hi - lo
    b = [lo + (span * j // (folds + 1)) // step * step for j in range(folds + 2)]
    b[-1] = hi
    return [(b[k], b[k + 1]) for k in range(1, folds + 1)]


def purge_bars(doc):
    return max(doc["horizon_bars"], doc["cost_model"]["latency_bars"] + doc["exit"]["max_holding_bars"])


def embargo_ms(doc, protocol, step):
    bars = protocol["embargo_bars"]
    if bars is None:
        bars = max([chain_lookback(f) if "chain" in f else f["window"] for f in doc["features"]] or [1])
    return bars * step


def train_cutoff_ms(doc, protocol, step, test_start):
    """Training rows need ``t + (purge+1)*step <= test_start - embargo``."""
    return test_start - embargo_ms(doc, protocol, step) - (purge_bars(doc) + 1) * step


def _index_range(data, lo_ms, hi_ms):
    """Indices with lo_ms <= t < hi_ms."""
    return bisect.bisect_left(data.t, lo_ms), bisect.bisect_left(data.t, hi_ms) - 1


# ------------------------------------------------------------------ model

def _label(data, i, h):
    j = i + h
    if j >= len(data) or not data.contiguous(j, h):
        return None
    return (math.log(data.c[j]) - math.log(data.c[i])) * 1e4


def fit_model(doc, datas, train_hi_ms, train_lo_ms=None):
    """Thresholds / regression fitted ONLY on rows with t <= train_hi_ms."""
    entry = doc["entry"]
    model = {"thresholds": [], "forecast": None, "rows": 0, "train_hi_ms": train_hi_ms}
    if entry["mode"] == "event_tokens":
        return model
    rows = []
    for d in datas:
        lo, hi = _index_range(d, train_lo_ms if train_lo_ms is not None else -1, train_hi_ms + 1)
        for i in range(max(lo, 0), hi + 1):
            rows.append((d, i))
    model["rows"] = len(rows)
    if entry["mode"] == "threshold":
        for c in entry["conditions"]:
            values = sorted(v for v in (feature_values(d, doc, c["feature"])[i] for d, i in rows) if v is not None)
            if c["threshold_kind"] == "value":
                model["thresholds"].append(c["threshold"])
            elif not values:
                model["thresholds"].append(None)
            elif c["threshold_kind"] == "train_quantile":
                pos = c["threshold"] * (len(values) - 1)
                a = int(pos)
                b = min(a + 1, len(values) - 1)
                model["thresholds"].append(values[a] + (values[b] - values[a]) * (pos - a))
            else:
                mu = stats.fmean(values)
                sd = stats.pstdev(values) if len(values) > 1 else 0.0
                model["thresholds"].append(mu + c["threshold"] * sd)
        return model
    fid = entry["forecast"]["feature"]
    h = doc["horizon_bars"]
    xs, ys = [], []
    for d, i in rows:
        v = feature_values(d, doc, fid)[i]
        if v is None:
            continue
        y = _label(d, i, h)
        if y is None or d.t[i] + h * d.step > train_hi_ms:
            continue
        xs.append(v)
        ys.append(y)
    if len(xs) < 20:
        return model
    center, scale = stats.fmean(xs), stats.pstdev(xs)
    if scale < 1e-12:
        return model
    try:
        reg = stats.linear_regression([(x - center) / scale for x in xs], ys)
    except stats.StatisticsError:
        return model
    model["forecast"] = {"center": center, "scale": scale, "slope": reg.slope, "intercept": reg.intercept,
                         "samples": len(xs)}
    return model


def regime_thresholds(datas, train_hi_ms):
    vols = []
    for d in datas:
        lo, hi = _index_range(d, -1, train_hi_ms + 1)
        vols += [v for v in d.vol[max(lo, 0):hi + 1] if v is not None]
    if len(vols) < 3:
        return None
    vols.sort()
    return vols[len(vols) // 3], vols[2 * len(vols) // 3]


def regime_label(d, i, thresholds):
    """Causal regime at the close of bar ``i``: an input label (latest at or
    before the close) or vol tercile (training thresholds) x trailing trend."""
    if d.regime_input:
        close = d.t[i] + d.step
        k = bisect.bisect_right(d.regime_times, close) - 1
        if k >= 0:
            return d.regime_input[k][1]
        return "UNKNOWN"
    v, tr = d.vol[i], d.trend[i]
    if v is None or tr is None or thresholds is None:
        return "UNKNOWN"
    lvl = "vol_low" if v <= thresholds[0] else ("vol_mid" if v <= thresholds[1] else "vol_high")
    return lvl + ("|up" if tr >= 0 else "|down")


def signal(doc, model, d, i, regime, cost_book_age):
    """+1 / -1 / 0 decided at the CLOSE of bar ``i`` (only data <= close)."""
    entry, ab = doc["entry"], doc["abstain"]
    if regime in ab["skip_regimes"]:
        return 0
    v = d.vol[i]
    if ab["min_vol_bps"] is not None and (v is None or v < ab["min_vol_bps"]):
        return 0
    if ab["max_vol_bps"] is not None and (v is None or v > ab["max_vol_bps"]):
        return 0
    if ab["max_spread_bps"] is not None:
        book = book_at(d.books, d.t[i] + d.step, cost_book_age)
        if book is not None:
            bid, ask = book["bids"][0][0], book["asks"][0][0]
            if (ask - bid) / ((ask + bid) / 2) * 1e4 > ab["max_spread_bps"]:
                return 0
    side = 1 if entry["side"] == "long" else (-1 if entry["side"] == "short" else 0)
    if entry["mode"] == "threshold":
        for c, th in zip(entry["conditions"], model["thresholds"]):
            x = feature_values(d, doc, c["feature"])[i]
            if x is None or th is None or not ((x > th) if c["op"] == ">" else (x < th)):
                return 0
        return side
    if entry["mode"] == "linear_forecast":
        f = model["forecast"]
        x = feature_values(d, doc, entry["forecast"]["feature"])[i]
        if f is None or x is None:
            return 0
        forecast = f["intercept"] + f["slope"] * (x - f["center"]) / f["scale"]
        edge = entry["forecast"]["min_edge_bps"]
        s = 1 if forecast > edge else (-1 if forecast < -edge else 0)
        if side and s != side:
            return 0
        return s
    lo, hi = d.t[i], d.t[i] + d.step
    want = frozenset(entry["tokens"])
    k = bisect.bisect_right(d.event_times, lo)
    while k < len(d.events) and d.events[k][0] <= hi:
        if d.events[k][0] > lo and want <= d.events[k][1]:
            return side
        k += 1
    return 0


# ------------------------------------------------------------------ simulation

# Exchanges stamp a settlement a few ms after the boundary (Binance calc_time
# 1700006400003); such a record still belongs to the settlement at the boundary.
FUNDING_TIME_TOLERANCE_MS = 60_000


def _funding_rate(d, at_ms):
    if not d.funding:
        return None
    k = bisect.bisect_right(d.funding, (at_ms + FUNDING_TIME_TOLERANCE_MS, float("inf"))) - 1
    if k < 0 or at_ms - d.funding[k][0] > FUNDING_INTERVAL_MS:
        return None
    return d.funding[k][1]


def simulate(doc, model, d, lo, hi, capital, thresholds, collect=True, *, carry=None, base=0, stop=None):
    """Bar-level simulation over indices [lo, hi]; positions are closed at the
    close of ``hi``. Returns (bar returns keyed by bar time, trades, flags).

    Resumable (``full_history``): ``carry`` holds the account state between
    chunks (equity, open position, pending order, last mark, flags) with bar
    positions as GLOBAL ordinals; ``base`` is the global ordinal of local index
    0 and ``stop`` the last local index of this chunk (``hi`` may lie beyond
    the chunk: the forced close happens only at the true last bar)."""
    cost, ex, sz = doc["cost_model"], doc["exit"], doc["sizing"]
    step = d.step
    L = cost["latency_bars"]
    bars_per_year = YEAR_MS / step
    target_bar = sz["target_annual_vol"] / math.sqrt(bars_per_year) * 1e4
    book_age = max(15_000, step)
    equity = capital
    pos = None          # dict(side, qty, entry, entry_i, ...)
    pending = None      # dict(kind, at, side, ...)
    rets, trades = {}, []
    flags = {"spread_assumed": 0, "slippage_assumed": 0, "funding_assumed": 0, "partial_fills": 0,
             "fills": 0, "funding_from_data": 0}
    tp_feature, sl_feature = ex.get("take_profit_feature"), ex.get("stop_loss_feature")
    if tp_feature or sl_feature:
        flags.update(skipped_no_exit_level=0, cancelled_at_fill=0)
    prev_mark = equity
    if carry:
        equity, prev_mark, flags = carry["equity"], carry["prev_mark"], carry["flags"]
        pos = carry["pos"] and dict(carry["pos"], entry_i=carry["pos"]["entry_i"] - base)
        pending = carry["pending"] and dict(carry["pending"], at=carry["pending"]["at"] - base)

    exit_cost = dict(cost, max_book_participation=None)  # exits always flatten
    hold_ms = ex["max_holding_bars"] * step
    funding_bps = cost["assumed_funding_bps_per_8h"] if cost["perpetual"] and cost["funding"] != "none" else 0.0
    tp_costs = ExitCosts(cost["taker_fee_rate"], cost["maker_fee_rate"], 0.0, 0.0, funding_bps)
    entry_adverse = (cost["fallback_half_spread_bps"] + cost["fallback_slippage_bps"]) / 1e4
    flags.setdefault("tp_lifted_to_min_net", 0)
    flags.setdefault("skipped_" + TP_BELOW_MIN_NET, 0)

    def tp_reachable(i, direction):
        """A spec with a TP enters only when the minimum-net TP is within
        ``reach_k`` x bar volatility x sqrt(holding bars) of the close."""
        if ex["take_profit_bps"] is None or not d.vol[i]:
            return True
        side = "long" if direction > 0 else "short"
        pe = d.c[i] * (1 + direction * entry_adverse)
        need_bps = abs(math.log(min_take_profit_price(side, pe, tp_costs, DEFAULT_EXIT_POLICY, hold_ms) / d.c[i])) * 1e4
        return need_bps <= DEFAULT_EXIT_POLICY.reach_k * d.vol[i] * math.sqrt(ex["max_holding_bars"])

    def fill(side, qty, ref, t, entry=True):
        book = book_at(d.books, t, book_age)
        f = bar_market_fill(ref, side, qty, book, cost if entry else exit_cost)
        b = f["basis"]
        flags["fills"] += 1
        if b.get("spread") == "ASSUMED_BOUNDED":
            flags["spread_assumed"] += 1
        if b.get("slippage") == "ASSUMED_BOUNDED":
            flags["slippage_assumed"] += 1
        if b.get("partial_fill"):
            flags["partial_fills"] += 1
        return f

    def close_pos(i, raw_price, reason, kind):
        nonlocal equity, pos
        side = "sell" if pos["dir"] > 0 else "buy"
        t = d.t[i] if kind != "close" else d.t[i] + step
        if kind == "limit":
            price, fee_rate, spread_c, slip_c = raw_price, cost["maker_fee_rate"], 0.0, 0.0
        else:
            f = fill(side, pos["qty"], raw_price, t, entry=False)
            price = f["price"]
            fee_rate = cost["taker_fee_rate"]
            spread_c = pos["qty"] * raw_price * f["half_spread_bps"] / 1e4
            slip_c = pos["qty"] * raw_price * f["impact_bps"] / 1e4
        fee = price * pos["qty"] * fee_rate
        pnl = pos["dir"] * pos["qty"] * (price - pos["price"])
        equity += pnl - fee
        tr = pos["trade"]
        tr.update(exit_t=t, exit_price=price, exit_reason=reason, exit_fee=fee)
        tr["fees"] += fee
        tr["spread_cost"] += spread_c
        tr["slippage_cost"] += slip_c
        tr["gross_pnl"] = pos["dir"] * pos["qty"] * (raw_price - pos["ref"])
        tr["net_pnl"] = pos["dir"] * pos["qty"] * (price - pos["price"]) - tr["entry_fee"] - fee - tr["funding"]
        trades.append(tr)
        pos = None

    last = hi if stop is None else min(hi, stop)
    ruined = False
    for i in range(lo, last + 1):
        t_open, t_close = d.t[i], d.t[i] + step
        # 1) pending market orders execute at this bar's OPEN (latency honoured)
        if pending is not None and pending["at"] == i:
            if pending["kind"] == "exit" and pos is not None:
                close_pos(i, d.o[i], pending["reason"], "market")
            elif pending["kind"] == "entry" and pos is None and equity > 0:
                side = "buy" if pending["dir"] > 0 else "sell"
                notional = min(pending["notional"], equity * sz["max_leverage"])
                qty = notional / d.o[i]
                f = fill(side, qty, d.o[i], t_open)
                check = _levels_at_fill(pending, f["price"], tp_costs, hold_ms) if f["qty"] > 0 and f["price"] else None
                if check == "STOP_CROSSED":
                    flags["cancelled_at_fill"] += 1      # the fill is already beyond the stop
                elif check == TP_BELOW_MIN_NET:
                    flags["skipped_" + TP_BELOW_MIN_NET] += 1   # the level no longer nets the minimum
                elif f["qty"] > 0 and f["price"]:
                    qty = f["qty"]
                    fee = f["price"] * qty * cost["taker_fee_rate"]
                    equity -= fee
                    tr = {"symbol": d.symbol, "side": "long" if pending["dir"] > 0 else "short",
                          "signal_t": pending["signal_t"], "entry_t": t_open, "entry_price": f["price"],
                          "qty": qty, "notional": qty * d.o[i], "entry_fee": fee, "fees": fee, "funding": 0.0,
                          "spread_cost": qty * d.o[i] * f["half_spread_bps"] / 1e4,
                          "slippage_cost": qty * d.o[i] * f["impact_bps"] / 1e4,
                          "regime": pending["regime"], "basis": f["basis"],
                          "entry_features":pending.get('entry_features',{})}
                    pos = {"dir": pending["dir"], "qty": qty, "price": f["price"], "ref": d.o[i], "entry_i": i,
                           "trade": tr}
                    tr["entry_notional"] = qty * f["price"]
                    tp, sl = ex["take_profit_bps"], ex["stop_loss_bps"]
                    pos["tp"] = None if tp is None else f["price"] * (1 + pos["dir"] * tp / 1e4)
                    pos["sl"] = None if sl is None else f["price"] * (1 - pos["dir"] * sl / 1e4)
                    # Level exits are prices fixed at the signal (the level itself);
                    # they were checked against the minimum-net floor at the fill.
                    if pending.get("tp_price") is not None:
                        pos["tp"] = pending["tp_price"]
                    if pending.get("sl_price") is not None:
                        pos["sl"] = pending["sl_price"]
                    if pos["tp"] is not None:
                        # docs/EXIT-POLICY.md: a TP nets >= min_net_profit_pct of the
                        # entry notional after both fees (maker at the TP limit) and
                        # the expected funding; a lower spec TP is lifted, never kept.
                        floor = min_take_profit_price(tr["side"], f["price"], tp_costs, DEFAULT_EXIT_POLICY, hold_ms,
                                                      stop=pos["sl"])
                        tr["min_take_profit"] = floor
                        if not beyond(tr["side"], pos["tp"], floor):
                            pos["tp"] = floor
                            tr["tp_lifted_to_min_net"] = True
                            flags["tp_lifted_to_min_net"] += 1
                    if pending.get("tp_price") is not None or pending.get("sl_price") is not None:
                        tr["take_profit_price"], tr["stop_loss_price"] = pos["tp"], pos["sl"]
            pending = None
        # 2) TP / SL inside the bar (stop first when both are touched)
        if pos is not None:
            sl, tp = pos.get("sl"), pos.get("tp")
            gap_ok = i > pos["entry_i"]
            if pos["dir"] > 0:
                if sl is not None and gap_ok and d.o[i] <= sl:
                    close_pos(i, d.o[i], "SL_GAP", "market")
                elif sl is not None and d.l[i] <= sl:
                    close_pos(i, sl, "SL", "market")
                elif tp is not None and d.h[i] > tp:
                    close_pos(i, tp, "TP", "limit")
            else:
                if sl is not None and gap_ok and d.o[i] >= sl:
                    close_pos(i, d.o[i], "SL_GAP", "market")
                elif sl is not None and d.h[i] >= sl:
                    close_pos(i, sl, "SL", "market")
                elif tp is not None and d.l[i] < tp:
                    close_pos(i, tp, "TP", "limit")
        # 3) funding at settlements inside (open, close]
        if pos is not None and cost["perpetual"] and cost["funding"] != "none":
            s = (t_open // FUNDING_INTERVAL_MS + 1) * FUNDING_INTERVAL_MS
            while s <= t_close:
                rate = _funding_rate(d, s) if cost["funding"] == "data" else None
                if rate is None:
                    rate = cost["assumed_funding_bps_per_8h"] / 1e4 * pos["dir"]  # always a cost
                    flags["funding_assumed"] += 1
                else:
                    flags["funding_from_data"] += 1
                amount = rate * pos["dir"] * pos["qty"] * d.c[i]
                equity -= amount
                pos["trade"]["funding"] += amount
                s += FUNDING_INTERVAL_MS
        # 4) decisions at the CLOSE
        regime = regime_label(d, i, thresholds)
        sig = signal(doc, model, d, i, regime, book_age) if i < hi else 0
        if pos is not None and pending is None:
            held = i - pos["entry_i"] + 1
            reason = None
            if held >= ex["max_holding_bars"]:
                reason = "TIME"
            elif ex["exit_on_signal_flip"] and sig == -pos["dir"]:
                reason = "SIGNAL_FLIP"
            if reason is not None:
                if i + L <= hi:
                    pending = {"kind": "exit", "at": i + L, "reason": reason}
        elif pos is None and pending is None and sig != 0 and i + L <= hi and equity > 0 and not tp_reachable(i, sig):
            flags["skipped_" + TP_BELOW_MIN_NET] += 1
        elif pos is None and pending is None and sig != 0 and i + L <= hi and equity > 0:
            v = d.vol[i]
            if sz["mode"] == "vol_target":
                lev = sz["max_leverage"] if not v else min(sz["max_leverage"], target_bar / v)
            else:
                lev = min(sz["fraction"], sz["max_leverage"])
            pending = {"kind": "entry", "at": i + L, "dir": sig, "notional": equity * lev, "signal_t": t_close,
                       "regime": regime,
                       "entry_features":{f['id']:float(value) for f in doc['features']
                                         if isinstance((value:=feature_values(d,doc,f['id'])[i]),(int,float))
                                         and math.isfinite(value)}}
            if tp_feature or sl_feature:
                levels = exit_levels(doc, d, i, sig, tp_feature, sl_feature,
                                     d.c[i] * (1 + sig * entry_adverse), tp_costs, hold_ms)
                if levels == "NO_LEVEL":
                    flags["skipped_no_exit_level"] += 1
                    pending = None
                elif levels == TP_BELOW_MIN_NET:
                    flags["skipped_" + TP_BELOW_MIN_NET] += 1
                    pending = None
                else:
                    pending.update(levels)
        # 5) forced exit at the close of the last bar
        if i == hi and pos is not None:
            close_pos(i, d.c[i], "SEGMENT_END", "close")
        mark = equity + (pos["dir"] * pos["qty"] * (d.c[i] - pos["price"]) if pos is not None else 0.0)
        rets[d.t[i]] = (mark - prev_mark) / prev_mark if prev_mark > 0 else 0.0
        prev_mark = mark
        if mark <= 0:
            ruined = True
            break
    if carry is not None:
        carry.update(equity=equity, prev_mark=prev_mark, flags=flags, ruined=ruined or carry.get("ruined", False),
                     pos=pos and dict(pos, entry_i=pos["entry_i"] + base),
                     pending=pending and dict(pending, at=pending["at"] + base))
    return rets, trades, flags


def exit_levels(doc, d, i, direction, tp_feature, sl_feature, entry_estimate, tp_costs, hold_ms):
    """Take-profit / stop prices fixed at the signal close of bar ``i``.

    A feature's value is a distance in bps from the close (e.g. the next level
    in the trade direction, a price behind a density). Returns
    ``{"tp_price", "sl_price"}``; ``"NO_LEVEL"`` when a required distance is
    missing (no level to exit at); or ``exit_policy.TP_BELOW_MIN_NET`` when the
    level would net less than the policy minimum (one floor formula:
    ``exit_policy.min_take_profit_price``). A level TP is never lifted off its
    level: such an entry is skipped, unlike a fixed spec TP, which is lifted."""
    c = d.c[i]
    out = {"tp_price": None, "sl_price": None}
    for key, feature in (("tp", tp_feature), ("sl", sl_feature)):
        if not feature:
            continue
        x = feature_values(d, doc, feature)[i]
        if x is None or not x > 0:
            return "NO_LEVEL"
        out[key + "_price"] = c * (1 + direction * x / 1e4) if key == "tp" else c * (1 - direction * x / 1e4)
    if out["tp_price"] is not None:
        side = "long" if direction > 0 else "short"
        floor = min_take_profit_price(side, entry_estimate, tp_costs, DEFAULT_EXIT_POLICY, hold_ms,
                                      stop=out["sl_price"])
        if not beyond(side, out["tp_price"], floor):
            return TP_BELOW_MIN_NET
    return out


def _levels_at_fill(pending, fill_price, tp_costs, hold_ms):
    """At the fill: ``STOP_CROSSED`` when the fill is already beyond the stop,
    ``TP_BELOW_MIN_NET`` when the level no longer nets the policy minimum
    from the actual fill price, else None."""
    direction = pending["dir"]
    sl, tp = pending.get("sl_price"), pending.get("tp_price")
    if sl is not None and not direction * (fill_price - sl) > 0:
        return "STOP_CROSSED"
    if tp is not None:
        side = "long" if direction > 0 else "short"
        floor = min_take_profit_price(side, fill_price, tp_costs, DEFAULT_EXIT_POLICY, hold_ms, stop=sl)
        if not beyond(side, tp, floor):
            return TP_BELOW_MIN_NET
    return None


def exposure_baseline(d, lo, hi, exposures, cost):
    """Target-exposure series (decided at close i, held close i -> close i+1),
    costs on exposure changes (taker fee + half spread + slippage)."""
    rate = cost["taker_fee_rate"] + (cost["fallback_half_spread_bps"] + cost["fallback_slippage_bps"]) / 1e4
    rets, held = {}, 0.0
    for i in range(lo, hi + 1):
        r = held * (d.c[i] / d.c[i - 1] - 1.0) if i > 0 and i > lo else 0.0
        target = exposures(i) if i < hi else 0.0
        if held == 0.0 or target == 0.0 or abs(target - held) / max(abs(held), 1e-12) > 0.25:
            r -= abs(target - held) * rate
            held = target
        rets[d.t[i]] = r
    return rets


def baselines(doc, d, lo, hi):
    sz, cost = doc["sizing"], doc["cost_model"]
    target_bar = sz["target_annual_vol"] / math.sqrt(YEAR_MS / d.step) * 1e4
    lev = lambda i: (min(sz["max_leverage"], target_bar / d.vol[i]) if d.vol[i] else 0.0)
    out = {"flat": {d.t[i]: 0.0 for i in range(lo, hi + 1)},
           "buy_and_hold_vol": exposure_baseline(d, lo, hi, lev, cost)}

    def trend(i):
        if i < 100:
            return 0.0
        fast = math.fsum(d.c[i - 19:i + 1]) / 20
        slow = math.fsum(d.c[i - 99:i + 1]) / 100
        return (1.0 if fast > slow else -1.0) * lev(i)
    out["trend_ma_vol"] = exposure_baseline(d, lo, hi, trend, cost)
    return out


# ------------------------------------------------------------------ portfolio

def portfolio(series_list, times):
    """Equal-capital portfolio return per bar time (missing symbol bar = 0)."""
    k = len(series_list)
    return [math.fsum(s.get(t, 0.0) for s in series_list) / k for t in times]


def _times(datas, lo_ms, hi_ms):
    ts = set()
    for d in datas:
        a, b = _index_range(d, lo_ms, hi_ms)
        ts.update(d.t[a:b + 1])
    return sorted(ts)


def run_segment(doc, model, datas, lo_ms, hi_ms, thresholds):
    """Simulate every symbol on [lo_ms, hi_ms) -> (per-symbol returns, trades, flags)."""
    capital = doc["sizing"]["capital"] / len(datas)
    per, trades, flags = [], [], {}
    for d in datas:
        a, b = _index_range(d, lo_ms, hi_ms)
        if b - a < 2:
            per.append({})
            continue
        rets, tr, fl = simulate(doc, model, d, a, b, capital, thresholds)
        per.append(rets)
        trades += tr
        for k, v in fl.items():
            flags[k] = flags.get(k, 0) + v
    return per, trades, flags


def segment_metrics(returns, trades, step):
    bpy = YEAR_MS / step
    n, mean, std, skew, kurt = moments(returns)
    net = math.fsum(t["net_pnl"] for t in trades)
    return {"bars": n, "trades": len(trades), "net_pnl": net,
            "gross_pnl": math.fsum(t["gross_pnl"] for t in trades),
            "fees": math.fsum(t["fees"] for t in trades),
            "spread_cost": math.fsum(t["spread_cost"] for t in trades),
            "slippage_cost": math.fsum(t["slippage_cost"] for t in trades),
            "funding": math.fsum(t["funding"] for t in trades),
            "hit_rate": (sum(1 for t in trades if t["net_pnl"] > 0) / len(trades)) if trades else None,
            "mean_return": mean, "volatility": std, "sharpe": mean / std if std > 0 else 0.0,
            "sharpe_annual": (mean / std * math.sqrt(bpy)) if std > 0 else 0.0,
            "total_return": math.prod(1 + r for r in returns) - 1.0 if returns else 0.0,
            "max_drawdown": max_drawdown(returns)}


# ------------------------------------------------------------------ search

class Ledger:
    def __init__(self):
        self.rows = []

    def add(self, kind, fold, params, objective, status, cpu, error=None, variant=None):
        self.rows.append({"attempt_no": len(self.rows) + 1, "kind": kind, "fold": fold, "params": params,
                          "variant": variant, "objective": objective, "status": status, "error": error,
                          "cpu_seconds": round(cpu, 6)})


def select_params(doc, datas, train_lo, train_hi, ledger, fold, variant=None):
    """Search on the TRAINING window only. Returns (best params, best model, candidates)."""
    best = None
    evaluated = []
    thresholds = regime_thresholds(datas, train_hi)
    for params in search_candidates(doc):
        started = time.process_time()
        try:
            cand = apply_params(doc, params)
            model = fit_model(cand, datas, train_hi)
            per, trades, _ = run_segment(cand, model, datas, train_lo, train_hi + datas[0].step, thresholds)
            series = portfolio(per, _times(datas, train_lo, train_hi + datas[0].step))
            objective = sharpe(series) if trades else None
            status = "OK" if trades else "NO_TRADES"
            ledger.add("search", fold, params, objective, status, time.process_time() - started, variant=variant)
            evaluated.append((params, cand, model))
            if objective is not None and (best is None or objective > best[0]):
                best = (objective, params, cand, model)
        except (ValueError, ArithmeticError, SpecError) as exc:
            ledger.add("search", fold, params, None, "FAILED", time.process_time() - started,
                       error=str(exc)[:200], variant=variant)
    if best is None and evaluated:
        params, cand, model = evaluated[0]
        return params, cand, model, evaluated
    if best is None:
        return None, None, None, evaluated
    return best[1], best[2], best[3], evaluated


def run_fold(doc, protocol, datas, meta, k, ledger, variant=None, all_candidates=True, with_baselines=True):
    """Fit + search before fold ``k``; evaluate the chosen (and every) candidate on it."""
    bounds = fold_bounds(meta, protocol["folds"])
    test_lo, test_hi = bounds[k - 1]
    step = meta["step"]
    train_hi = train_cutoff_ms(doc, protocol, step, test_lo)
    train_lo = meta["start_ms"]
    train_rows = sum(max(0, _index_range(d, train_lo, train_hi + 1)[1] - _index_range(d, train_lo, train_hi + 1)[0] + 1)
                     for d in datas)
    out = {"fold": k, "train": [train_lo, train_hi], "test": [test_lo, test_hi - step], "train_rows": train_rows,
           "status": "OK", "variant": variant}
    times = _times(datas, test_lo, test_hi)
    out["times"] = times
    if train_rows < protocol["min_train_bars"] or len(times) < 8:
        out["status"] = "INSUFFICIENT_DATA"
        return out
    params, cand, model, evaluated = select_params(doc, datas, train_lo, train_hi, ledger, k, variant)
    if cand is None:
        out["status"] = "SEARCH_FAILED"
        return out
    thresholds = regime_thresholds(datas, train_hi)
    per, trades, flags = run_segment(cand, model, datas, test_lo, test_hi, thresholds)
    out.update(params=params, model=_model_summary(model), returns=portfolio(per, times), trades=trades,
               flags=flags)
    out["regimes"] = _regime_series(datas, times, thresholds)
    if all_candidates:
        cands = []
        for p, c, m in evaluated:
            if p == params:
                cands.append([p, out["returns"]])
                continue
            pp, _, _ = run_segment(c, m, datas, test_lo, test_hi, thresholds)
            cands.append([p, portfolio(pp, times)])
        out["candidates"] = cands
    if with_baselines and protocol["baselines"]:
        base = {}
        for d in datas:
            a, b = _index_range(d, test_lo, test_hi)
            if b - a < 2:
                continue
            for name, s in baselines(cand, d, a, b).items():
                base.setdefault(name, []).append(s)
        out["baselines"] = {name: portfolio(ss + [{}] * (len(datas) - len(ss)), times) for name, ss in base.items()}
    return out


def _model_summary(model):
    return {"thresholds": model["thresholds"], "forecast": model["forecast"], "rows": model["rows"],
            "train_hi_ms": model["train_hi_ms"]}


def _regime_series(datas, times, thresholds):
    """Majority regime label per portfolio bar (first symbol with the bar)."""
    out = []
    for t in times:
        label = "UNKNOWN"
        for d in datas:
            i = d.index.get(t)
            if i is not None:
                label = regime_label(d, i, thresholds)
                break
        out.append(label)
    return out


# ------------------------------------------------------------------ ablations

def ablation_variants(doc):
    """Each math link removed (condition dropped) or replaced by its parent."""
    from .series_composition import METHODS
    out = []
    entry = doc["entry"]
    if entry["mode"] == "threshold" and len(entry["conditions"]) > 1:
        for j, c in enumerate(entry["conditions"]):
            v = copy.deepcopy(doc)
            v["entry"]["conditions"].pop(j)
            used = {x["feature"] for x in v["entry"]["conditions"]} | _exit_feature_ids(doc)
            v["features"] = [f for f in v["features"] if f["id"] in used]
            v["search"] = [s for s in v["search"] if not s["path"].startswith("entry.conditions.")]
            out.append((f"drop_condition_{j}:{c['feature']}", v))
    if entry["mode"] == "event_tokens" and len(entry["tokens"]) > 1:
        for tok in entry["tokens"]:
            v = copy.deepcopy(doc)
            v["entry"]["tokens"] = [x for x in entry["tokens"] if x != tok]
            out.append((f"drop_token:{tok}", v))
    for f in doc["features"]:
        if f["id"] in _exit_feature_ids(doc):
            continue                    # exits at levels are not a math link of the entry
        if "chain" in f:
            out.extend(chain_ablations(doc, f))
            continue
        parents = [p for p in METHODS[f["method"]].parents if p in METHODS and p != "shape"]
        replaced = False
        for p in parents[:2]:
            v = copy.deepcopy(doc)
            for g in v["features"]:
                if g["id"] == f["id"]:
                    g["method"] = p
            out.append((f"replace:{f['method']}->{p}", v))
            replaced = True
        if not replaced and f["method"] != "momentum" and entry["mode"] != "event_tokens":
            v = copy.deepcopy(doc)
            for g in v["features"]:
                if g["id"] == f["id"]:
                    g["method"] = "momentum"
            out.append((f"replace:{f['method']}->momentum", v))
    seen, uniq = set(), []
    for name, v in out:
        if name not in seen:
            seen.add(name)
            uniq.append((name, v))
    return uniq[:MAX_ABLATIONS]


def _exit_feature_ids(doc):
    return {doc["exit"].get(k) for k in ("take_profit_feature", "stop_loss_feature")} - {None}


def chain_ablations(doc, f):
    """Each link of a registry chain removed (when the shorter chain still
    type-checks), then the simple baseline: the feature replaced by plain
    momentum. Variant names: ``drop_link:<fid>:<k>:<method>``,
    ``replace:<chain>->momentum``."""
    out = []
    steps = f["chain"]
    if len(steps) > 1:
        for k, step in enumerate(steps):
            v = copy.deepcopy(doc)
            for g in v["features"]:
                if g["id"] == f["id"]:
                    g["chain"] = steps[:k] + steps[k + 1:]
                    g.pop("chain_id", None)
            out.append((f"drop_link:{f['id']}:{k}:{step['method']}", v))
    v = copy.deepcopy(doc)
    for g in v["features"]:
        if g["id"] == f["id"]:
            g.clear()
            g.update({"id": f["id"], "method": "momentum", "window": 32})
    out.append((f"replace:{'>'.join(s['method'] for s in steps)}->momentum"[:120], v))
    return out


# ------------------------------------------------------------------ summary

def _concat(folds, key):
    out = []
    for f in folds:
        out += f.get(key) or []
    return out


def summarize(doc, protocol, meta, folds, ablation_folds, ledger_rows, step):
    bpy = YEAR_MS / step
    ok = [f for f in folds if f["status"] == "OK"]
    returns = _concat(ok, "returns")
    trades = [t for f in ok for t in f.get("trades", [])]
    metrics = segment_metrics(returns, trades, step)
    metrics["folds"] = len(folds)
    metrics["folds_evaluated"] = len(ok)
    metrics["profitable_folds"] = sum(1 for f in ok if math.fsum(t["net_pnl"] for t in f["trades"]) > 0)
    # Candidate matrix: each search configuration's OOS series across folds.
    keyed = [{canonical_bytes(p): s for p, s in (f.get("candidates") or [])} for f in ok]
    common = sorted(set.intersection(*[set(k) for k in keyed])) if keyed else []
    cand_series = [[x for k in keyed for x in k[key]] for key in common]
    search_attempts = sum(1 for r in ledger_rows if r["kind"] == "search")
    configs = len(search_candidates(doc))
    trials = meta["prior_attempts"] + configs
    sr_var = None
    if len(cand_series) >= 2:
        srs = [sharpe(s) for s in cand_series]
        sr_var = stats.pvariance(srs) if len(set(srs)) > 1 else None
    dsr = deflated_sharpe(returns, max(1, trials), sr_var)
    benchmark = [0.0] * len(returns)
    spa = spa_test(cand_series or [returns], benchmark, bootstrap=protocol["bootstrap"], seed=protocol["seed"])
    target = doc["sizing"]["target_annual_vol"] / math.sqrt(bpy)
    scaled, _ = risk_matched(returns, target)
    base_out = {}
    if protocol["baselines"] and ok and all("baselines" in f for f in ok):
        for name in ok[0]["baselines"]:
            b = _concat([{"x": f["baselines"].get(name, [])} for f in ok], "x")
            bs, _ = risk_matched(b, target) if name != "flat" else (b, 0)
            diff = [x - y for x, y in zip(scaled, bs)]
            base_out[name] = {"sharpe_annual": annualized_sharpe(b, bpy),
                              "risk_matched_excess_annual": (math.fsum(diff) / len(diff) * bpy) if diff else 0.0,
                              "risk_matched_sharpe_difference": annualized_sharpe(scaled, bpy) - annualized_sharpe(bs, bpy)}
    abl_out = []
    full_sr = annualized_sharpe(returns, bpy)
    for name, af in ablation_folds:
        aok = [f for f in af if f["status"] == "OK"]
        ar = _concat(aok, "returns")
        sr = annualized_sharpe(ar, bpy)
        a_net = math.fsum(t["net_pnl"] for f in aok for t in f.get("trades", []))
        row = {"variant": name, "folds_evaluated": len(aok), "sharpe_annual": sr,
               "trades": sum(len(f.get("trades", [])) for f in aok), "net_pnl": a_net,
               "marginal_sharpe_of_removed_link": full_sr - sr,
               "marginal_net_pnl_of_removed_link": metrics["net_pnl"] - a_net}
        # Contribution at matched risk: both series scaled ex post to the spec's
        # target volatility; the mean difference per bar, annualized. Only on the
        # bars both evaluated (same folds -> same bar times).
        # Same folds only (a fold the variant could not evaluate is left out of both).
        both = sorted({f["fold"] for f in ok} & {f["fold"] for f in aok})
        fr = _concat([f for f in ok if f["fold"] in both], "returns")
        vr = _concat([f for f in aok if f["fold"] in both], "returns")
        fl = _concat([f for f in ok if f["fold"] in both], "regimes")
        if both and len(fr) == len(vr) and fr:
            f_scaled, _ = risk_matched(fr, target)
            a_scaled, _ = risk_matched(vr, target)
            diff = [x - y for x, y in zip(f_scaled, a_scaled)]
            row["common_folds"] = both
            row["risk_matched_contribution_annual"] = math.fsum(diff) / len(diff) * bpy
            per = {}
            for d_, label in zip(diff, fl):
                g = per.setdefault(label, [0.0, 0])
                g[0] += d_
                g[1] += 1
            row["risk_matched_contribution_by_regime"] = {k: {"bars": n_, "annual": v_ / n_ * bpy}
                                                          for k, (v_, n_) in sorted(per.items())}
        else:
            row["risk_matched_contribution_annual"] = None
            row["risk_matched_contribution_by_regime"] = {}
        abl_out.append(row)
    regimes = {}
    for f in ok:
        for r, label in zip(f["returns"], f["regimes"]):
            g = regimes.setdefault(label, {"bars": 0, "trades": 0, "net_pnl": 0.0, "_r": []})
            g["bars"] += 1
            g["_r"].append(r)
        for t in f["trades"]:
            g = regimes.setdefault(t["regime"], {"bars": 0, "trades": 0, "net_pnl": 0.0, "_r": []})
            g["trades"] += 1
            g["net_pnl"] += t["net_pnl"]
    for g in regimes.values():
        rs = g.pop("_r")
        g["mean_return"] = math.fsum(rs) / len(rs) if rs else 0.0
        g["sharpe_annual"] = annualized_sharpe(rs, bpy) if len(rs) > 1 else 0.0
    flags = {}
    for f in ok:
        for k, v in (f.get("flags") or {}).items():
            flags[k] = flags.get(k, 0) + v
    reasons = []
    insufficient = len(ok) < max(2, protocol["folds"] // 2 + 1) or metrics["trades"] < protocol["min_trades"]
    if insufficient:
        verdict = "INSUFFICIENT_DATA"
        if metrics["trades"] < protocol["min_trades"]:
            reasons.append(f"OOS trades {metrics['trades']} < {protocol['min_trades']}")
        if len(ok) < max(2, protocol["folds"] // 2 + 1):
            reasons.append(f"evaluated folds {len(ok)} of {protocol['folds']}")
    else:
        if not metrics["net_pnl"] > 0:
            reasons.append("OOS net PnL after costs <= 0")
        if not metrics["sharpe"] > 0:
            reasons.append("OOS Sharpe <= 0")
        if dsr["deflated_sharpe_ratio"] < protocol["dsr_threshold"]:
            reasons.append(f"DSR {dsr['deflated_sharpe_ratio']:.3f} < {protocol['dsr_threshold']}")
        if spa["spa_p_value"] > protocol["spa_alpha"]:
            reasons.append(f"SPA p {spa['spa_p_value']:.3f} > {protocol['spa_alpha']}")
        for name in ("buy_and_hold_vol", "trend_ma_vol"):
            if name in base_out and not base_out[name]["risk_matched_excess_annual"] > 0:
                reasons.append(f"not better than {name} at matched risk")
        if metrics["profitable_folds"] * 2 < len(ok):
            reasons.append("fewer than half of the folds are profitable")
        verdict = "REJECTED" if reasons else "OOS_RESEARCH_CANDIDATE"
    fold_view = [{k: f.get(k) for k in ("fold", "train", "test", "train_rows", "status", "params", "model")}
                 | ({"metrics": segment_metrics(f["returns"], f["trades"], step)} if f["status"] == "OK" else {})
                 for f in folds]
    exits = exit_summary(trades)
    exits["skipped"] = {TP_BELOW_MIN_NET: flags.get("skipped_" + TP_BELOW_MIN_NET, 0)}
    exits["tp_lifted_to_min_net"] = flags.get("tp_lifted_to_min_net", 0)
    return {"verdict": verdict, "reasons": reasons, "oos": metrics, "dsr": dsr, "spa": spa, "exits": exits,
            "baselines": base_out, "ablations": abl_out, "regimes": regimes, "folds": fold_view,
            "execution_assumptions": flags,
            "attempts": {"this_run": len(ledger_rows), "search_attempts": search_attempts,
                         "configurations": configs, "prior": meta["prior_attempts"], "trials_for_dsr": trials},
            "trades_sample": [_trade_view(t) for t in trades[:200]],
            "learning_samples": [_trade_view(t) for t in trades]}


def _trade_view(t):
    return {k: (round(v, 10) if isinstance(v, float) else v) for k, v in t.items()}


# ------------------------------------------------------------------ entry points

def run_protocol(request):
    """Run the whole protocol (or one fold when ``protocol.fold_index`` is set)."""
    started = time.process_time()
    wall = time.monotonic()
    spec, doc, protocol, datas, meta = load_request(request)
    step = meta["step"]
    ledger = Ledger()
    identity = {"spec_sha256": spec.spec_sha256, "lineage_sha256": spec.lineage_sha256,
                "protocol_version": PROTOCOL_VERSION, "protocol": protocol,
                "window": {k: meta[k] for k in ("start_ms", "end_ms", "holdout_start_ms")},
                "symbols": [d.symbol for d in datas], "cost_model": doc["cost_model"],
                "cost_model_sha256": sha256_of(doc["cost_model"]),
                "data_sha256": sha256_of([[d.symbol, d.t, d.c] for d in datas]),
                # The bars this run actually saw (a bounded window; the whole
                # history is evaluated by full_history.evaluate_full_history).
                "evaluated_bars": {d.symbol: {"first_bar_ms": d.t[0] if d.t else None,
                                              "last_bar_ms": d.t[-1] if d.t else None, "bars": len(d.t)}
                                   for d in datas}}
    result = {"schema": RESULT_SCHEMA, **identity, "spec": doc, **AUTHORITY}
    coverage = data_coverage(doc, datas)
    if coverage:
        result["data_coverage"] = coverage
        result["auxiliary_data_sha256"] = sha256_of([[d.symbol, [[r["t"], r.get("mid")] for r in book_feature_rows(d)],
                                                      len(d.footprint or [])] for d in datas])
    fold_ids = [protocol["fold_index"]] if protocol["fold_index"] else list(range(1, protocol["folds"] + 1))
    folds = [run_fold(doc, protocol, datas, meta, k, ledger) for k in fold_ids]
    ablation_folds = []
    if protocol["ablations"]:
        # Variants are evaluated on the SAME folds: the full spec's embargo.
        vprotocol = dict(protocol, embargo_bars=embargo_ms(doc, protocol, step) // step)
        for name, variant in ablation_variants(doc):
            try:
                vdoc = normalize_spec(variant).document()
            except SpecError:
                continue
            ablation_folds.append((name, [run_fold(vdoc, vprotocol, datas, meta, k, ledger, variant=name,
                                                   all_candidates=False, with_baselines=False)
                                          for k in fold_ids]))
    evaluations = sum(1 for r in ledger.rows) + sum(1 for f in folds if f["status"] == "OK")
    if protocol["fold_index"]:
        result.update(partial=True, fold_index=protocol["fold_index"], fold=_fold_payload(folds[0]),
                      ablation_folds=[[name, _fold_payload(af[0])] for name, af in ablation_folds],
                      attempt_ledger=ledger.rows, holdout={"state": "SEALED", "start_ms": meta["holdout_start_ms"]})
    else:
        result.update(summarize(doc, protocol, meta, folds, ablation_folds, ledger.rows, step))
        result["attempt_ledger"] = ledger.rows
        result["final_model"] = final_model(doc, protocol, datas, meta, ledger)
        if meta["reveal"]:
            result["holdout"] = evaluate_holdout(doc, protocol, datas, meta, result)
            if result["verdict"] == "OOS_RESEARCH_CANDIDATE" and result["holdout"]["passed"]:
                result["verdict"] = "HOLDOUT_PASSED"
        else:
            result["holdout"] = {"state": "SEALED", "start_ms": meta["holdout_start_ms"]}
        result["dev_verdict"] = result["verdict"] if result["verdict"] != "HOLDOUT_PASSED" else "OOS_RESEARCH_CANDIDATE"
    cpu = time.process_time() - started
    result["compute"] = {"cpu_seconds": round(cpu, 6), "wall_seconds": round(time.monotonic() - wall, 6),
                         "evaluations": evaluations,
                         "cpu_seconds_per_evaluation": round(cpu / evaluations, 6) if evaluations else None,
                         "bars": sum(len(d) for d in datas)}
    return result


def _fold_payload(f):
    keep = ("fold", "train", "test", "train_rows", "status", "params", "model", "times", "returns", "trades",
            "flags", "regimes", "candidates", "baselines", "variant")
    return {k: f[k] for k in keep if k in f}


def summarize_folds(fold_results, *, prior_attempts=0):
    """Aggregate fold-job results (same spec, protocol, window) into one summary."""
    if not fold_results:
        raise ProtocolError("NO_FOLDS")
    first = fold_results[0]
    for r in fold_results:
        for key in ("spec_sha256", "window", "symbols", "cost_model_sha256", "data_sha256"):
            if r.get(key) != first.get(key):
                raise ProtocolError("FOLD_MISMATCH", key)
        if dict(r.get("protocol") or {}, fold_index=None) != dict(first.get("protocol") or {}, fold_index=None):
            raise ProtocolError("FOLD_MISMATCH", "protocol")
        if not r.get("partial") or type(r.get("fold_index")) is not int:
            raise ProtocolError("NOT_A_FOLD_RESULT")
    if len({r["fold_index"] for r in fold_results}) != len(fold_results):
        raise ProtocolError("DUPLICATE_FOLD")
    doc = normalize_spec(first["spec"]).document()
    protocol = dict(first["protocol"], fold_index=None)
    step = TIMEFRAME_MS[doc["data"]["timeframe"]]
    meta = dict(first["window"], step=step, prior_attempts=prior_attempts)
    ordered = sorted(fold_results, key=lambda r: r["fold_index"])
    folds = [r["fold"] for r in ordered]
    names = [n for n, _ in first.get("ablation_folds") or []]
    ablation = [(n, [dict(af) for r in ordered for nn, af in r.get("ablation_folds") or [] if nn == n]) for n in names]
    ledger = [row for r in ordered for row in r.get("attempt_ledger") or []]
    out = summarize(doc, protocol, meta, folds, ablation, ledger, step)
    cpu = math.fsum(float(r.get("compute", {}).get("cpu_seconds") or 0) for r in ordered)
    ev = sum(int(r.get("compute", {}).get("evaluations") or 0) for r in ordered)
    out.update({"schema": RESULT_SCHEMA, "spec_sha256": first["spec_sha256"], "lineage_sha256": first["lineage_sha256"],
                "protocol_version": PROTOCOL_VERSION, "symbols": first["symbols"], "window": first["window"],
                "holdout": {"state": "SEALED", "start_ms": first["window"]["holdout_start_ms"]},
                "dev_verdict": out["verdict"], "compute": {"cpu_seconds": cpu, "evaluations": ev,
                                                           "cpu_seconds_per_evaluation": cpu / ev if ev else None},
                **AUTHORITY})
    return out


def final_model(doc, protocol, datas, meta, ledger):
    """Parameters and model fitted on the whole development window (purged
    before the holdout): the frozen model for holdout and paper-forward."""
    step = meta["step"]
    train_hi = train_cutoff_ms(doc, protocol, step, meta["holdout_start_ms"])
    params, cand, model, _ = select_params(doc, datas, meta["start_ms"], train_hi, ledger, 0, "final")
    if cand is None:
        return None
    return {"params": params, "model": _model_summary(model), "fitted_through_ms": train_hi,
            "thresholds": regime_thresholds(datas, train_hi), "tuned_spec_sha256": sha256_of(cand)}


def evaluate_holdout(doc, protocol, datas, meta, result):
    fm = result.get("final_model")
    if fm is None:
        return {"state": "REVEALED", "start_ms": meta["holdout_start_ms"], "passed": False,
                "reasons": ["no final model"]}
    cand = apply_params(doc, fm["params"])
    model = dict(fm["model"])
    lo, hi = meta["holdout_start_ms"], meta["end_ms"] + meta["step"]
    per, trades, flags = run_segment(cand, model, datas, lo, hi, fm["thresholds"])
    times = _times(datas, lo, hi)
    returns = portfolio(per, times)
    metrics = segment_metrics(returns, trades, meta["step"])
    reasons = []
    if metrics["trades"] < protocol["min_holdout_trades"]:
        reasons.append(f"holdout trades {metrics['trades']} < {protocol['min_holdout_trades']}")
    if not metrics["net_pnl"] > 0:
        reasons.append("holdout net PnL after costs <= 0")
    if not metrics["sharpe"] > 0:
        reasons.append("holdout Sharpe <= 0")
    return {"state": "REVEALED", "start_ms": lo, "end_ms": meta["end_ms"], "metrics": metrics,
            "execution_assumptions": flags, "passed": not reasons, "reasons": reasons}


HOLDOUT_SAFE_KEYS = frozenset(("state", "start_ms"))


def planner_view(result):
    """The result a planner / LLM / search loop may see: no holdout numbers,
    no holdout pass/fail (the development verdict only)."""
    out = {k: v for k, v in result.items() if k not in ("holdout", "verdict")}
    hold = result.get("holdout") or {}
    out["holdout"] = {k: hold[k] for k in HOLDOUT_SAFE_KEYS if k in hold}
    out["verdict"] = result.get("dev_verdict", result.get("verdict"))
    return out


def live_decision(spec, frozen, bars, position=None, peer=None, now_ms=None):
    """Paper-forward decision on newly closed bars with a FROZEN spec/model.

    ``bars``: [[t, o, h, l, c, v], ...] closed bars (oldest first) of the
    spec's timeframe; ``position``: None or {"dir": +-1, "entry_t": ms}.
    Returns {"action": "ENTER"|"EXIT"|"HOLD"|"NONE", "dir", "bar_t", ...}.
    """
    from ..market_store import Candle
    sp = normalize_spec(spec)
    doc = apply_params(sp.document(), frozen.get("params") or {})
    step = TIMEFRAME_MS[doc["data"]["timeframe"]]
    candles = [Candle("X", doc["data"]["timeframe"], int(b[0]), float(b[1]), float(b[2]), float(b[3]),
                      float(b[4]), float(b[5] if len(b) > 5 else 0)) for b in bars]
    if not candles:
        return {"action": "NONE", "reason": "no bars"}
    d = SymbolData("X", candles, step)
    d.peer = peer
    d.features = compute_features(d, peer, doc["features"]) if doc["features"] else {}
    d.vol = _rolling_std(d.r, doc["sizing"]["vol_lookback_bars"])
    d.trend = _rolling_sum(d.r, 32)
    i = len(d) - 1
    th = frozen.get("thresholds")
    regime = regime_label(d, i, tuple(th) if th else None)
    sig = signal(doc, frozen["model"], d, i, regime, max(15_000, step))
    out = {"bar_t": d.t[i], "signal": sig, "regime": regime, "spec_sha256": sp.spec_sha256, **AUTHORITY}
    if position:
        held = sum(1 for t in d.t if t >= position["entry_t"])
        if held >= doc["exit"]["max_holding_bars"]:
            return dict(out, action="EXIT", reason="TIME")
        if doc["exit"]["exit_on_signal_flip"] and sig == -position["dir"]:
            return dict(out, action="EXIT", reason="SIGNAL_FLIP")
        return dict(out, action="HOLD")
    if sig == 0:
        return dict(out, action="NONE")
    v = d.vol[i]
    sz = doc["sizing"]
    target_bar = sz["target_annual_vol"] / math.sqrt(YEAR_MS / step) * 1e4
    lev = (sz["max_leverage"] if not v else min(sz["max_leverage"], target_bar / v)) if sz["mode"] == "vol_target" \
        else min(sz["fraction"], sz["max_leverage"])
    ex = doc["exit"]
    return dict(out, action="ENTER", dir=sig, leverage=lev, take_profit_bps=ex["take_profit_bps"],
                stop_loss_bps=ex["stop_loss_bps"], reference_close=d.c[i])


def result_digest(result):
    return sha256_of(result)
