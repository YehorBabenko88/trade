"""Finite-window geometric observables; none of them asserts a market law.

Inputs are the existing unitless, chronological price/flow windows. Distances
to special constants have equally sized, fixed comparator sets. Undefined
geometry is NaN, never an apparent perfect match.
"""
from __future__ import annotations

import math

import numpy as np
from numba import njit


@njit(cache=True)
def turn_geometry(steps):
    """Total *unsigned* turning / pi, distances to pi, 3pi/4, 5pi/4,
    and distance of the first/last nonzero direction angle to pi."""
    if not np.isfinite(steps).all():
        return np.full(5, np.nan)
    total = 0.0
    first = np.zeros(steps.shape[1])
    previous = first.copy()
    count = 0
    for v in steps:
        length = math.sqrt((v * v).sum())
        if length == 0:
            continue
        unit = v / length
        if count == 0:
            first = unit.copy()
        else:
            total += math.acos(min(1., max(-1., (previous * unit).sum())))
        previous = unit
        count += 1
    if count < 2:
        return np.full(5, np.nan)
    total /= math.pi
    endpoint = math.acos(min(1., max(-1., (first * previous).sum()))) / math.pi
    return np.array([total, abs(total - 1.), abs(total - .75),
                     abs(total - 1.25), 1. - endpoint])


LAST = 3                             # steps whose turn is compared with pi: two angles, 0 ... 2 pi


@njit(cache=True)
def turns(steps):
    """Turn of the last ``LAST`` steps with its distances, and the end-to-end angle of the whole path.

    Over a whole window of a market the unsigned turn is about 10 pi: there the distances to pi and to other constants have one
    and the same order. Over two angles the usual turn is near pi, and the controls stand equally far on both sides of it.
    """
    out = turn_geometry(steps[-LAST:])
    out[4] = turn_geometry(steps)[4]
    return out


@njit(cache=True)
def log_tortuosity(steps):
    """log(arc length / chord length), capped at log(1e6) for closed paths.

    At zero total length the ratio is undefined, not straight or a reversal.
    """
    if not np.isfinite(steps).all():
        return np.nan
    length = 0.
    chord = np.zeros(steps.shape[1])
    for step in steps:
        length += math.sqrt((step * step).sum())
        chord += step
    if length == 0.:
        return np.nan
    ratio = length / max(math.sqrt((chord * chord).sum()), length * 1e-6)
    return math.log(max(1., ratio))


@njit(cache=True)
def normalized_steps(x, width=4):
    """Four-bar flow steps with per-axis RMS within the observed window."""
    n = len(x) // width
    steps = np.zeros((n, x.shape[1]))
    for c in range(x.shape[1]):
        for i in range(n):
            steps[i, c] = x[i * width:(i + 1) * width, c].sum()
        rms = math.sqrt((steps[:, c] ** 2).mean())
        if rms > 0.:
            steps[:, c] /= rms
    return steps


@njit(cache=True)
def swing_ratios(path):
    """Latest confirmed alternating extrema, then the current opposite leg.

    A pivot needs two bars on each side inside this window; same-type pivots
    collapse to the more extreme point. No endpoint or unconfirmed pivot is
    used as the prior impulse. Price ratios can exceed 1 (extensions).
    """
    out = np.full(8, np.nan)
    if len(path) < 7 or not np.isfinite(path).all():
        return out
    previous, pivot, kind = -1, -1, 0
    for i in range(2, len(path) - 2):
        v = path[i]
        high, low = True, True
        for j in (i - 2, i - 1, i + 1, i + 2):
            high = high and v > path[j]
            low = low and v < path[j]
        if not high and not low:
            continue
        sign = 1 if high else -1
        if sign == kind:
            if sign * (v - path[pivot]) > 0.:
                pivot = i
        else:
            previous, pivot, kind = pivot, i, sign
    if previous < 0:
        return out
    impulse = path[pivot] - path[previous]
    correction = path[-1] - path[pivot]
    if impulse == 0. or correction * impulse >= 0.:
        return out
    price = abs(correction / impulse)
    age = len(path) - 1 - pivot
    time_ratio = age / (pivot - previous)
    phi = (1. + math.sqrt(5.)) / 2.
    out[0], out[1] = price, time_ratio
    if price <= 1.:                                                              # beyond the impulse there is no level: both distances would be the ratio itself
        out[2] = min(abs(price - .236), abs(price - .382), abs(price - .618), abs(price - .786))
        out[3] = min(abs(price - .2), abs(price - .4), abs(price - .6), abs(price - .8))
    # Relative distances make short and long durations comparable; matched
    # numbers of candidate durations avoid giving one family more chances.
    fib, placebo = 1e100, 1e100
    for a, b in zip((3, 5, 8, 13, 21, 34, 55), (4, 7, 10, 16, 24, 36, 54)):
        fib = min(fib, abs(age / a - 1.))
        placebo = min(placebo, abs(age / b - 1.))
    out[4], out[5] = fib, placebo
    out[6] = min(abs(price - 1. / phi), abs(price - phi))
    out[7] = min(abs(price - .5), abs(price - 2.))
    return out


