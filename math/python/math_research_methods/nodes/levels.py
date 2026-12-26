"""Level and footprint features: distance to levels / POC / value area in ATR,
confluence, touches, and the exit distances (next level, stop behind a level).

Input ``LevelSet`` (see :mod:`math_research_methods.levels_source`) holds the
levels known at each bar close. Methods that judge what the CURRENT bar did at
a level (a touch, a retest) use the levels of the PREVIOUS bar, so the level
existed before the bar traded into it. ATR is the mean true range of the last
``atr`` bars (``atr + 1`` OHLC bars). Everything reads only the window that
ends at the bar: ``lag_bars = 0``.
"""
from __future__ import annotations

import math

from .. import typesys as T
from .._num import finite, tail
from ..spec import MethodSpec, Output, Param, port

LEVELS = port("levels", T.LEVEL_SET)
OHLC = port("ohlc", T.OHLC_SERIES)
FOOT = port("footprint", T.FOOTPRINT_SERIES)
PROV = {"module": "math_research_methods.nodes.levels"}
ATR = Param(14, 2, 512)


def atr(bars, w):
    """Mean true range of the last ``w`` bars of ``bars`` (needs ``w + 1``)."""
    rows = tail(bars, w + 1)
    if rows is None:
        return None
    tr = [max(b[1], a[3]) - min(b[2], a[3]) for a, b in zip(rows, rows[1:])]
    x = math.fsum(tr) / w
    return x if x > 0 else None


def prices(level_set):
    return [] if level_set is None else [p for p, _ in level_set["levels"]]


def below(level_set, x):
    ps = [p for p in prices(level_set) if p < x]
    return max(ps) if ps else None


def above(level_set, x):
    ps = [p for p in prices(level_set) if p > x]
    return min(ps) if ps else None


def nearest(level_set, x):
    ps = prices(level_set)
    return min(ps, key=lambda p: (abs(p - x), p)) if ps else None


def _distance_atr(inputs, p):
    lv = tail(inputs[0], 1)
    a = atr(inputs[1], p["atr"])
    if lv is None or a is None:
        return None
    c = inputs[1][-1][3]
    if p["side"] == "below":
        L = below(lv[0], c)
        return None if L is None else finite((c - L) / a)
    if p["side"] == "above":
        L = above(lv[0], c)
        return None if L is None else finite((L - c) / a)
    L = nearest(lv[0], c)
    return None if L is None else finite((c - L) / a)


def _confluence(inputs, p):
    lv = tail(inputs[0], 1)
    a = atr(inputs[1], p["atr"])
    if lv is None or a is None:
        return None
    c = inputs[1][-1][3]
    return float(sum(1 for x in prices(lv[0]) if abs(x - c) <= p["within_atr"] * a))


def touch_reaction(prev_levels, bar, prev_close, a, side, tol):
    """+1 the level held (touched and closed on its side), -1 it broke, 0 not touched."""
    o, h, l, c = bar
    if side == "support":
        L = below(prev_levels, prev_close)
        if L is None or l > L + tol * a:
            return 0.0
        return 1.0 if c > L else (-1.0 if c < L - tol * a else 0.0)
    L = above(prev_levels, prev_close)
    if L is None or h < L - tol * a:
        return 0.0
    return 1.0 if c < L else (-1.0 if c > L + tol * a else 0.0)


def _touch(inputs, p):
    lv = tail(inputs[0], 2)
    a = atr(inputs[1], p["atr"])
    if lv is None or a is None:
        return None
    return touch_reaction(lv[0], inputs[1][-1], inputs[1][-2][3], a, p["side"], p["tol_atr"])


def _va_position(inputs, p):
    lv = tail(inputs[0], 1)
    bar = tail(inputs[1], 1)
    if lv is None or bar is None or lv[0]["poc"] is None:
        return None
    width = lv[0]["vah"] - lv[0]["val"]
    if not width > 0:
        return None
    return finite(max(-3.0, min(3.0, (bar[0][3] - lv[0]["poc"]) / width)))


def _next_level_bps(inputs, p):
    lv = tail(inputs[0], 1)
    bar = tail(inputs[1], 1)
    if lv is None or bar is None:
        return None
    c = bar[0][3]
    m = p["min_bps"] / 1e4
    if p["side"] == "long":
        ps = [x for x in prices(lv[0]) if x >= c * (1 + m) and x > c]
        return None if not ps else finite((min(ps) / c - 1) * 1e4)
    ps = [x for x in prices(lv[0]) if x <= c * (1 - m) and x < c]
    return None if not ps else finite((1 - max(ps) / c) * 1e4)


