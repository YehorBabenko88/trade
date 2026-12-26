"""Signals of the scalp generators and the protocol's one-bar templates on arrays.

The generators of ``math_backtest.research.scalp_entries`` scan their inputs
again for every bar, so six years of 5 min bars take days. These are the same
rules in one pass; ``test_strategy_audit.py`` checks that both give the same
decisions. Every function returns ``Signals`` whose row ``bar`` was closed when
the decision was made; the fill is the next minute (``bars['i1']``).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .engine import njit

SWINGS = (20, 50, 100, 200)
DAY = 86_400_000
NOISE = 3.0 * 6.0 / 1e4              # exit policy: 3 full spreads of the planning costs


@dataclass
class Signals:
    bar: np.ndarray                   # index of the closed bar
    side: np.ndarray
    level: np.ndarray                 # structural stop level
    targets: tuple = ()               # more profit levels, arrays like ``level``

    def __len__(self):
        return len(self.bar)


def rolling(op, x, n):
    """Running extreme of the last ``n`` values (fewer at the start)."""
    pad = np.full(n - 1, -np.inf if op is np.maximum else np.inf)
    v = np.lib.stride_tricks.sliding_window_view(np.r_[pad, x], n)
    return op.reduce(v, axis=1)


def mean_last(x, n):
    """Mean of the last ``n`` values; NaN until there are ``n``."""
    p = np.cumsum(np.r_[0.0, x])
    out = np.full(len(x), np.nan)
    out[n - 1:] = (p[n:] - p[:-n]) / n
    return out


@njit(cache=True)
def _percentile(x, look, first):
    out = np.full(len(x), np.nan)
    for i in range(first, len(x)):
        a = max(first, i - look)
        if i == a:
            out[i] = .5
            continue
        k = 0
        for j in range(a, i):
            k += x[j] <= x[i]
        out[i] = k / (i - a)
    return out


def volatility(b):
    """ATR(20) in percent, its share of the last 252 values not above it, and volume / mean of the 19 bars before."""
    prev = np.r_[b["o"][:1], b["c"][:-1]]
    tr = np.maximum(b["h"] - b["l"], np.maximum(np.abs(b["h"] - prev), np.abs(b["l"] - prev)))
    atr = mean_last(tr, 20) / b["c"]
    base = np.r_[np.nan, mean_last(b["v"], 19)[:-1]]
    with np.errstate(divide="ignore", invalid="ignore"):
        volume = np.where(base > 0, b["v"] / base, np.where(np.isfinite(base), 1.0, np.nan))
    return atr, _percentile(atr, 252, 19), volume


@njit(cache=True)
def _structure(h, l, c):
    """Sweeps and breaks of the last confirmed swing (two bars on each side), as
    ``smc.market_structure``: (bar, kind, level); kind +-1 sweep, +-2 break with the
    trend (BOS), +-3 break against it (CHOCH)."""
    n = len(h)
    bar, kind, level = np.empty(2 * n, np.int64), np.empty(2 * n, np.int64), np.empty(2 * n)
    k = 0
    hi = lo = -1
    hi_open = lo_open = False
    trend = 0
    for i in range(n):
        s = i - 3                                   # its second bar to the right closed before bar i opened
        if s >= 2:
            if h[s] > h[s - 1] and h[s] > h[s - 2] and h[s] > h[s + 1] and h[s] > h[s + 2]:
                hi, hi_open = s, True
            if l[s] < l[s - 1] and l[s] < l[s - 2] and l[s] < l[s + 1] and l[s] < l[s + 2]:
                lo, lo_open = s, True
        if hi_open:
            if c[i] > h[hi]:
                bar[k], kind[k], level[k] = i, 3 if trend == -1 else 2, h[hi]
                k += 1
                hi_open, trend = False, 1
            elif h[i] > h[hi]:
                bar[k], kind[k], level[k] = i, -1, h[hi]
                k += 1
        if lo_open:
            if c[i] < l[lo]:
                bar[k], kind[k], level[k] = i, -3 if trend == 1 else -2, l[lo]
                k += 1
                lo_open, trend = False, -1
            elif l[i] < l[lo]:
                bar[k], kind[k], level[k] = i, 1, l[lo]
                k += 1
    return bar[:k], kind[:k], level[:k]


def sweep_reclaim(b):
    bar, kind, _ = _structure(b["h"], b["l"], b["c"])
    ok = np.abs(kind) == 1
    bar, side = bar[ok], kind[ok]
    return Signals(bar, side, np.where(side > 0, b["l"][bar], b["h"][bar]))


@njit(cache=True)
def _retest(t, h, l, c, volume, bar, kind, level, step, tolerance, least, wait):
    out = np.full(len(bar), -1)
    for k in range(len(bar)):
        s = 1 if kind[k] > 0 else -1
        for i in range(bar[k] + 1, len(t)):
            if t[i] - t[bar[k]] > wait * step:
                break
            if s > 0:
                hit = l[i] <= level[k] * (1 + tolerance) and c[i] > level[k]
            else:
                hit = h[i] >= level[k] * (1 - tolerance) and c[i] < level[k]
            if hit and volume[i] >= least:
                out[k] = i
                break
    return out


def breakout_retest(b, step, tolerance=.0015, least=1.2, wait=20):
    bar, kind, level = _structure(b["h"], b["l"], b["c"])
    ok = np.abs(kind) == 2
    bar, kind, level = bar[ok], kind[ok], level[ok]
    at = _retest(b["t"], b["h"], b["l"], b["c"], volatility(b)[2], bar, kind, level, step, tolerance, least, wait)
    ok = at >= 0
    order = np.argsort(at[ok], kind="stable")
    return Signals(at[ok][order], np.sign(kind[ok])[order], level[ok][order])


def expansion(b, least=1.35, percentile=.6, body=.5):
    atr, rank, volume = volatility(b)
    move = b["c"] - b["o"]
    i = np.flatnonzero((rank >= percentile) & (volume >= least) & (np.abs(move) >= b["c"] * atr * body))
    side = np.where(move[i] > 0, 1, -1)
    return Signals(i, side, np.where(side > 0, b["l"][i], b["h"][i]))


@njit(cache=True)
def _spread(first, last, volume, out):
    for i in range(len(first)):
        share = volume[i] / (last[i] - first[i] + 1)
        for j in range(first[i], last[i] + 1):
            out[j] += share


def day_profiles(m, bin_pct=.001):
    """(days, [POC, value area high, value area low]) of every UTC day with all its minutes.

    The volume profile of the day: each minute's volume spread evenly over the
    minute's range, in bins of ``bin_pct`` of the day's open. The POC is the middle
    of the heaviest bin (ties: the lower price), the value area the span of the
    heaviest bins that hold 70 % of the volume."""
    day = m["t"] // DAY
    every, start, count = np.unique(day, return_index=True, return_counts=True)
    days, out = [], []
    for d, a, n in zip(every, start, count):
        lo, hi, v = m["l"][a:a + n], m["h"][a:a + n], np.nan_to_num(m["v"][a:a + n])
        if n != 1440 or not v.sum() > 0:
            continue
        base, width = lo.min(), m["o"][a] * bin_pct
        profile = np.zeros(int((hi.max() - base) // width) + 1)
        _spread(((lo - base) // width).astype("i8"), ((hi - base) // width).astype("i8"), v, profile)
        order = np.argsort(-profile, kind="stable")
        area = order[:np.searchsorted(np.cumsum(profile[order]), .7 * profile.sum()) + 1]
        days.append(d)
        out.append((base + (order[0] + .5) * width, base + (area.max() + 1) * width, base + area.min() * width))
    return np.array(days, "i8"), np.array(out, "f8").reshape(-1, 3).T


def previous_day(profiles, at):
    """The profile (three rows) of the UTC day before each time ``at``; NaN when THAT day has none."""
    days, area = profiles
    want = np.asarray(at) // DAY - 1
    if not len(days):
        return np.full((3, len(want)), np.nan)
    k = np.minimum(np.searchsorted(days, want), len(days) - 1)
    return np.where(days[k] == want, area[:, k], np.nan)


def poc_reclaim(b, step, profiles):
    """``profiles``: ``day_profiles`` of the minutes behind ``b``."""
    poc, high, low = previous_day(profiles, b["t"] + step)
    prev = np.r_[np.nan, b["c"][:-1]]
    side = np.where((prev < poc) & (poc <= b["c"]), 1, np.where((prev > poc) & (poc >= b["c"]), -1, 0))
    delta = b["buy"] - b["sell"]
    i = np.flatnonzero((side != 0) & ~(delta * side <= 0))    # an unknown delta does not reject
    return Signals(i, side[i], poc[i], (high[i], low[i]))


def policy_exits(b, sig, hold_bars=48, buffer=.25):
    """Stop, target level and reach of ``exit_policy.plan_exit`` at the closed bar."""
    atr = np.maximum(np.nan_to_num(volatility(b)[0], nan=.002), .0005)[sig.bar]
    px = b["c"][sig.bar] * (1 + sig.side * 3.0 / 1e4)
    far = np.maximum(np.maximum(.5 * atr, NOISE) * px, (px - sig.level) * sig.side + buffer * atr * px)
    stop = px - sig.side * far
    reach = atr * np.sqrt(hold_bars)
    levels = np.stack([np.where(sig.side > 0, rolling(np.maximum, b["h"], n)[sig.bar], rolling(np.minimum, b["l"], n)[sig.bar])
                       for n in SWINGS] + list(sig.targets))
    # The least net target is computed again at the fill; here it only selects the level.
    least = np.where(sig.side > 0, px * 1.01055 / ((1 - 3e-4) * (1 - .00055)), px * .98945 / ((1 + 3e-4) * 1.00055))
    good = np.where((levels - least) * sig.side >= 0, np.abs(levels - px), np.inf)
    k = good.argmin(0)
    at = np.arange(len(sig))
    target = np.where(np.isfinite(good[k, at]), levels[k, at], np.nan)
    return stop, target, reach
