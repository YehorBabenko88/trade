"""Cross-market nodes on an aligned pair (own close, peer close).

Engle-Granger: OLS hedge ratio of log(own) on log(peer) over the prefix
window, then an ADF regression without constant on the residuals,
``d e_t = g e_{t-1} + sum_j phi_j d e_{t-j}``; the statistic is the t-ratio of
``g``. Critical values are MacKinnon's (2010) response-surface approximation
for two variables with a constant, ``c(T) = b_inf + b1/T + b2/T^2``.
Approximation caveats: fixed lag order (no automatic selection); the hedge
ratio is re-estimated every bar, so the rolling statistic is a screen, not a
sequence of independent tests.
"""
from __future__ import annotations

import math

from .. import typesys as T
from .._num import corr, finite, mean, ols, sd, tail
from ..spec import MethodSpec, Output, Param, port

PAIR = port("pair", T.MULTI_SERIES)
SPREAD_IN = port("spread", T.SPREAD, units={"log_price"})
PROV = {"module": "math_research_methods.nodes.cross"}
# MacKinnon (2010), table for N=2 variables, constant: (b_inf, b1, b2).
MACKINNON_N2_C = {"1%": (-3.89644, -10.9519, -33.527), "5%": (-3.33613, -6.1101, -6.823),
                  "10%": (-3.04445, -4.2412, -2.720)}


def critical_values(nobs):
    return {k: b0 + b1 / nobs + b2 / nobs ** 2 for k, (b0, b1, b2) in MACKINNON_N2_C.items()}


