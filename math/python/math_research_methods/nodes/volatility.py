"""Volatility nodes: EWMA (RiskMetrics), Parkinson and Garman-Klass range
estimators, GARCH(1,1) by maximum likelihood on the prefix, and a
volatility-targeted position scale.

GARCH is refitted every ``refit_every`` bars on the last ``window`` returns
that are already known at the refit bar; between refits the conditional
variance is filtered forward with the frozen parameters. Refit bars are
counted from the first bar of the supplied input, so a result depends on
where the input starts (documented; the engine always passes the same start
for the same request).
"""
from __future__ import annotations

import math

from .. import typesys as T
from .._num import finite, mean, tail, var
from ..spec import MethodSpec, Output, Param, port

X_BPS = port("returns", T.RETURN_SERIES, T.SCALAR_FEATURE, units={"bps"})
OHLC = port("ohlc", T.OHLC_SERIES)
VOL = port("volatility", T.SCALAR_FEATURE, units={"bps"})
PROV = {"module": "math_research_methods.nodes.volatility"}
LN2 = math.log(2.0)


def _ewma(inputs, p):
    xs = tail(inputs[0], p["window"])
    if xs is None:
        return None
    seed = min(16, len(xs))
    v = mean([x * x for x in xs[:seed]])
    lam = p["lam"]
    for x in xs[seed:]:
        v = lam * v + (1 - lam) * x * x
    return finite(math.sqrt(max(v, 0.0)))


def _ohlc_tail(inputs, n):
    rows = tail(inputs[0], n)
    if rows is None or any(min(r) <= 0 or r[1] < r[2] for r in rows):
        return None
    return rows


def _parkinson(inputs, p):
    rows = _ohlc_tail(inputs, p["window"])
    if rows is None:
        return None
    s2 = mean([math.log(h / l) ** 2 for _, h, l, _ in rows]) / (4 * LN2)
    return finite(math.sqrt(max(0.0, s2)) * 1e4)


def _garman_klass(inputs, p):
    rows = _ohlc_tail(inputs, p["window"])
    if rows is None:
        return None
    s2 = mean([0.5 * math.log(h / l) ** 2 - (2 * LN2 - 1) * math.log(c / o) ** 2 for o, h, l, c in rows])
    return finite(math.sqrt(max(0.0, s2)) * 1e4)


# -- GARCH(1,1) ---------------------------------------------------------------
def _sig(u):
    return 1.0 / (1.0 + math.exp(-u)) if u > -700 else 0.0


def _unpack(u, scale):
    s = 0.999 * _sig(u[1])
    alpha = s * _sig(u[2])
    return scale * math.exp(max(-50.0, min(50.0, u[0]))), alpha, s - alpha


def garch_nll(params, xs, h0):
    omega, alpha, beta = params
    h = h0
    total = 0.0
    for x in xs:
        if not h > 1e-300:
            return float("inf")
        total += math.log(h) + x * x / h
        h = omega + alpha * x * x + beta * h
    return 0.5 * total


def _nelder_mead(f, x0, step=0.5, max_evals=400, tol=1e-9):
    n = len(x0)
    pts = [list(x0)] + [[x0[j] + (step if j == i else 0.0) for j in range(n)] for i in range(n)]
    vals = [f(p) for p in pts]
    evals = n + 1
    while evals < max_evals:
        order = sorted(range(n + 1), key=lambda i: (vals[i], i))
        pts = [pts[i] for i in order]
        vals = [vals[i] for i in order]
        if abs(vals[-1] - vals[0]) <= tol * (1 + abs(vals[0])):
            break
        centroid = [sum(p[j] for p in pts[:-1]) / n for j in range(n)]
        refl = [c + (c - w) for c, w in zip(centroid, pts[-1])]
        fr = f(refl)
        evals += 1
        if fr < vals[0]:
            exp_ = [c + 2 * (c - w) for c, w in zip(centroid, pts[-1])]
            fe = f(exp_)
            evals += 1
            pts[-1], vals[-1] = (exp_, fe) if fe < fr else (refl, fr)
        elif fr < vals[-2]:
            pts[-1], vals[-1] = refl, fr
        else:
            con = [c + 0.5 * (w - c) for c, w in zip(centroid, pts[-1])]
            fc = f(con)
            evals += 1
            if fc < vals[-1]:
                pts[-1], vals[-1] = con, fc
            else:
                for i in range(1, n + 1):
                    pts[i] = [pts[0][j] + 0.5 * (pts[i][j] - pts[0][j]) for j in range(n)]
                    vals[i] = f(pts[i])
                    evals += 1
    best = min(range(n + 1), key=lambda i: (vals[i], i))
    return pts[best], vals[best]


def fit_garch11(xs, max_evals=400):
    """MLE of (omega, alpha, beta) for zero-mean returns; bounded by
    omega > 0, alpha >= 0, beta >= 0, alpha + beta < 0.999. Returns
    ``(omega, alpha, beta, h0)`` or None for a degenerate sample."""
    v = var(xs)
    if not v > 1e-18 or len(xs) < 16:
        return None
    h0 = v

    def f(u):
        value = garch_nll(_unpack(u, v), xs, h0)
        return value if math.isfinite(value) else 1e300
    # Start at persistence 0.9, alpha 0.1, omega implied by the sample variance.
    s0, a0 = 0.9, 0.1
    u0 = [math.log(1 - s0), math.log(s0 / 0.999 / (1 - s0 / 0.999)), math.log((a0 / s0) / (1 - a0 / s0))]
    u, _ = _nelder_mead(f, u0, max_evals=max_evals)
    omega, alpha, beta = _unpack(u, v)
    return omega, alpha, beta, h0


