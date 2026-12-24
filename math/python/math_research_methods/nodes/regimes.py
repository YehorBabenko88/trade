"""Regime nodes: CUSUM, Bayesian online changepoint detection (Adams &
MacKay 2007), an offline changepoint detector applied to the prefix only,
and a volatility/trend regime label.

Offline detectors (binary segmentation here, or ``ruptures`` when installed)
look at a whole sample at once. They are wrapped by :func:`prefix_changepoints`:
at refit bar ``i`` the detector sees only ``x[i-window+1 .. i]`` and only
boundaries with at least ``confirm`` bars after them are cached. A boundary
that only data after ``i`` could reveal can therefore never be used at ``i``.
"""
from __future__ import annotations

import math

from .. import typesys as T
from .._num import finite, mean, sd, tail, var
from ..spec import MethodSpec, Output, Param, port

X = port("x", T.RETURN_SERIES, T.SCALAR_FEATURE, units=T.CONTINUOUS)
X_BPS = port("returns", T.RETURN_SERIES, units={"bps"})
LABEL = port("label", T.REGIME_LABEL, units={"label"})
PROV = {"module": "math_research_methods.nodes.regimes"}
REGIMES = ("calm_down", "calm_up", "volatile_down", "volatile_up")


# -- CUSUM ----------------------------------------------------------------------
def _cusum(inputs, p):
    """Page's two-sided CUSUM over the second half of the window, standardised
    by the first half (the reference). No reset: the value keeps growing while
    the shift persists, so it can be used as a feature."""
    xs = tail(inputs[0], p["window"])
    if xs is None:
        return None
    ref = xs[:p["window"] // 2]
    m, s = mean(ref), sd(ref)
    if not s > 1e-12:
        return 0.0
    hi = lo = 0.0
    k = p["k"]
    for x in xs[len(ref):]:
        z = (x - m) / s
        hi = max(0.0, hi + z - k)
        lo = max(0.0, lo - z - k)
    return finite(hi - lo)


# -- Bayesian online changepoint detection ---------------------------------------
def _t_logpdf(x, mu, kappa, alpha, beta):
    nu = 2 * alpha
    s2 = beta * (kappa + 1) / (alpha * kappa)
    return (math.lgamma((nu + 1) / 2) - math.lgamma(nu / 2) - 0.5 * math.log(nu * math.pi * s2)
            - (nu + 1) / 2 * math.log1p((x - mu) ** 2 / (nu * s2)))


def _nig_update(prm, x):
    mu, kappa, alpha, beta = prm
    return ((kappa * mu + x) / (kappa + 1), kappa + 1, alpha + 0.5, beta + kappa * (x - mu) ** 2 / (2 * (kappa + 1)))


def bocpd(xs, hazard=1 / 100, max_run=200, prior_bars=32):
    """Run-length posteriors for a Gaussian with unknown mean and variance.

    The prior's location and scale come from the first ``prior_bars`` values,
    which also form the initial run (run length ``prior_bars``), so the
    detector does not report a changepoint merely because it just started.
    Runs longer than ``max_run`` are merged into one bucket that keeps the
    oldest run's sufficient statistics (bounded memory). Returns, per index,
    ``(run_lengths, probabilities)`` or None."""
    n = len(xs)
    out = [None] * n
    head = [v for v in xs[:prior_bars] if v is not None]
    if len(head) < prior_bars or n <= prior_bars:
        return out
    prior = (mean(head), 1.0, 1.0, max(var(head), 1e-12))
    first = prior
    for v in head:
        first = _nig_update(first, v)
    runs, params, probs = [prior_bars], [first], [1.0]
    lh, l1h = math.log(hazard), math.log1p(-hazard)
    for i in range(prior_bars, n):
        x = xs[i]
        if x is None:
            continue
        logp = [math.log(w) + _t_logpdf(x, *prm) if w > 0 else -math.inf for w, prm in zip(probs, params)]
        top = max(logp)
        cp = top + lh + math.log(math.fsum(math.exp(v - top) for v in logp))
        new = [cp] + [v + l1h for v in logp]
        top = max(new)
        weights = [math.exp(v - top) for v in new]
        runs = [0] + [r + 1 for r in runs]
        params = [prior] + [_nig_update(prm, x) for prm in params]
        while len(weights) > max_run:
            weights[-2] += weights.pop()
            params.pop(-2)
            runs.pop(-2)
        total = math.fsum(weights)
        probs = [w / total for w in weights]
        out[i] = (list(runs), list(probs))
    return out


def _bocpd_series(inputs, p):
    runs = bocpd(inputs[0], 1.0 / p["hazard_bars"], p["max_run"], p["prior_bars"])
    return [None if r is None else finite(min(1.0, math.fsum(w for k, w in zip(*r) if k < p["recent"])))
            for r in runs]


def _bocpd_at(inputs, p):
    return _bocpd_series(inputs, p)[-1] if inputs[0] else None


# -- offline detector on the prefix --------------------------------------------
def binary_segmentation(xs, min_size=8, penalty=3.0, max_cp=5):
    """Pure-Python binary segmentation with an L2 cost and a BIC-like penalty
    ``penalty * var * log(n)``. Returns sorted boundary indices (the first
    index of each new segment)."""
    n = len(xs)
    if n < 2 * min_size:
        return []
    pen = penalty * max(var(xs), 1e-18) * math.log(n)
    prefix = [0.0]
    prefix2 = [0.0]
    for v in xs:
        prefix.append(prefix[-1] + v)
        prefix2.append(prefix2[-1] + v * v)

    def cost(a, b):
        s = prefix[b] - prefix[a]
        return (prefix2[b] - prefix2[a]) - s * s / (b - a)
    segments = [(0, n)]
    found = []
    while len(found) < max_cp:
        best = None
        for a, b in segments:
            if b - a < 2 * min_size:
                continue
            whole = cost(a, b)
            for k in range(a + min_size, b - min_size + 1):
                gain = whole - cost(a, k) - cost(k, b)
                if best is None or gain > best[0]:
                    best = (gain, k, a, b)
        if best is None or best[0] <= pen:
            break
        _, k, a, b = best
        segments.remove((a, b))
        segments += [(a, k), (k, b)]
        found.append(k)
    return sorted(found)


def ruptures_detector(xs, min_size=8, penalty=3.0, max_cp=5):
    import numpy as np
    import ruptures as rpt
    n = len(xs)
    if n < 2 * min_size:
        return []
    pen = penalty * max(var(xs), 1e-18) * math.log(n)
    ends = rpt.Binseg(model="l2", min_size=min_size, jump=1).fit(np.asarray(xs, dtype=float)).predict(pen=pen)
    return sorted(int(e) for e in ends[:-1])[:max_cp]


def prefix_changepoints(xs, detector, window, refit_every, confirm, min_size, penalty):
    """Bars since the last confirmed boundary, per index. The detector only
    ever sees the window that ends at the refit bar; the cache only holds
    boundaries at least ``confirm`` bars older than that refit bar."""
    n = len(xs)
    out = [None] * n
    cache = None      # boundaries known since the latest refit (absolute indices)
    for i in range(n):
        if (i + 1) % refit_every == 0 and i + 1 >= window:
            seg = xs[i - window + 1:i + 1]
            if any(v is None for v in seg):
                cache = None
            else:
                found = detector(seg, min_size=min_size, penalty=penalty)
                start = i - window + 1
                cache = [start + k for k in found if start + k <= i - confirm]
        if cache is not None and xs[i] is not None:
            last = max(cache) if cache else i - window + 1 - refit_every
            out[i] = float(min(i - last, window + refit_every))
    return out


def _offline_params():
    return {"window": Param(128, 32, 512), "refit_every": Param(16, 4, 128), "confirm": Param(8, 2, 64),
            "min_size": Param(8, 4, 64), "penalty": Param(3.0, 0.5, 20.0)}


def _binseg_series(inputs, p):
    return prefix_changepoints(inputs[0], binary_segmentation, p["window"], p["refit_every"], p["confirm"],
                               p["min_size"], p["penalty"])


def _ruptures_series(inputs, p):
    return prefix_changepoints(inputs[0], ruptures_detector, p["window"], p["refit_every"], p["confirm"],
                               p["min_size"], p["penalty"])


def _last(series):
    return lambda inputs, p: series(inputs, p)[-1] if inputs[0] else None


# -- vol / trend regime label ----------------------------------------------------
def _vol_trend_label(inputs, p):
    w, h = p["window"], p["history"]
    xs = tail(inputs[0], w + h)
    if xs is None:
        return None
    now = sd(xs[-w:])
    past = sorted(sd(xs[j - w:j]) for j in range(w, len(xs), max(1, w // 4)))
    median = past[len(past) // 2]
    calm = "calm" if now <= p["ratio"] * median else "volatile"
    return f"{calm}_{'up' if math.fsum(xs[-w:]) > 0 else 'down'}"


def _conditional_mean(inputs, p):
    labels, xs = inputs
    n = len(xs)
    if n < 2 or labels[-1] is None:
        return None
    now = labels[-1]
    hits = [xs[s + 1] for s in range(max(0, n - 1 - p["window"]), n - 1)
            if labels[s] == now and xs[s + 1] is not None]
    return finite(mean(hits)) if len(hits) >= p["min_count"] else None


METHODS = (
    MethodSpec("regime.cusum", "1.0.0", "regime", (X,), Output(T.SCALAR_FEATURE, "zscore"), _cusum,
               {"window": Param(128, 32, 512), "k": Param(0.5, 0.0, 3.0)},
               lookback=lambda p: p["window"], fitted=True,
               fit_window="reference = first half of the window; CUSUM over the second half",
               description="Two-sided CUSUM statistic S+ - S- of the second half vs the first half of the window.",
               provenance={**PROV, "reference": "Page (1954)"}),
    MethodSpec("regime.bocpd", "1.0.0", "regime", (X,), Output(T.SCALAR_FEATURE, "probability", lo=0, hi=1),
               _bocpd_at, {"hazard_bars": Param(100, 10, 10000), "max_run": Param(200, 16, 400),
                           "prior_bars": Param(32, 8, 256), "recent": Param(5, 1, 32)},
               lookback=None, warmup=lambda p: p["prior_bars"] + 1, fitted=True, series=_bocpd_series,
               fit_window="online posterior from prior_bars onward (run length truncated at max_run)",
               description="Posterior probability that a changepoint occurred within the last `recent` bars.",
               provenance={**PROV, "reference": "Adams & MacKay (2007), arXiv:0710.3742"}),
    MethodSpec("regime.binseg_prefix", "1.0.0", "regime", (X,), Output(T.SCALAR_FEATURE, "bars", lo=0),
               _last(_binseg_series), _offline_params(), lookback=None, warmup=lambda p: p["window"],
               fitted=True, series=_binseg_series,
               fit_window="offline binary segmentation refitted on the prefix window; confirmed past boundaries only",
               description="Bars since the last confirmed changepoint of an offline detector run on the prefix.",
               provenance={**PROV, "reference": "Scott & Knott (1974) binary segmentation"}),
    MethodSpec("regime.ruptures_prefix", "1.0.0", "regime", (X,), Output(T.SCALAR_FEATURE, "bars", lo=0),
               _last(_ruptures_series), _offline_params(), lookback=None, warmup=lambda p: p["window"],
               fitted=True, series=_ruptures_series,
               fit_window="ruptures Binseg(l2) refitted on the prefix window; confirmed past boundaries only",
               description="As regime.binseg_prefix, with the ruptures library as the detector.",
               provenance={**PROV, "reference": "Truong, Oudre & Vayatis (2020)"},
               optional_dependency="ruptures", max_seconds=20.0),
    MethodSpec("regime.vol_trend_label", "1.0.0", "regime", (X_BPS,), Output(T.REGIME_LABEL, "label", labels=REGIMES),
               _vol_trend_label, {"window": Param(32, 8, 128), "history": Param(256, 32, 1024),
                                  "ratio": Param(1.5, 1.0, 5.0)},
               lookback=lambda p: p["window"] + p["history"],
               description="calm/volatile (window sd vs ratio x median of past window sds) x up/down (window sum).",
               provenance=PROV),
    MethodSpec("regime.conditional_mean", "1.0.0", "regime", (LABEL, X_BPS), Output(T.SCALAR_FEATURE, "bps"),
               _conditional_mean, {"window": Param(256, 32, 1024), "min_count": Param(8, 2, 128)},
               lookback=lambda p: p["window"] + 1,
               description="Mean next-bar return after past bars with the current regime label (known pairs only).",
               provenance=PROV),
)