def solve(a, b):
    """Gaussian elimination with partial pivoting; None if singular."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        piv = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[piv][c]) < 1e-14:
            return None
        m[c], m[piv] = m[piv], m[c]
        for r in range(n):
            if r != c:
                f = m[r][c] / m[c][c]
                m[r] = [x - f * y for x, y in zip(m[r], m[c])]
    return [m[i][n] / m[i][i] for i in range(n)]


def adf_no_constant(e, lags=1):
    """(t-statistic of g, nobs) for d e_t = g e_{t-1} + sum phi_j d e_{t-j}."""
    d = [b - a for a, b in zip(e, e[1:])]
    rows, ys = [], []
    for t in range(lags + 1, len(e)):
        rows.append([e[t - 1]] + [d[t - 1 - j] for j in range(1, lags + 1)])
        ys.append(d[t - 1])
    k = lags + 1
    if len(rows) <= k + 2:
        return None
    xtx = [[math.fsum(r[i] * r[j] for r in rows) for j in range(k)] for i in range(k)]
    xty = [math.fsum(r[i] * y for r, y in zip(rows, ys)) for i in range(k)]
    beta = solve(xtx, xty)
    if beta is None:
        return None
    rss = math.fsum((y - sum(b * v for b, v in zip(beta, r))) ** 2 for r, y in zip(rows, ys))
    s2 = rss / (len(rows) - k)
    unit = [1.0] + [0.0] * (k - 1)
    inv0 = solve(xtx, unit)
    if inv0 is None or not inv0[0] * s2 > 0:
        return None
    return beta[0] / math.sqrt(inv0[0] * s2), len(rows)


def _logs(pairs):
    if pairs is None or any(a <= 0 or b <= 0 for a, b in pairs):
        return None
    return [math.log(a) for a, _ in pairs], [math.log(b) for _, b in pairs]


def engle_granger(own, peer, lags=1):
    """Engle-Granger two-step test on log prices. Returns a dict or None."""
    fit = ols(peer, own)
    if fit is None:
        return None
    a, b, res, _ = fit
    adf = adf_no_constant(res, lags)
    if adf is None:
        return None
    stat, nobs = adf
    crit = critical_values(len(own))
    return {"intercept": a, "hedge_ratio": b, "adf_stat": stat, "nobs": nobs, "critical_values": crit,
            "cointegrated_5pct": stat < crit["5%"], "residuals": res}


def _eg_adf(inputs, p):
    logs = _logs(tail(inputs[0], p["window"]))
    if logs is None:
        return None
    out = engle_granger(logs[0], logs[1], p["lags"])
    return None if out is None else finite(out["adf_stat"])


def _spread(inputs, p):
    logs = _logs(tail(inputs[0], p["window"]))
    if logs is None:
        return None
    fit = ols(logs[1], logs[0])
    return None if fit is None else finite(fit[2][-1])


def _spread_z(inputs, p):
    xs = tail(inputs[0], p["window"])
    if xs is None:
        return None
    s = sd(xs)
    return finite((xs[-1] - mean(xs)) / s) if s > 1e-12 else 0.0


def _returns(pairs):
    logs = _logs(pairs)
    if logs is None:
        return None
    own, peer = logs
    return ([(b - a) * 1e4 for a, b in zip(own, own[1:])], [(b - a) * 1e4 for a, b in zip(peer, peer[1:])])


def _lag_corr(own, peer, lag):
    if lag >= 0:   # peer leads: own[t] with peer[t - lag]
        a, b = own[lag:], peer[:len(peer) - lag]
    else:
        a, b = own[:len(own) + lag], peer[-lag:]
    return corr(a, b)


def _leadlag(inputs, p):
    rets = _returns(tail(inputs[0], p["window"] + 1))
    if rets is None:
        return None
    value = _lag_corr(rets[0], rets[1], p["lag"])
    return None if value is None else finite(value)


def _leadlag_best(inputs, p):
    rets = _returns(tail(inputs[0], p["window"] + 1))
    if rets is None:
        return None
    best = None
    for lag in range(-p["max_lag"], p["max_lag"] + 1):
        c = _lag_corr(rets[0], rets[1], lag)
        if c is not None and (best is None or abs(c) > abs(best[1]) + 1e-12):
            best = (lag, c)
    return None if best is None or abs(best[1]) < 1e-12 else float(best[0])


def _relative_strength(inputs, p):
    logs = _logs(tail(inputs[0], p["window"] + 1))
    if logs is None:
        return None
    own, peer = logs
    return finite(((own[-1] - own[0]) - (peer[-1] - peer[0])) * 1e4)


WINDOW = Param(128, 32, 512)

METHODS = (
    MethodSpec("cross.eg_adf", "1.0.0", "cross_market", (PAIR,), Output(T.SCALAR_FEATURE, "dimensionless"), _eg_adf,
               {"window": WINDOW, "lags": Param(1, 0, 4)}, lookback=lambda p: p["window"], fitted=True,
               fit_window="rolling window: OLS hedge ratio, then ADF (no constant) on residuals",
               description="Engle-Granger ADF statistic of the log-price residual (more negative = more mean-reverting).",
               provenance={**PROV, "reference": "Engle & Granger (1987); MacKinnon (2010)"}),
    MethodSpec("cross.spread", "1.0.0", "cross_market", (PAIR,), Output(T.SPREAD, "log_price"), _spread,
               {"window": WINDOW}, lookback=lambda p: p["window"], fitted=True,
               fit_window="rolling window OLS hedge ratio",
               description="Current residual log(own) - a - b log(peer) of the rolling hedge.", provenance=PROV),
    MethodSpec("cross.spread_z", "1.0.0", "cross_market", (SPREAD_IN,), Output(T.SCALAR_FEATURE, "zscore"),
               _spread_z, {"window": Param(64, 8, 512)}, lookback=lambda p: p["window"],
               description="z-score of the current spread against its recent values.", provenance=PROV),
    MethodSpec("cross.leadlag", "1.0.0", "cross_market", (PAIR,), Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1),
               _leadlag, {"window": WINDOW, "lag": Param(1, -8, 8)}, lookback=lambda p: p["window"] + 1,
               description="corr(own return_t, peer return_{t-lag}); positive lag = peer leads.", provenance=PROV),
    MethodSpec("cross.leadlag_best", "1.0.0", "cross_market", (PAIR,), Output(T.SCALAR_FEATURE, "bars"),
               _leadlag_best, {"window": WINDOW, "max_lag": Param(4, 1, 8)}, lookback=lambda p: p["window"] + 1,
               description="Lag in [-max_lag, max_lag] with the largest |cross-correlation|.", provenance=PROV),
    MethodSpec("cross.relative_strength", "1.0.0", "cross_market", (PAIR,), Output(T.SCALAR_FEATURE, "bps"),
               _relative_strength, {"window": Param(32, 4, 512)}, lookback=lambda p: p["window"] + 1,
               description="Own minus peer log return over the window, bps.", provenance=PROV),
)
