"""Time-series nodes: trend slope, AR(p) by Yule-Walker, PACF, forecast baselines.

All estimates use only the last ``window`` bars of the prefix. Yule-Walker uses
the biased autocovariance (divide by n), which guarantees a stationary fit.
"""
from __future__ import annotations

import math

from .. import typesys as T
from .._num import autocov, finite, levinson, mean, ols, tail
from ..spec import MethodSpec, Output, Param, port

X = port("x", T.RETURN_SERIES, T.SCALAR_FEATURE, units=T.CONTINUOUS)
X_BPS = port("x", T.RETURN_SERIES, T.SCALAR_FEATURE, units={"bps"})
PRICE = port("price", T.PRICE_SERIES)
WINDOW = Param(32, 8, 512)
PROV = {"module": "math_research_methods.nodes.timeseries"}


def _trend_slope(inputs, p):
    prices = tail(inputs[0], p["window"])
    if prices is None or min(prices) <= 0:
        return None
    fit = ols(list(range(len(prices))), [math.log(v) * 1e4 for v in prices])
    return None if fit is None else finite(fit[1])


def _yule_walker(xs, order):
    r = autocov(xs, order)
    return levinson(r, order)


def _ar_coef(inputs, p):
    xs = tail(inputs[0], p["window"])
    if xs is None:
        return None
    fit = _yule_walker(xs, p["order"])
    return 0.0 if fit is None else finite(fit[0][0])


def _ar_forecast(inputs, p):
    xs = tail(inputs[0], p["window"])
    if xs is None:
        return None
    m = mean(xs)
    fit = _yule_walker(xs, p["order"])
    if fit is None:
        return finite(m)
    phi = fit[0]
    return finite(m + math.fsum(phi[j] * (xs[-1 - j] - m) for j in range(len(phi))))


def _pacf(inputs, p):
    xs = tail(inputs[0], p["window"])
    if xs is None:
        return None
    fit = _yule_walker(xs, p["lag"])
    return 0.0 if fit is None else finite(fit[1][-1])


def _mean(inputs, p):
    xs = tail(inputs[0], p["window"])
    return None if xs is None else finite(mean(xs))


def _persistence(inputs, p):
    xs = tail(inputs[0], 1)
    return None if xs is None else finite(xs[0])


def _drift(inputs, p):
    prices = tail(inputs[0], p["window"] + 1)
    if prices is None or min(prices) <= 0:
        return None
    return finite((math.log(prices[-1]) - math.log(prices[0])) / p["window"] * 1e4)


def _w(extra=0):
    return lambda p: p["window"] + extra


METHODS = (
    MethodSpec("ts.trend_slope", "1.0.0", "time_series", (PRICE,), Output(T.SCALAR_FEATURE, "bps"), _trend_slope,
               {"window": WINDOW}, lookback=_w(), fitted=True, fit_window="rolling window, OLS on log price",
               description="OLS slope of log price over the window, bps per bar.", provenance=PROV),
    MethodSpec("ts.ar_coef", "1.0.0", "time_series", (X,), Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1), _ar_coef,
               {"window": Param(128, 16, 512), "order": Param(1, 1, 5)}, lookback=_w(), fitted=True,
               fit_window="rolling window, Yule-Walker (Durbin-Levinson)",
               description="First AR(p) coefficient estimated on the prefix window.", provenance=PROV),
    MethodSpec("ts.ar_forecast", "1.0.0", "time_series", (X_BPS,), Output(T.SCALAR_FEATURE, "bps"), _ar_forecast,
               {"window": Param(128, 16, 512), "order": Param(2, 1, 5)}, lookback=_w(), fitted=True,
               fit_window="rolling window, Yule-Walker (Durbin-Levinson)",
               description="One-step AR(p) forecast of the next value from the prefix fit.", provenance=PROV),
    MethodSpec("ts.pacf", "1.0.0", "time_series", (X,), Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1), _pacf,
               {"window": Param(128, 16, 512), "lag": Param(1, 1, 8)}, lookback=_w(), fitted=True,
               fit_window="rolling window, Durbin-Levinson",
               description="Partial autocorrelation at the given lag.", provenance=PROV),
    MethodSpec("ts.forecast_mean", "1.0.0", "time_series", (X_BPS,), Output(T.SCALAR_FEATURE, "bps"), _mean,
               {"window": WINDOW}, lookback=_w(), description="Baseline: mean of the window.", provenance=PROV),
    MethodSpec("ts.forecast_persistence", "1.0.0", "time_series", (X_BPS,), Output(T.SCALAR_FEATURE, "bps"),
               _persistence, lookback=lambda p: 1, description="Baseline: the last value.", provenance=PROV),
    MethodSpec("ts.forecast_drift", "1.0.0", "time_series", (PRICE,), Output(T.SCALAR_FEATURE, "bps"), _drift,
               {"window": WINDOW}, lookback=_w(1),
               description="Baseline: random walk with drift, mean log return over the window in bps.",
               provenance=PROV),
)