def _stop_behind_bps(inputs, p):
    lv = tail(inputs[0], 1)
    a = atr(inputs[1], p["atr"])
    if lv is None or a is None:
        return None
    c = inputs[1][-1][3]
    if p["side"] == "long":
        L = below(lv[0], c)
        return None if L is None else finite((c - (L - p["buffer_atr"] * a)) / c * 1e4)
    L = above(lv[0], c)
    return None if L is None else finite(((L + p["buffer_atr"] * a) - c) / c * 1e4)


def _fp_poc_position(inputs, p):
    fp = tail(inputs[0], 1)
    if fp is None or not fp[0]:
        return None
    bins = fp[0]
    lo, hi = bins[0][0], bins[-1][0]
    if not hi > lo:
        return 0.0
    poc = max(bins, key=lambda b: (b[1] + b[2], -b[0]))[0]
    return finite(2 * (poc - lo) / (hi - lo) - 1)


def _fp_extreme_delta(inputs, p):
    fp = tail(inputs[0], 1)
    if fp is None or not fp[0]:
        return None
    bins = fp[0]
    lo, hi = bins[0][0], bins[-1][0]
    total = math.fsum(b[1] + b[2] for b in bins)
    if not total > 0:
        return None
    cut = lo + p["share"] * (hi - lo) if p["zone"] == "low" else hi - p["share"] * (hi - lo)
    zone = [b for b in bins if (b[0] <= cut if p["zone"] == "low" else b[0] >= cut)]
    return finite(math.fsum(b[1] - b[2] for b in zone) / total)


METHODS = (
    MethodSpec("lvl.distance_atr", "1.0.0", "levels", (LEVELS, OHLC), Output(T.SCALAR_FEATURE, "ratio"),
               _distance_atr, {"side": Param("nearest", choices=("nearest", "below", "above")), "atr": ATR},
               lookback=lambda p: p["atr"] + 1,
               description="Distance from the close to the nearest level (below / above / signed nearest) in ATR.",
               provenance=PROV),
    MethodSpec("lvl.confluence", "1.0.0", "levels", (LEVELS, OHLC), Output(T.SCALAR_FEATURE, "dimensionless", lo=0),
               _confluence, {"within_atr": Param(0.5, 0.01, 10.0), "atr": ATR}, lookback=lambda p: p["atr"] + 1,
               description="Number of known levels within `within_atr` ATR of the close (a level cluster).",
               provenance=PROV),
    MethodSpec("lvl.touch_reaction", "1.0.0", "levels", (LEVELS, OHLC),
               Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1), _touch,
               {"side": Param("support", choices=("support", "resistance")), "tol_atr": Param(0.1, 0.0, 2.0),
                "atr": ATR}, lookback=lambda p: p["atr"] + 1,
               description="The bar touched the nearest support (resistance) known before it: +1 closed back on "
                           "the level's side (held), -1 closed through it (broke), 0 no touch.", provenance=PROV),
    MethodSpec("lvl.va_position", "1.0.0", "levels", (LEVELS, OHLC), Output(T.SCALAR_FEATURE, "ratio", lo=-3, hi=3),
               _va_position, lookback=lambda p: 1,
               description="(close - POC) / (VAH - VAL) of the rolling volume profile, clipped to [-3, 3].",
               provenance=PROV),
    MethodSpec("lvl.next_level_bps", "1.0.0", "levels", (LEVELS, OHLC), Output(T.SCALAR_FEATURE, "bps", lo=0),
               _next_level_bps, {"side": Param("long", choices=("long", "short")),
                                 "min_bps": Param(0.0, 0.0, 5000.0)}, lookback=lambda p: 1,
               description="Distance (bps) from the close to the first level at least `min_bps` away in the trade "
                           "direction: a take-profit target at a level.", provenance=PROV),
    MethodSpec("lvl.stop_behind_bps", "1.0.0", "levels", (LEVELS, OHLC), Output(T.SCALAR_FEATURE, "bps", lo=0),
               _stop_behind_bps, {"side": Param("long", choices=("long", "short")),
                                  "buffer_atr": Param(0.25, 0.0, 5.0), "atr": ATR},
               lookback=lambda p: p["atr"] + 1,
               description="Distance (bps) from the close to a stop `buffer_atr` ATR behind the nearest level "
                           "against the trade.", provenance=PROV),
    MethodSpec("fp.poc_position", "1.0.0", "footprint", (FOOT,), Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1),
               _fp_poc_position, lookback=lambda p: 1,
               description="Where the bar's footprint POC sits in its traded price range: -1 low, +1 high.",
               provenance={"module": PROV["module"]}),
    MethodSpec("fp.extreme_delta", "1.0.0", "footprint", (FOOT,), Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1),
               _fp_extreme_delta, {"zone": Param("low", choices=("low", "high")), "share": Param(0.25, 0.05, 0.5)},
               lookback=lambda p: 1,
               description="Aggressor delta traded in the bottom (top) `share` of the bar's footprint range / bar "
                           "volume: > 0 at the low = buyers absorbing the lows.", provenance=PROV),
)
