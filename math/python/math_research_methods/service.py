"""Math service handlers for the method registry (bounded, JSON in/out).

  GET  /math/v1/methods            registry: types, versions, qualification digests
  POST /math/v1/methods/chains     math.methods.chains.v1   -> valid chains under a budget
  POST /math/v1/methods/evaluate   math.methods.evaluate.v1 -> one chain on a history as of t
"""
from __future__ import annotations

import math

from . import mappings
from . import typesys as T
from .inputs import build_sources
from .registry import default_registry

CHAINS = "math.methods.chains.v1"
EVALUATE = "math.methods.evaluate.v1"
LABELS = {"execution_authority": False, "trading_authorized": False, "label": "RESEARCH_DIAGNOSTIC"}


def methods_list(_request=None):
    return {**default_registry().describe(), **LABELS}


def methods_chains(request):
    if (type(request) is not dict or request.get("schema") != CHAINS
            or not set(request) <= {"schema", "sources", "max_depth", "budget", "families", "end_types"}):
        raise ValueError("CHAINS_SCHEMA")
    sources = request.get("sources", [T.PRICE_SERIES, T.RETURN_SERIES, T.OHLC_SERIES, T.VOLUME_SERIES])
    if (type(sources) is not list or not 1 <= len(sources) <= len(T.SOURCE_TYPES)
            or any(s not in T.SOURCE_TYPES for s in sources) or len(set(sources)) != len(sources)):
        raise ValueError("CHAINS_SOURCES")
    depth = request.get("max_depth", 2)
    budget = request.get("budget", 500)
    if type(depth) is not int or not 1 <= depth <= 3:
        raise ValueError("CHAINS_DEPTH")
    if type(budget) is not int or not 0 <= budget <= 5000:
        raise ValueError("CHAINS_BUDGET")
    families = request.get("families")
    if families is not None and (type(families) is not list or len(families) > 32
                                 or any(type(f) is not str or not 1 <= len(f) <= 64 for f in families)):
        raise ValueError("CHAINS_FAMILIES")
    end_types = request.get("end_types", [T.SCALAR_FEATURE])
    if type(end_types) is not list or not end_types or any(t not in T.DERIVED_TYPES for t in end_types):
        raise ValueError("CHAINS_END_TYPES")
    out = default_registry().enumerate_chains({s: T.SOURCE_UNITS[s] for s in sources}, depth, budget,
                                              tuple(end_types), families, max_nodes=500_000)
    return {"schema": CHAINS + ".result", **out, **LABELS}


def _clean(v):
    if v is None or type(v) is str:
        return v
    return v if math.isfinite(v) else None


def _extra_sources(request):
    """Optional per-minute book features, stored levels and footprint rows."""
    return {k: request.get(k) for k in ("book_features", "levels", "footprint")}


def methods_evaluate(request):
    allowed = {"schema", "history", "peer_history", "book", "chain", "timeframe", "as_of_ms", "points",
               "max_bars", "mapping", "book_features", "levels", "footprint"}
    if type(request) is not dict or request.get("schema") != EVALUATE or not set(request) <= allowed:
        raise ValueError("EVALUATE_SCHEMA")
    history = request.get("history")
    if type(history) is not dict or type(history.get("candles_1m")) is not list or len(history["candles_1m"]) > 20160:
        raise ValueError("EVALUATE_HISTORY")
    peer = request.get("peer_history")
    if peer is not None and (type(peer) is not dict or type(peer.get("candles_1m")) is not list
                             or len(peer["candles_1m"]) > 20160):
        raise ValueError("EVALUATE_PEER")
    points = request.get("points", 64)
    if type(points) is not int or not 1 <= points <= 512:
        raise ValueError("EVALUATE_POINTS")
    max_bars = request.get("max_bars", 1024)
    if type(max_bars) is not int or not 16 <= max_bars <= 2048:
        raise ValueError("EVALUATE_MAX_BARS")
    built = build_sources(history, request.get("timeframe", "1m"), request.get("as_of_ms"), peer,
                          request.get("book"), max_bars, **_extra_sources(request))
    registry = default_registry()
    plan, values = registry.evaluate(request.get("chain"), built["sources"], points)
    n = len(values)
    step = built["step_ms"]
    rows = [{"known_at_ms": built["times"][i] + step, "value": _clean(values[i])} for i in range(max(0, n - points), n)]
    digests = {b.method: registry.qualification(b.method).digest for b in plan.steps}
    out = {"schema": EVALUATE + ".result", "symbol": built["symbol"], "timeframe": built["timeframe"],
           "as_of_ms": built["as_of_ms"], "bars": n, "plan": plan.describe(), "qualification_digests": digests,
           "values": rows, "value_at_as_of": rows[-1]["value"] if rows else None, **LABELS}
    mapping = request.get("mapping")
    if mapping is not None:
        out["mapping_check"] = _mapping_check(mapping, values, built["sources"][T.RETURN_SERIES][1], points)
    return out


def _mapping_check(name, values, returns, points):
    """Chronological 60/40 split of the evaluated points: fit on the first part
    only, report test error against the training mean. A screen, not a test."""
    m = mappings.get(name)
    n = len(values)
    idx = [i for i in range(max(0, n - points), n - 1) if values[i] is not None and returns[i + 1] is not None]
    if len(idx) < 30:
        return {"status": "INSUFFICIENT_DATA", "rows": len(idx)}
    cut = int(len(idx) * 0.6)
    train, test = idx[:cut], idx[cut + 1:]
    model = m.fit([values[i] for i in train], [returns[i + 1] for i in train])
    if model is None:
        return {"status": "NO_MODEL", "rows": len(idx)}
    pred = [m.predict(model, values[i]) for i in test]
    ys = [returns[i + 1] for i in test]
    base = model["baseline_mean"]
    return {"status": "SCREENED", "mapping": name, "train_rows": len(train), "test_rows": len(test),
            "test_mse": sum((p - y) ** 2 for p, y in zip(pred, ys)) / len(ys),
            "test_baseline_mse": sum((base - y) ** 2 for y in ys) / len(ys), "model": model}


