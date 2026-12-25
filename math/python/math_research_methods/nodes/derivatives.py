"""Perpetual-swap state as features: funding, open interest, long/short ratio.

Input is the ``DerivativesSeries`` source: per bar, the latest stored
observation of each field strictly before the bar close (Grid
``derivatives_metrics`` -> history document ``derivatives`` section; a value
older than ``typesys.DERIVATIVE_MAX_AGE_MS`` is ``None``). Every method reads
only the window ending at the bar, so a value is known at the close
(``lag_bars = 0``).

No look-ahead: funding is the rate SETTLED at its timestamp (not a predicted
rate), OI and the account long/short ratio are snapshots stamped at their
observation time. The as-of join is done by the source builders
(``math_backtest.research.experiment_protocol.chain_sources`` and
``math_research_methods.inputs.build_sources``), not here.
"""
from __future__ import annotations

import math

from .. import typesys as T
from .._num import finite, mean, sd, tail
from ..spec import MethodSpec, Output, Param, port

DERIV = port("derivatives", T.DERIVATIVES_SERIES)
RET = port("returns", T.RETURN_SERIES, units={"bps"})
PROV = {"module": "math_research_methods.nodes.derivatives"}


def _field(rows, key):
    if rows is None:
        return None
    out = []
    for r in rows:
        v = None if r is None else r.get(key)
        if v is None or type(v) not in (int, float) or isinstance(v, bool) or not math.isfinite(v):
            return None
        out.append(float(v))
    return out


def _funding_bps(inputs, p):
    xs = _field(tail(inputs[0], 1), "funding_rate")
    return None if xs is None else finite(xs[0] * 1e4)


def _funding_z(inputs, p):
    xs = _field(tail(inputs[0], p["window"]), "funding_rate")
    if xs is None:
        return None
    s = sd(xs)
    if not s > 1e-12:
        return 0.0
    return finite((xs[-1] - mean(xs)) / s)


def _oi_change(inputs, p):
    xs = _field(tail(inputs[0], p["window"] + 1), "open_interest")
    if xs is None or xs[0] <= 0 or xs[-1] <= 0:
        return None
    return finite((math.log(xs[-1]) - math.log(xs[0])) * 1e4)


def _oi_price_divergence(inputs, p):
    """sign(price return over the window) x OI log change (bps).

    > 0: open interest moves WITH price (price up + OI up: new longs; price
    down + OI down: long liquidation); < 0: AGAINST price (price up + OI down:
    short covering; price down + OI up: new shorts). 0 when price did not move."""
    w = p["window"]
    xs = _field(tail(inputs[0], w + 1), "open_interest")
    rets = tail(inputs[1], w)
    if xs is None or rets is None or xs[0] <= 0 or xs[-1] <= 0:
        return None
    move = math.fsum(rets)
    sign = (move > 0) - (move < 0)
    return finite(sign * (math.log(xs[-1]) - math.log(xs[0])) * 1e4)


def _long_short_log(inputs, p):
    xs = _field(tail(inputs[0], 1), "long_short_ratio")
    if xs is None or not xs[0] > 0:
        return None
    return finite(math.log(xs[0]))


def _long_short_z(inputs, p):
    xs = _field(tail(inputs[0], p["window"]), "long_short_ratio")
    if xs is None or any(not x > 0 for x in xs):
        return None
    logs = [math.log(x) for x in xs]
    s = sd(logs)
    if not s > 1e-12:
        return 0.0
    return finite((logs[-1] - mean(logs)) / s)


METHODS = (
    MethodSpec("deriv.funding_rate", "1.0.0", "derivatives", (DERIV,), Output(T.SCALAR_FEATURE, "bps"),
               _funding_bps, lookback=lambda p: 1,
               description="Latest settled funding rate known at the bar close, bps per funding interval.",
               provenance=PROV),
    MethodSpec("deriv.funding_zscore", "1.0.0", "derivatives", (DERIV,), Output(T.SCALAR_FEATURE, "zscore"),
               _funding_z, {"window": Param(96, 8, 2048)}, lookback=lambda p: p["window"],
               description="z-score of the current funding rate against its bar-sampled window.",
               provenance=PROV),
    MethodSpec("deriv.oi_change", "1.0.0", "derivatives", (DERIV,), Output(T.SCALAR_FEATURE, "bps"),
               _oi_change, {"window": Param(4, 1, 512)}, lookback=lambda p: p["window"] + 1,
               description="Open-interest log change over the window, bps.", provenance=PROV),
    MethodSpec("deriv.oi_price_divergence", "1.0.0", "derivatives", (DERIV, RET),
               Output(T.SCALAR_FEATURE, "bps"), _oi_price_divergence, {"window": Param(4, 1, 512)},
               lookback=lambda p: p["window"] + 1,
               description="sign(window price return) x open-interest log change (bps): > 0 OI moves with "
                           "price, < 0 against it (short covering on a rise, new shorts on a fall).",
               provenance=PROV),
    MethodSpec("deriv.long_short_log", "1.0.0", "derivatives", (DERIV,), Output(T.SCALAR_FEATURE, "ratio"),
               _long_short_log, lookback=lambda p: 1,
               description="log(long accounts / short accounts) at the bar close.", provenance=PROV),
    MethodSpec("deriv.long_short_zscore", "1.0.0", "derivatives", (DERIV,), Output(T.SCALAR_FEATURE, "zscore"),
               _long_short_z, {"window": Param(96, 8, 2048)}, lookback=lambda p: p["window"],
               description="z-score of log long/short account ratio against its window.", provenance=PROV),
)
