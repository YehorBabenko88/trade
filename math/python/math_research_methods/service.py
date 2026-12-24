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


def methods_evaluate(request):
    allowed = {"schema", "history", "peer_history", "book", "chain", "timeframe", "as_of_ms", "points",
               "max_bars", "mapping"}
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
                          request.get("book"), max_bars)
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