@njit(cache=True)
def graph_dimension(path):
    """Finite-scale box-count slope of the piecewise-linear price/time graph.

    Normalize axes separately, use 4, 8, 16 boxes per axis. This is a roughness
    proxy, NOT an estimate of an exact infinite-scale Hausdorff dimension.
    """
    if len(path) < 17 or not np.isfinite(path).all():
        return np.nan
    n = len(path)
    span = path.max() - path.min()
    if span == 0.:
        return 1.
    y = (path - path.min()) / span
    counts = np.zeros(3)
    for k in range(3):
        bins = 4 * (2 ** k)
        for column in range(bins):
            # Include interpolated values at column boundaries. The graph
            # is connected within the column so all boxes between min/max
            # are crossed, not just boxes containing sampled vertices.
            a, b = column * (n - 1) / bins, (column + 1) * (n - 1) / bins
            ia, ib = int(a), int(b)
            ya = y[ia] + (a - ia) * (y[min(ia + 1, n - 1)] - y[ia])
            yb = y[ib] + (b - ib) * (y[min(ib + 1, n - 1)] - y[ib])
            lo, hi = min(ya, yb), max(ya, yb)
            for i in range(ia + 1, ib + 1):
                lo, hi = min(lo, y[i]), max(hi, y[i])
            low = min(bins - 1, max(0, int(math.floor(lo * bins + 1e-10))))
            high = min(bins - 1, max(low, int(math.ceil(hi * bins - 1e-10)) - 1))
            counts[k] += high - low + 1
    # Equally spaced log scales: regression slope equals endpoint slope.
    return (math.log(counts[2]) - math.log(counts[0])) / math.log(4.)


@njit(cache=True)
def _distance(path, a, b, lag):
    d2 = 0.
    for j in range(3):
        d = path[a - j * lag] - path[b - j * lag]
        d2 += d * d
    return math.sqrt(d2)


@njit(cache=True)
def _nearest(path, at, lag, horizon, eps):
    """Earlier vector including its outcome must not overlap query vector."""
    best, nearest = math.inf, -1
    for i in range(2 * lag, at - 2 * lag - horizon):
        d = _distance(path, at, i, lag)
        if eps < d < best:
            best, nearest = d, i
    return nearest, best


@njit(cache=True)
def delay_dynamics(path, lag=4, horizon=4):
    """3D delay vectors of price, fixed lag and finite four-bar evolution.

    Analog forecast and neighbor distance in units of RMS price moves.
    Mean log divergence per bar of nonoverlapping historical pairs, sampled
    every four bars; a finite-window Lyapunov-like statistic, not proof of
    deterministic chaos. All pair outcomes are strictly inside the window.
    """
    out = np.full(3, np.nan)
    if len(path) < 4 * lag + 2 * horizon + 9 or not np.isfinite(path).all():
        return out
    moves = np.diff(path)
    rms = math.sqrt((moves ** 2).mean())
    if rms == 0.:
        return out
    eps = rms * 1e-8
    at = len(path) - 1
    neighbor, distance = _nearest(path, at, lag, horizon, -1.)
    if neighbor >= 0:
        out[0] = (path[neighbor + horizon] - path[neighbor]) / rms
        out[1] = distance / rms
    growth, pairs = 0., 0
    for t in range(4 * lag + horizon + 1, len(path) - horizon, 4):
        neighbor, before = _nearest(path, t, lag, horizon, eps)
        if neighbor < 0:
            continue
        after = _distance(path, t + horizon, neighbor + horizon, lag)
        if after > eps:
            growth += math.log(after / before) / horizon
            pairs += 1
    if pairs >= 4:
        out[2] = growth / pairs
    return out


@njit(cache=True)
def shannon_sign_entropy(move):
    """Normalized Shannon entropy of up, flat, down (flat within 0.1 RMS)."""
    if len(move) == 0 or not np.isfinite(move).all():
        return np.nan
    band = .1 * math.sqrt((move ** 2).mean())
    counts = np.zeros(3)
    for v in move:
        counts[0 if v < -band else 2 if v > band else 1] += 1
    entropy = 0.
    for count in counts:
        if count:
            p = count / len(move)
            entropy -= p * math.log(p)
    return entropy / math.log(3.)