def _garch_series(inputs, p):
    xs = inputs[0]
    n = len(xs)
    window, every = p["window"], p["refit_every"]
    out = [None] * n
    last_none = -1
    params = None
    h = None
    for i in range(n):
        x = xs[i]
        if x is None:
            last_none = i
        if (i + 1) % every == 0 and i + 1 >= window:
            # Refit on the window ending at i (all known at the close of i).
            if last_none <= i - window:
                fit = fit_garch11(xs[i - window + 1:i + 1])
                if fit is not None:
                    params = fit[:3]
                    h = fit[3]
                    for y in xs[i - window + 1:i + 1]:
                        h = params[0] + params[1] * y * y + params[2] * h
                    out[i] = finite(math.sqrt(h))
                    continue
            params = None
            h = None
        elif params is not None and h is not None:
            if x is None:
                h = None
            else:
                h = params[0] + params[1] * x * x + params[2] * h
                out[i] = finite(math.sqrt(h))
    return out


def _garch_at(inputs, p):
    return _garch_series(inputs, p)[-1] if inputs[0] else None


def _target_scale(inputs, p):
    v = tail(inputs[0], 1)
    if v is None or not v[0] > 0:
        return None
    return finite(min(p["max_scale"], p["target_bps"] / v[0]))


def _compression(inputs, p):
    """Parkinson volatility of the ``short`` bars BEFORE the current bar over
    that of the ``long`` bars before it (< 1: the range is compressed)."""
    short, long_ = p["short"], p["long"]
    if short >= long_:
        return None
    rows = _ohlc_tail(inputs, long_ + 1)
    if rows is None:
        return None
    prior = rows[:-1]
    num = mean([math.log(h / l) ** 2 for _, h, l, _ in prior[-short:]])
    den = mean([math.log(h / l) ** 2 for _, h, l, _ in prior])
    if not den > 0:
        return None
    return finite(math.sqrt(num / den))


def _range_breakout(inputs, p):
    """Close beyond the high/low of the ``window`` bars BEFORE the current bar,
    bps of the close: > 0 above the prior high, < 0 below the prior low, else 0."""
    rows = _ohlc_tail(inputs, p["window"] + 1)
    if rows is None:
        return None
    prior = rows[:-1]
    c = rows[-1][3]
    hi = max(r[1] for r in prior)
    lo = min(r[2] for r in prior)
    if c > hi:
        return finite((c - hi) / c * 1e4)
    if c < lo:
        return finite((c - lo) / c * 1e4)
    return 0.0


METHODS = (
    MethodSpec("vol.ewma", "1.0.0", "volatility", (X_BPS,), Output(T.SCALAR_FEATURE, "bps", lo=0), _ewma,
               {"window": Param(128, 16, 1024), "lam": Param(0.94, 0.8, 0.995)}, lookback=lambda p: p["window"],
               description="RiskMetrics EWMA volatility, seeded by the mean square of the first 16 window values.",
               provenance={**PROV, "reference": "J.P. Morgan RiskMetrics (1996)"}),
    MethodSpec("vol.parkinson", "1.0.0", "volatility", (OHLC,), Output(T.SCALAR_FEATURE, "bps", lo=0), _parkinson,
               {"window": Param(32, 4, 512)}, lookback=lambda p: p["window"],
               description="Parkinson high-low range volatility per bar.",
               provenance={**PROV, "reference": "Parkinson (1980)"}),
    MethodSpec("vol.garman_klass", "1.0.0", "volatility", (OHLC,), Output(T.SCALAR_FEATURE, "bps", lo=0),
               _garman_klass, {"window": Param(32, 4, 512)}, lookback=lambda p: p["window"],
               description="Garman-Klass OHLC volatility per bar (no drift, no opening jump).",
               provenance={**PROV, "reference": "Garman & Klass (1980)"}),
    MethodSpec("vol.garch11", "1.0.0", "volatility", (X_BPS,), Output(T.SCALAR_FEATURE, "bps", lo=0), _garch_at,
               {"window": Param(256, 64, 512), "refit_every": Param(32, 8, 256)}, lookback=None,
               warmup=lambda p: p["window"], fitted=True, series=_garch_series,
               fit_window="refit every refit_every bars on the last window returns (MLE, Nelder-Mead, bounded)",
               description="GARCH(1,1) one-step conditional volatility forecast, zero-mean returns.",
               provenance={**PROV, "reference": "Bollerslev (1986)"}, max_seconds=20.0),
    MethodSpec("vol.target_scale", "1.0.0", "volatility", (VOL,), Output(T.SCALAR_FEATURE, "ratio", lo=0),
               _target_scale, {"target_bps": Param(10.0, 0.1, 1000.0), "max_scale": Param(3.0, 0.1, 20.0)},
               lookback=lambda p: 1,
               description="Position scale target_bps / volatility, capped at max_scale.", provenance=PROV),
    MethodSpec("vol.compression_ratio", "1.0.0", "volatility", (OHLC,), Output(T.SCALAR_FEATURE, "ratio", lo=0),
               _compression, {"short": Param(8, 2, 256), "long": Param(64, 8, 1024)},
               lookback=lambda p: p["long"] + 1,
               description="Parkinson volatility of the last `short` bars before the current one over that of "
                           "the last `long` bars (< 1 = compressed range).", provenance=PROV),
    MethodSpec("vol.range_breakout", "1.0.0", "volatility", (OHLC,), Output(T.SCALAR_FEATURE, "bps"),
               _range_breakout, {"window": Param(24, 2, 1024)}, lookback=lambda p: p["window"] + 1,
               description="Close beyond the prior `window`-bar high (> 0) or low (< 0), bps of the close; "
                           "0 inside the range.", provenance=PROV),
)