CONTRIBUTION = "math.methods.contribution.v1"
LEAKAGE_IC = 0.6          # |corr(feature_i, return_{i+1})| above this is implausible for market data


def _corr(xs, ys):
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None and math.isfinite(x)]
    if len(pairs) < 10:
        return None
    mx = sum(x for x, _ in pairs) / len(pairs)
    my = sum(y for _, y in pairs) / len(pairs)
    sxx = sum((x - mx) ** 2 for x, _ in pairs)
    syy = sum((y - my) ** 2 for _, y in pairs)
    if sxx <= 0 or syy <= 0:
        return None
    return sum((x - mx) * (y - my) for x, y in pairs) / math.sqrt(sxx * syy)


def methods_contribution(request):
    """Screen of one chain before a campaign (bounded, train-only mappings).

    ``incremental_contribution`` of every link on walk-forward folds of the
    history, plus the simple baseline (``composition.momentum``) scored on the
    same common support, plus a leakage canary: the in-sample correlation of
    the feature with the NEXT bar's return. A screen, not a significance test.
    """
    from .contribution import incremental_contribution, next_returns, walk_forward_folds
    allowed = {"schema", "history", "peer_history", "book", "chain", "timeframe", "as_of_ms", "max_bars",
               "folds", "mapping", "cost_bps", "leakage_ic", "book_features", "levels", "footprint"}
    if type(request) is not dict or request.get("schema") != CONTRIBUTION or not set(request) <= allowed:
        raise ValueError("CONTRIBUTION_SCHEMA")
    history = request.get("history")
    if type(history) is not dict or type(history.get("candles_1m")) is not list or len(history["candles_1m"]) > 200_000:
        raise ValueError("CONTRIBUTION_HISTORY")
    folds = request.get("folds", 4)
    max_bars = request.get("max_bars", 2048)
    cost = request.get("cost_bps", 0.0)
    if type(folds) is not int or not 2 <= folds <= 8 or type(max_bars) is not int or not 256 <= max_bars <= 4096:
        raise ValueError("CONTRIBUTION_BOUNDS")
    if type(cost) not in (int, float) or not 0 <= cost <= 100:
        raise ValueError("CONTRIBUTION_COST")
    leak = request.get("leakage_ic", LEAKAGE_IC)
    if type(leak) not in (int, float) or not 0 < leak <= 1:
        raise ValueError("CONTRIBUTION_LEAKAGE_IC")
    mapping = request.get("mapping", "linear")
    mappings.get(mapping)
    built = build_sources(history, request.get("timeframe", "1m"), request.get("as_of_ms"),
                          request.get("peer_history"), request.get("book"), max_bars, **_extra_sources(request))
    registry = default_registry()
    sources = built["sources"]
    targets = next_returns(sources)
    n = len(targets)
    split = walk_forward_folds(n, folds, min_train=min(256, n // 3))
    report = incremental_contribution(registry, request.get("chain"), sources, targets, split, mapping, float(cost))
    out = {"schema": CONTRIBUTION + ".result", "symbol": built["symbol"], "timeframe": built["timeframe"],
           "bars": n, "folds": folds, "report": report, **LABELS}
    if report.get("status") != "OK":
        out["status"] = report.get("status")
        return out
    _, full = registry.evaluate(report["variants"]["full"]["chain"], sources)
    out["leakage_ic_next"] = _corr(full, targets)
    out["leakage_ic_threshold"] = float(leak)
    out["leakage_suspect"] = out["leakage_ic_next"] is not None and abs(out["leakage_ic_next"]) > leak

    def mean_gain(name):
        ds = [d for d in report["variants"][name].get("contribution_vs_full") or [] if d]
        if not ds:
            return None
        return {"return_gain_by_link_bps": sum(d["return_gain_by_link_bps"] for d in ds) / len(ds),
                "mse_reduction_by_link": sum(d["mse_reduction_by_link"] for d in ds) / len(ds), "folds": len(ds)}
    links = {name: mean_gain(name) for name in report["variants"]
             if name != "full" and report["variants"][name].get("status") == "EVALUATED"}
    # Simple baseline on the same rows: momentum of the returns.
    base = incremental_contribution(registry, [{"method": "composition.momentum"}], sources, targets, split,
                                    mapping, float(cost))
    full_scores = [f for f in report["variants"]["full"]["folds"] if f.get("status") == "SCORED"]
    base_scores = [f for f in (base.get("variants", {}).get("full", {}).get("folds") or [])
                   if f.get("status") == "SCORED"]

    def avg(rows, key):
        return sum(r[key] for r in rows) / len(rows) if rows else None
    out.update(status="OK", links=links,
               full={"mean_signed_return_after_cost_bps": avg(full_scores, "mean_signed_return_after_cost_bps"),
                     "skill": avg(full_scores, "skill"), "folds": len(full_scores)},
               simple_baseline={"chain": "composition.momentum",
                                "mean_signed_return_after_cost_bps": avg(base_scores, "mean_signed_return_after_cost_bps"),
                                "skill": avg(base_scores, "skill"), "folds": len(base_scores)})
    return out
