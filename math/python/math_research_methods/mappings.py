"""Feature -> forecast mappings, fitted on training rows only.

Every mapping returns a model (plain JSON-safe dict) or None when the training
feature is degenerate, and predicts a next-bar return in bps. ``linear`` is
identical to the original ``series_composition`` mapping.
"""
from __future__ import annotations

import bisect
import math
import statistics as stats
from dataclasses import dataclass

from ._num import corr, mean


@dataclass(frozen=True)
class Mapping:
    name: str
    version: str
    fit: object
    predict: object
    description: str


def _clean(x, y):
    pairs = [(a, b) for a, b in zip(x, y) if a is not None and b is not None]
    return [a for a, _ in pairs], [b for _, b in pairs]


def fit_linear(x, y):
    x, y = _clean(x, y)
    if len(x) < 3:
        return None
    center = stats.fmean(x)
    scale = stats.pstdev(x)
    if scale < 1e-12:
        return None
    model = stats.linear_regression([(v - center) / scale for v in x], y)
    return {"center": center, "scale": scale, "slope": model.slope, "intercept": model.intercept,
            "baseline_mean": stats.fmean(y)}


def predict_linear(model, value):
    return model["intercept"] + model["slope"] * (value - model["center"]) / model["scale"]


def _quantile(sorted_x, q):
    pos = q * (len(sorted_x) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_x) - 1)
    return sorted_x[lo] + (sorted_x[hi] - sorted_x[lo]) * (pos - lo)


def fit_rank_threshold(x, y, q=0.2):
    """Bottom/top training quantiles of the feature -> mean training target
    in that bucket; abstain (0) in between."""
    x, y = _clean(x, y)
    if len(x) < 10:
        return None
    s = sorted(x)
    lo, hi = _quantile(s, q), _quantile(s, 1 - q)
    if not hi > lo:
        return None
    low = [b for a, b in zip(x, y) if a <= lo]
    high = [b for a, b in zip(x, y) if a >= hi]
    if not low or not high:
        return None
    return {"mapping": "rank_threshold", "q": q, "lo": lo, "hi": hi, "low_mean": mean(low),
            "high_mean": mean(high), "baseline_mean": mean(y)}


def predict_rank_threshold(model, value):
    if value <= model["lo"]:
        return model["low_mean"]
    if value >= model["hi"]:
        return model["high_mean"]
    return 0.0


def fit_logistic(x, y, l2=1e-3, iterations=50):
    """P(next return > 0) by Newton-IRLS on the standardised feature; the
    forecast is (2p - 1) x mean |training return| (bps)."""
    x, y = _clean(x, y)
    if len(x) < 10:
        return None
    center = mean(x)
    scale = stats.pstdev(x)
    labels = [1.0 if v > 0 else 0.0 for v in y]
    if scale < 1e-12 or not 0 < sum(labels) < len(labels):
        return None
    z = [(v - center) / scale for v in x]
    w0 = w1 = 0.0
    for _ in range(iterations):
        g0 = g1 = h00 = h01 = h11 = 0.0
        for zi, li in zip(z, labels):
            u = w0 + w1 * zi
            p = 1 / (1 + math.exp(-u)) if u > -700 else 0.0
            r = p - li
            s = max(p * (1 - p), 1e-12)
            g0 += r
            g1 += r * zi
            h00 += s
            h01 += s * zi
            h11 += s * zi * zi
        g1 += l2 * w1
        h11 += l2
        det = h00 * h11 - h01 * h01
        if abs(det) < 1e-18:
            break
        d0 = (h11 * g0 - h01 * g1) / det
        d1 = (h00 * g1 - h01 * g0) / det
        w0 -= d0
        w1 -= d1
        w0 = max(-30.0, min(30.0, w0))
        w1 = max(-30.0, min(30.0, w1))
        if abs(d0) + abs(d1) < 1e-10:
            break
    return {"mapping": "logistic", "center": center, "scale": scale, "w0": w0, "w1": w1,
            "abs_mean": mean([abs(v) for v in y]), "baseline_mean": mean(y)}


def probability_logistic(model, value):
    u = model["w0"] + model["w1"] * (value - model["center"]) / model["scale"]
    return 1 / (1 + math.exp(-u)) if u > -700 else 0.0


def predict_logistic(model, value):
    return (2 * probability_logistic(model, value) - 1) * model["abs_mean"]


def pava(values, weights):
    """Pool-adjacent-violators: the non-decreasing least-squares fit."""
    blocks = []   # [value, weight, count]
    for v, w in zip(values, weights):
        blocks.append([v, w, 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            v2, w2, c2 = blocks.pop()
            v1, w1, c1 = blocks.pop()
            blocks.append([(v1 * w1 + v2 * w2) / (w1 + w2), w1 + w2, c1 + c2])
    out = []
    for v, _, c in blocks:
        out.extend([v] * c)
    return out


def fit_isotonic(x, y, max_knots=64):
    """Monotone (direction = sign of the training correlation) step function."""
    x, y = _clean(x, y)
    if len(x) < 10:
        return None
    c = corr(x, y)
    if c is None:
        return None
    sign = 1.0 if c >= 0 else -1.0
    order = sorted(range(len(x)), key=lambda i: (x[i], i))
    xs = [x[i] for i in order]
    fitted = pava([sign * y[i] for i in order], [1.0] * len(order))
    fitted = [sign * v for v in fitted]
    # Compress to at most max_knots (x, value) steps, keyed by the right edge.
    step = max(1, len(xs) // max_knots)
    knots = [[xs[i], fitted[i]] for i in range(step - 1, len(xs), step)]
    if knots[-1][0] != xs[-1]:
        knots.append([xs[-1], fitted[-1]])
    if len({round(v, 12) for _, v in knots}) < 2:
        return None
    return {"mapping": "isotonic", "direction": sign, "knots": knots, "baseline_mean": mean(y)}


def predict_isotonic(model, value):
    keys = [k for k, _ in model["knots"]]
    i = bisect.bisect_left(keys, value)
    return model["knots"][min(i, len(keys) - 1)][1]


MAPPINGS = {
    "linear": Mapping("linear", "1.0.0", fit_linear, predict_linear,
                      "OLS of the target on the standardised feature (original composition mapping)."),
    "rank_threshold": Mapping("rank_threshold", "1.0.0", fit_rank_threshold, predict_rank_threshold,
                              "Training-quantile buckets (20%/80%) with the bucket's mean target; abstain between."),
    "logistic": Mapping("logistic", "1.0.0", fit_logistic, predict_logistic,
                        "Logistic regression of the direction; forecast (2p-1) x mean |return|."),
    "isotonic": Mapping("isotonic", "1.0.0", fit_isotonic, predict_isotonic,
                        "Monotone isotonic regression (PAVA), direction from the training correlation."),
}


def get(name):
    if name not in MAPPINGS:
        raise ValueError("UNKNOWN_MAPPING")
    return MAPPINGS[name]


def predict(model, value):
    """Dispatch on the model's kind (models without "mapping" are linear)."""
    return get(model.get("mapping", "linear")).predict(model, value)
