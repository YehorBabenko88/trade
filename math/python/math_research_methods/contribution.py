"""Incremental contribution of each chain link, measured on the same folds.

For a chain ``A > B > C`` the variants are the full chain, every chain with
one link removed (when it still type-checks) and every proper prefix that ends
in a numeric feature. Each variant's feature is mapped to the next-bar return
with a mapping fitted on the fold's training rows only, and scored on the
fold's test rows. All variants are scored on the *common support*: rows where
every variant has a value, so a longer warm-up cannot change the sample.

This is a measurement helper for the experiment protocol. It is not a test of
significance and carries no trading authority.
"""
from __future__ import annotations

import math

from . import mappings
from .engine import normalise_chain


def next_returns(sources_typed):
    """Target for bar i: the return of bar i + 1 (bps), None if unknown."""
    _, rets = sources_typed["ReturnSeries"]
    return list(rets[1:]) + [None]


def walk_forward_folds(n, folds=4, min_train=64, embargo=1):
    """Expanding-window folds: (train indices, test indices); train ends
    ``embargo`` bars before the test block (the target of i is bar i + 1)."""
    if folds < 1 or n - min_train < folds:
        raise ValueError("FOLDS")
    size = (n - min_train) // folds
    out = []
    for k in range(folds):
        start = min_train + k * size
        stop = n if k == folds - 1 else start + size
        out.append((list(range(0, max(0, start - embargo))), list(range(start, stop))))
    return out


def _score(feature, targets, train, test, mapping, cost_bps):
    m = mappings.get(mapping)
    model = m.fit([feature[i] for i in train], [targets[i] for i in train])
    if model is None:
        return {"status": "NO_MODEL", "samples": len(test)}
    pred = [m.predict(model, feature[i]) for i in test]
    ys = [targets[i] for i in test]
    base = model.get("baseline_mean", 0.0)
    mse = sum((p - y) ** 2 for p, y in zip(pred, ys)) / len(ys)
    base_mse = sum((base - y) ** 2 for y in ys) / len(ys)
    traded = [(1 if p > 0 else -1) * y - cost_bps for p, y in zip(pred, ys) if p != 0]
    return {"status": "SCORED", "samples": len(ys), "mse": mse, "baseline_mse": base_mse,
            "skill": 1 - mse / base_mse if base_mse > 0 else 0.0,
            "trades": len(traded), "mean_signed_return_after_cost_bps": sum(traded) / len(traded) if traded else 0.0}


def incremental_contribution(registry, chain, sources_typed, targets, folds, mapping="linear", cost_bps=0.0,
                             max_lag=16):
    steps = normalise_chain(chain)
    variants = [("full", steps)]
    for k in range(len(steps)):
        if len(steps) > 1:
            variants.append((f"without:{k}:{steps[k]['method']}", steps[:k] + steps[k + 1:]))
    for k in range(len(steps) - 1):
        variants.append((f"prefix:{k}", steps[:k + 1]))
    features = {}
    report = {}
    for name, variant in variants:
        try:
            plan, values = registry.evaluate(variant, sources_typed, max_lag=max_lag)
        except ValueError as exc:
            report[name] = {"status": "NOT_TYPECHECKABLE", "reason": str(exc)[:160], "chain": variant}
            continue
        if plan.output_unit == "label":
            report[name] = {"status": "NOT_NUMERIC", "chain": variant}
            continue
        features[name] = values
        report[name] = {"status": "EVALUATED", "chain_id": plan.chain_id, "chain": variant}
    if "full" not in features:
        return {"status": "FULL_CHAIN_NOT_EVALUATED", "variants": report}
    n = len(targets)
    common = [i for i in range(n) if targets[i] is not None
              and all(v[i] is not None and math.isfinite(v[i]) for v in features.values())]
    support = set(common)
    for name, values in features.items():
        fold_scores = []
        for train, test in folds:
            tr = [i for i in train if i in support]
            te = [i for i in test if i in support]
            if len(tr) < 10 or not te:
                fold_scores.append({"status": "TOO_FEW_ROWS", "train": len(tr), "test": len(te)})
            else:
                fold_scores.append(_score(values, targets, tr, te, mapping, cost_bps))
        report[name]["folds"] = fold_scores
    full = report["full"]["folds"]
    for name in features:
        if name == "full":
            continue
        deltas = []
        for a, b in zip(full, report[name]["folds"]):
            if a.get("status") == "SCORED" and b.get("status") == "SCORED":
                deltas.append({"mse_reduction_by_link": b["mse"] - a["mse"],
                               "return_gain_by_link_bps": a["mean_signed_return_after_cost_bps"]
                               - b["mean_signed_return_after_cost_bps"]})
            else:
                deltas.append(None)
        report[name]["contribution_vs_full"] = deltas
    return {"status": "OK", "mapping": mapping, "cost_bps": cost_bps, "common_support_rows": len(common),
            "folds": len(folds), "variants": report,
            "interpretation": "positive mse_reduction_by_link / return_gain_by_link_bps: the removed links helped",
            "execution_authority": False}
