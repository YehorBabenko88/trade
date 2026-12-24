"""The original ``series_composition.METHODS`` as typed registry entries.

Each entry evaluates the original method (with its parent DAG) on the last
``window`` returns of the prefix, exactly as ``series_composition`` does for
one example row. Their names are ``composition.<key>``.
"""
from __future__ import annotations

import math

from .. import typesys as T
from .._num import tail
from ..spec import MethodSpec, Output, Param, port

RET = port("returns", T.RETURN_SERIES, units={"bps"})
PAIR = port("pair", T.MULTI_SERIES)
UNITS = {"momentum": "bps", "volatility": "bps", "lag1": "ratio", "cycle": "ratio", "turn": "ratio",
         "tortuosity": "ratio", "quadratic_surface_z": "zscore", "surface_cycle": "dimensionless",
         "peer_mean": "bps", "peer_correlation": "ratio", "trend_shape": "bps", "curvature_cycle": "ratio",
         "volatility_lag": "bps", "coupled_trend": "bps", "geometry_cross": "ratio"}


def _needs_peer(key, methods):
    seen, stack = set(), [key]
    while stack:
        k = stack.pop()
        if k == "peer_returns":
            return True
        if k in seen or k not in methods:
            continue
        seen.add(k)
        stack.extend(methods[k].parents)
    return False


def _make(key):
    def at(inputs, p):
        from math_backtest.research import series_composition as sc
        returns = tail(inputs[0], p["window"])
        if returns is None:
            return None
        peer = None
        if len(inputs) > 1:
            pairs = tail(inputs[1], p["window"] + 1)
            if pairs is None or any(b <= 0 for _, b in pairs):
                return None
            peer = [(math.log(b) - math.log(a)) * 1e4 for (_, a), (_, b) in zip(pairs, pairs[1:])]
        value = sc._feature_values(returns, peer, sc._order([key]))[key]
        return None if value is None else float(value)
    return at


def build():
    from math_backtest.research.series_composition import METHODS as LEGACY
    out = []
    for key, method in LEGACY.items():
        if key not in UNITS:
            continue  # "shape" is a dict-valued intermediate, never a feature
        ports = (RET, PAIR) if _needs_peer(key, LEGACY) else (RET,)
        out.append(MethodSpec(
            f"composition.{key}", "1.0.0", f"composition:{method.family}", ports,
            Output(T.SCALAR_FEATURE, UNITS[key]), _make(key), {"window": Param(32, 8, 64)},
            lookback=lambda p: p["window"] + 1,
            fitted=key in ("quadratic_surface_z", "surface_cycle"),
            fit_window="series_composition window (surface fitted to earlier delay vectors only)",
            description=f"series_composition method '{key}' (parents: {', '.join(method.parents)}).",
            provenance={"module": "math_backtest.research.series_composition", "method": key,
                        "parents": list(method.parents)}))
    return tuple(out)
