"""Signals of the widely known trading methods that had never been run here: delta, open interest, Fibonacci, fractals, figures, indicators.

Every method is a function of ``Frame`` (closed bars) that returns signals. A signal belongs to a bar ``i`` and uses nothing
after the close of ``i``; swings count only from the bar that confirms them. Columns of a signal:

    i, side      bar and direction
    stop, goal   the method's own stop price and own target price (NaN: the method has none)
    points       up to six (bar, price) pairs the method was read from, for drawing; unused ones are NaN

The parameters are the ones the methods are taught with; none was fitted here.
"""
from __future__ import annotations

from functools import cached_property, partial

import numpy as np

from . import data, levels as lv
from .engine import njit

POINTS = 6
REVERSAL = 2.0                      # a zigzag swing is confirmed by a move of this many ATR against it
LEG = 5.0                           # ATR a leg must have for Fibonacci's constructions
ALIVE = 200                         # bars a construction stays valid
RATIOS = {"FIB_382": .382, "FIB_500": .5, "FIB_618": .618, "FIB_786": .786}
CIRCLES = {"FIB_CIRCLE_382": .382, "FIB_CIRCLE_618": .618, "FIB_CIRCLE_1000": 1.0}
FANS = {"FIB_FAN_382": .382, "FIB_FAN_618": .618}
COUNTS = (13, 21, 34, 55)
HARMONIC = {"GARTLEY": (.568, .668, .786), "BAT": (.332, .55, .886), "BUTTERFLY": (.736, .836, 1.27), "CRAB": (.332, .668, 1.618)}   # B of XA from, to; D of XA


# ------------------------------------------------------------------ arithmetic on bars

def before(x, k=1):
    out = np.full(len(x), np.nan)
    out[k:] = x[:-k] if k else x
    return out


def windows(x, k, f):
    """``f`` over the last ``k`` values, the present one included."""
    out = np.full(len(x), np.nan)
    if len(x) >= k:
        out[k - 1:] = f(np.lib.stride_tricks.sliding_window_view(x, k), axis=1)
    return out


def highest(x, k):
    return windows(x, k, np.max)


def lowest(x, k):
    return windows(x, k, np.min)


def sma(x, k):
    return windows(x, k, np.mean)


def zscore(x, k=50):
    """Against the ``k`` values BEFORE it."""
    mean, sd = before(windows(x, k, np.mean)), before(windows(x, k, np.std))
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(sd > 0, (x - mean) / sd, np.nan)


@njit(cache=True)
def smooth(x, a):
    """Exponential mean with weight ``a``; starts at the first finite value and holds over missing ones."""
    out, y = np.full(len(x), np.nan), np.nan
    for i in range(len(x)):
        if x[i] == x[i]:
            y = x[i] if y != y else y + a * (x[i] - y)
        out[i] = y
    return out


def ema(x, k):
    out = smooth(np.asarray(x, "f8"), 2 / (k + 1))
    out[:3 * k] = np.nan                                     # its start is still the first value
    return out


def wilder(x, k):
    out = smooth(np.asarray(x, "f8"), 1 / k)
    out[:5 * k] = np.nan
    return out


def rises(x, y):
    """``x`` closes above ``y`` and did not one bar earlier."""
    y = np.broadcast_to(np.asarray(y, "f8"), x.shape)
    with np.errstate(invalid="ignore"):
        return (x > y) & (before(x) <= before(y))


def falls(x, y):
    return rises(-x, -np.broadcast_to(np.asarray(y, "f8"), x.shape))


def once(mask):
    """Only the first bar of every run."""
    return mask & ~np.r_[False, mask[:-1]]


@njit(cache=True)
def _zigzag(h, l, atr, k):
    """Alternating swings: (bar, price, side +1 top, bar that confirmed it)."""
    n = len(h)
    bar, price, side, known = np.empty(n, np.int64), np.empty(n), np.empty(n, np.int64), np.empty(n, np.int64)
    m, way = 0, 0
    top, low, it, il = h[0], l[0], 0, 0
    for i in range(1, n):
        a = atr[i] * k
        if not a > 0:
            continue
        if way >= 0 and h[i] > top:
            top, it = h[i], i
        if way <= 0 and l[i] < low:
            low, il = l[i], i
        if way >= 0 and it < i and top - l[i] >= a:
            bar[m], price[m], side[m], known[m] = it, top, 1, i
            m += 1
            way, low, il = -1, l[i], i
            for j in range(it + 1, i):
                if l[j] < low:
                    low, il = l[j], j
        elif way <= 0 and il < i and h[i] - low >= a:
            bar[m], price[m], side[m], known[m] = il, low, -1, i
            m += 1
            way, top, it = 1, h[i], i
            for j in range(il + 1, i):
                if h[j] > top:
                    top, it = h[j], j
    return bar[:m], price[:m], side[:m], known[:m]


@njit(cache=True)
def _touch(h, l, side, level, slope, origin, first, until, kill, known):
    """First bar at which the price comes back to a (sloping) line; -1 when it passed ``kill`` before, or came before ``known``."""
    out = np.full(len(side), -1)
    for k in range(len(side)):
        s = side[k]
        for j in range(first[k], min(len(h), until[k])):
            if (h[j] > kill[k]) if s > 0 else (l[j] < kill[k]):
                break
            y = level[k] + slope[k] * (j - origin[k])
            if (l[j] <= y) if s > 0 else (h[j] >= y):
                if j >= known[k]:
                    out[k] = j
                break
    return out


@njit(cache=True)
def _through(c, side, level, first, until, kill):
    """First bar that CLOSES beyond ``level`` in the direction ``side``; -1 when one closed beyond ``kill`` before."""
    out = np.full(len(side), -1)
    for k in range(len(side)):
        s = side[k]
        for j in range(first[k], min(len(c), until[k])):
            if (c[j] - kill[k]) * s < 0:
                break
            if (c[j] - level[k]) * s > 0:
                out[k] = j
                break
    return out


@njit(cache=True)
def _circle(h, l, side, ia, a, ib, b, known, radius, until):
    """First bar that reaches the circle round the end of a leg. The leg's length in bars and its height are one unit each;
    the price must have come back by at least a fifth of the radius, and not further than the start of the leg."""
    out = np.full(len(side), -1)
    for k in range(len(side)):
        s, wide, tall = side[k], ib[k] - ia[k], abs(b[k] - a[k])
        for j in range(ib[k] + 1, min(len(h), until[k])):
            x = (j - ib[k]) / wide
            y = (b[k] - l[j]) / tall if s > 0 else (h[j] - b[k]) / tall
            if ((h[j] > b[k]) if s > 0 else (l[j] < b[k])) or y > 1 or x > radius:
                break
            if x * x + y * y >= radius * radius:
                if j >= known[k] and y >= .2 * radius:
                    out[k] = j
                break
    return out


@njit(cache=True)
def _supertrend(h, l, c, atr, k):
    way, line = np.zeros(len(c), np.int64), np.full(len(c), np.nan)
    w, y = 0, np.nan
    for i in range(len(c)):
        if not atr[i] > 0:
            continue
        mid = (h[i] + l[i]) / 2
        up, dn = mid - k * atr[i], mid + k * atr[i]
        if w == 0:
            w, y = 1, up
        elif w > 0:
            y = max(y, up)
            if c[i] < y:
                w, y = -1, dn
        else:
            y = min(y, dn)
            if c[i] > y:
                w, y = 1, up
        way[i], line[i] = w, y
    return way, line


@njit(cache=True)
def _parabolic(h, l, step, most):
    way, line = np.zeros(len(h), np.int64), np.full(len(h), np.nan)
    w, y, far, a = 1, l[0], h[0], step
    for i in range(1, len(h)):
        y += a * (far - y)
        if w > 0:
            y = min(y, l[i - 1], l[max(i - 2, 0)])
            if l[i] < y:
                w, y, far, a = -1, far, l[i], step
            elif h[i] > far:
                far, a = h[i], min(a + step, most)
        else:
            y = max(y, h[i - 1], h[max(i - 2, 0)])
            if h[i] > y:
                w, y, far, a = 1, far, h[i], step
            elif l[i] < far:
                far, a = l[i], min(a + step, most)
        way[i], line[i] = w, y
    return way, line


@njit(cache=True)
def _heikin(o, h, l, c):
    way, y = np.zeros(len(c), np.int64), (o[0] + c[0]) / 2
    for i in range(len(c)):
        close = (o[i] + h[i] + l[i] + c[i]) / 4
        way[i] = 1 if close > y else -1
        y = (y + close) / 2
    return way


@njit(cache=True)
def _runs(way):
    """Length of the run of equal values each bar ends."""
    out = np.ones(len(way), np.int64)
    for i in range(1, len(way)):
        if way[i] == way[i - 1]:
            out[i] = out[i - 1] + 1
    return out


# ------------------------------------------------------------------ the bars and what is read from them

def pack(i, side, stop, goal=None, points=()):
    """Signals in order of their bars; those without a bar, a stop, or with it on the wrong side are left out by the caller's masks."""
    i, side = np.asarray(i, "i8"), np.asarray(side, "i8")
    xy = np.full((len(i), POINTS, 2), np.nan)
    for k, (x, y) in enumerate(points):
        xy[:, k, 0], xy[:, k, 1] = x, y
    out = {"i": i, "side": side, "stop": np.broadcast_to(np.asarray(stop, "f8"), i.shape), "goal": np.broadcast_to(np.nan if goal is None else np.asarray(goal, "f8"), i.shape), "points": xy}
    ok = i >= 0
    order = np.flatnonzero(ok)[np.argsort(i[ok], kind="stable")]
    return {k: v[order] for k, v in out.items()}


class Frame:
    def __init__(self, m, width):
        self.m, self.width = m, width
        self.b = b = data.resample(m, width)
        self.o, self.h, self.l, self.c, self.v, self.t = (b[k] for k in ("o", "h", "l", "c", "v", "t"))
        self.n = len(self.c)
        self.atr = lv.atr(b)
        self.day = self.t // data.DAY
        self.close_row = b["i1"] - 1

    @cached_property
    def low10(self):
        return lowest(self.l, 10)

    @cached_property
    def high10(self):
        return highest(self.h, 10)

    @cached_property
    def delta(self):
        return self.b["buy"] - self.b["sell"]

    @cached_property
    def delta_z(self):
        return zscore(self.delta)

    @cached_property
    def cvd(self):
        return np.cumsum(np.nan_to_num(self.delta))

    @cached_property
    def oi(self):
        """Open interest known at the open of the last minute of the bar."""
        return self.m["oi"][self.close_row]

    @cached_property
    def oi_move(self):
        """Change over four bars against the fifty changes before it."""
        return zscore(np.log(self.oi) - np.log(before(self.oi, 4)))

    @cached_property
    def move4(self):
        return (self.c - before(self.c, 4)) / (2 * self.atr)          # four bars of a random walk go about two bar ranges

    @cached_property
    def swings(self):
        """Tops and bottoms that are the extreme of three bars on both sides: (bar, side); known three bars later."""
        w = 3
        i = np.arange(w, self.n - w)
        near = [d for d in range(-w, w + 1) if d]
        top = np.all([self.h[i] > self.h[i + d] for d in near], 0)
        low = np.all([self.l[i] < self.l[i + d] for d in near], 0)
        return i[top], i[low], w

    @cached_property
    def fractals(self):
        """Last known fractal of Williams (five bars) above and below at each bar, and the bar it stands on."""
        i = np.arange(2, self.n - 2)
        up = np.all([self.h[i] > self.h[i + d] for d in (-2, -1, 1, 2)], 0)
        dn = np.all([self.l[i] < self.l[i + d] for d in (-2, -1, 1, 2)], 0)
        out = []
        for bars, price in ((i[up], self.h), (i[dn], self.l)):
            k = np.searchsorted(bars + 2, np.arange(self.n), side="right") - 1
            at = np.where(k >= 0, bars[np.maximum(k, 0)] if len(bars) else -1, -1)
            out += [np.where(at >= 0, price[at], np.nan), at]
        return out

    @cached_property
    def alligator(self):
        mid = (self.h + self.l) / 2
        return tuple(before(wilder(mid, k), d) for k, d in ((13, 8), (8, 5), (5, 3)))

    @cached_property
    def zigzag(self):
        return _zigzag(self.h, self.l, self.atr, REVERSAL)

    def chain(self, k):
        """The last ``k`` swings at the moment the newest is confirmed: bars, prices (rows: chains, oldest swing first), side of the newest, known."""
        bar, price, side, known = self.zigzag
        q = np.arange(k - 1, len(bar))
        take = q[:, None] - np.arange(k - 1, -1, -1)
        return bar[take], price[take], side[q], known[q]

    @cached_property
    def legs(self):
        """Legs of at least ``LEG`` ATR: start, end, direction, bar from which the end is known."""
        x, p, side, known = self.chain(2)
        ok = np.abs(p[:, 1] - p[:, 0]) >= LEG * self.atr[known]
        return x[ok, 0], p[ok, 0], x[ok, 1], p[ok, 1], side[ok], known[ok]

    @cached_property
    def yesterday(self):
        """High, low and close of the finished UTC day before each bar's own (daily bars: NaN)."""
        d = data.resample(self.m, 1440)
        k = np.searchsorted(d["t"], self.day * data.DAY - data.DAY)
        k = np.minimum(k, len(d["t"]) - 1)
        ok = d["t"][k] == self.day * data.DAY - data.DAY
        return tuple(np.where(ok, d[q][k], np.nan) for q in ("h", "l", "c"))

    @cached_property
    def rsi(self):
        return self.strength(14)

    def strength(self, k):
        d = np.diff(self.c, prepend=self.c[0])
        up, dn = wilder(np.maximum(d, 0), k), wilder(np.maximum(-d, 0), k)
        with np.errstate(invalid="ignore", divide="ignore"):
            return 100 * up / (up + dn)

    @cached_property
    def macd(self):
        line = ema(self.c, 12) - ema(self.c, 26)
        return line, ema(line, 9)

    # ---- signals

    def both(self, up, dn, stop_up=None, stop_dn=None, goal_up=None, goal_dn=None, points=()):
        """Signals of two masks; the own stop defaults to the extreme of the last ten bars. A bar that says both says nothing."""
        up, dn = up & ~dn, dn & ~up
        i = np.flatnonzero(up | dn)
        s = np.where(up[i], 1, -1)

        def side(a, b, other):
            a, b = (np.broadcast_to(np.asarray(other if x is None else x, "f8"), up.shape)[i] for x, other in ((a, other[0]), (b, other[1])))
            return np.where(s > 0, a, b)
        return pack(i, s, side(stop_up, stop_dn, (self.low10, self.high10)), side(goal_up, goal_dn, (np.nan, np.nan)),
                    [tuple(np.where(s > 0, np.broadcast_to(u, up.shape)[i], np.broadcast_to(d, up.shape)[i]) for u, d in p) for p in points])


# ------------------------------------------------------------------ methods

METHODS = {}


def method(*names, family):
    def keep(f):
        for name in names:
            METHODS[f"{family}_{name}"] = f
        return f
    return keep


def divergence(x, series, hidden=False):
    """Two neighbouring swings of the price, 5 to 60 bars apart, that ``series`` does not confirm (hidden: that it exceeds)."""
    tops, lows, w = x.swings
    parts = []
    for bars, price, s in ((lows, x.l, 1), (tops, x.h, -1)):
        a, b = bars[:-1], bars[1:]
        beyond, more = (price[b] - price[a]) * s, (series[b] - series[a]) * s
        ok = (b - a >= 5) & (b - a <= 60) & ((beyond > 0) & (more < 0) if hidden else (beyond < 0) & (more > 0)) & np.isfinite(series[a] + series[b])
        a, b = a[ok], b[ok]
        far = np.array([x.h[p:q + 1].max() if s > 0 else x.l[p:q + 1].min() for p, q in zip(a, b)], "f8")
        parts.append(pack(b + w, np.full(len(b), s), price[b], far, [(a, price[a]), (b, price[b])]))
    return join(parts)


def join(parts):
    out = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
    order = np.argsort(out["i"], kind="stable")
    return {k: v[order] for k, v in out.items()}


@method("DIVERGENCE", family="DELTA")
def delta_divergence(x):
    """A lower low of the price with a higher low of the cumulative delta: long. Mirrored: short."""
    return divergence(x, x.cvd)


@method("HIDDEN", family="DELTA")
def delta_hidden(x):
    """A higher low of the price although more was sold than at the low before: long."""
    return divergence(x, x.cvd, True)


@method("ABSORB", family="DELTA")
def delta_absorption(x):
    """Delta of more than 2 deviations that moved the price by less than a quarter of an ATR, or the other way: against the delta."""
    body = x.c - x.o
    with np.errstate(invalid="ignore"):
        return x.both((x.delta_z <= -2) & (body >= -.25 * x.atr), (x.delta_z >= 2) & (body <= .25 * x.atr), x.l, x.h)


@method("CLIMAX", family="DELTA")
def delta_climax(x):
    """Delta of more than 3 deviations in a bar of more than two ATR at the extreme of 20 bars: against it."""
    with np.errstate(invalid="ignore"):
        big = x.h - x.l >= 2 * x.atr
        return x.both((x.delta_z <= -3) & big & (x.l <= lowest(x.l, 20)), (x.delta_z >= 3) & big & (x.h >= highest(x.h, 20)), x.l, x.h)


@method("IMPULSE", family="DELTA")
def delta_impulse(x):
    """Delta of more than 2 deviations that moved the price by more than half an ATR: with it."""
    body = x.c - x.o
    with np.errstate(invalid="ignore"):
        return x.both((x.delta_z >= 2) & (body >= .5 * x.atr), (x.delta_z <= -2) & (body <= -.5 * x.atr), x.l, x.h)


@method("FLIP", family="DELTA")
def delta_flip(x):
    """The cumulative delta crosses its mean of 21 bars."""
    line = ema(x.cvd, 21)
    there = np.isfinite(x.delta)
    return x.both(rises(x.cvd, line) & there, falls(x.cvd, line) & there)


def breakout(x, k=20):
    with np.errstate(invalid="ignore"):
        return x.c > before(highest(x.h, k)), x.c < before(lowest(x.l, k))


@method("BREAK", family="DELTA")
def delta_breakout(x):
    """A close beyond 20 bars while the cumulative delta is beyond its 20 bars too: with it."""
    up, dn = breakout(x)
    with np.errstate(invalid="ignore"):
        return x.both(once(up) & (x.cvd > before(highest(x.cvd, 20))), once(dn) & (x.cvd < before(lowest(x.cvd, 20))))


@method("FALSEBREAK", family="DELTA")
def delta_false_breakout(x):
    """A close beyond 20 bars on a delta of the other sign: against it."""
    up, dn = breakout(x)
    return x.both(once(dn) & (x.delta > 0), once(up) & (x.delta < 0), x.l, x.h)


@method("SERIES", family="DELTA")
def delta_series(x):
    """The fifth bar in a row with delta of one sign: with it."""
    run = _runs(np.sign(np.nan_to_num(x.delta)).astype("i8"))
    return x.both((run == 5) & (x.delta > 0), (run == 5) & (x.delta < 0))


@method("NEW", family="OI")
def oi_new(x):
    """Price and open interest both rose or fell-and-rose: new positions with the move. With it."""
    with np.errstate(invalid="ignore"):
        return x.both(once((x.move4 >= 1) & (x.oi_move >= 1)), once((x.move4 <= -1) & (x.oi_move >= 1)))


@method("COVER", family="OI")
def oi_cover(x):
    """The price moved while open interest fell: positions were closed, nobody new. Against it."""
    with np.errstate(invalid="ignore"):
        return x.both(once((x.move4 <= -1) & (x.oi_move <= -1)), once((x.move4 >= 1) & (x.oi_move <= -1)))


@method("FLUSH", family="OI")
def oi_flush(x):
    """Open interest fell by more than 3 deviations in a move of more than twice the usual: forced closing. Against it."""
    with np.errstate(invalid="ignore"):
        return x.both(once((x.move4 <= -2) & (x.oi_move <= -3)), once((x.move4 >= 2) & (x.oi_move <= -3)))


@method("COIL", family="OI")
def oi_coil(x):
    """Open interest grew by more than 1.5 deviations in 12 bars within a narrow range; the close that leaves the range, with it."""
    top, low = highest(x.h, 12), lowest(x.l, 12)
    with np.errstate(invalid="ignore"):
        coiled = before(((zscore(np.log(x.oi) - np.log(before(x.oi, 12))) >= 1.5) & (top - low <= 4 * x.atr)).astype("f8")) > 0
        return x.both(coiled & (x.c > before(top)), coiled & (x.c < before(low)), before(low), before(top), x.c + (before(top) - before(low)), x.c - (before(top) - before(low)))


@method("BREAK", family="OI")
def oi_breakout(x):
    """A close beyond 20 bars while open interest grows: with it."""
    up, dn = breakout(x)
    with np.errstate(invalid="ignore"):
        return x.both(once(up) & (x.oi_move >= 1), once(dn) & (x.oi_move >= 1))


@method("FALSEBREAK", family="OI")
def oi_false_breakout(x):
    """A close beyond 20 bars while open interest falls: against it."""
    up, dn = breakout(x)
    with np.errstate(invalid="ignore"):
        return x.both(once(dn) & (x.oi_move <= -1), once(up) & (x.oi_move <= -1), x.l, x.h)


@method("DIVERGENCE", family="OI")
def oi_divergence(x):
    """A new top or bottom of the price with less open interest than at the one before: against the move."""
    tops, lows, w = x.swings
    parts = []
    for bars, price, s in ((lows, x.l, 1), (tops, x.h, -1)):
        a, b = bars[:-1], bars[1:]
        ok = (b - a >= 5) & (b - a <= 60) & ((price[b] - price[a]) * s < 0) & (x.oi[b] < x.oi[a])
        a, b = a[ok], b[ok]
        parts.append(pack(b + w, np.full(len(b), s), price[b], None, [(a, price[a]), (b, price[b])]))
    return join(parts)


@method("DELTA", family="OI")
def oi_and_delta(x):
    """Price, delta and open interest agree, each by more than a deviation: with them."""
    with np.errstate(invalid="ignore"):
        d = zscore(x.cvd - before(x.cvd, 4))
        return x.both(once((x.move4 >= 1) & (x.oi_move >= 1) & (d >= 1)), once((x.move4 <= -1) & (x.oi_move >= 1) & (d <= -1)))


@method("TRAP", family="OI")
def oi_trap(x):
    """Aggressive buyers opened positions (delta and open interest up by more than a deviation) and the price did not rise: short."""
    with np.errstate(invalid="ignore"):
        d = zscore(x.cvd - before(x.cvd, 4))
        return x.both(once((x.move4 >= 0) & (x.oi_move >= 1) & (d <= -1)), once((x.move4 <= 0) & (x.oi_move >= 1) & (d >= 1)), lowest(x.l, 4), highest(x.h, 4))


def funding_rank(x):
    """At bars with a settlement: the share of the 90 settlements before it that were lower; elsewhere NaN."""
    rows = np.flatnonzero(np.isfinite(x.m["funding"]))
    rate, out = x.m["funding"][rows], np.full(x.n, np.nan)
    if len(rate) > 90:
        past = np.lib.stride_tricks.sliding_window_view(rate, 91)
        rank = ((past[:, :-1] < past[:, -1:]).mean(1) + (past[:, :-1] <= past[:, -1:]).mean(1)) / 2
        bar = np.searchsorted(x.b["i1"], rows[90:], side="right")
        ok = bar < x.n
        ok[ok] &= x.b["i0"][bar[ok]] <= rows[90:][ok]
        out[bar[ok]] = rank[ok]                                       # several in one bar: the last
    return out


@method("FUNDING", family="OI")
def funding_extreme(x):
    """Funding above (below) 95 % of the last 90 settlements: against those who pay."""
    r = funding_rank(x)
    with np.errstate(invalid="ignore"):
        return x.both(r <= .05, r >= .95)


@method("FUNDING_GROWS", family="OI")
def funding_with_oi(x):
    """The same while open interest is higher than three days before."""
    r, k = funding_rank(x), max(3 * 1440 // x.width, 1)
    with np.errstate(invalid="ignore"):
        more = x.oi > before(x.oi, k)
        return x.both((r <= .05) & more, (r >= .95) & more)


@method("BASIS", family="OI")
def basis_extreme(x):
    """The perpetual's premium to the index is more than 2.5 deviations from usual: against it."""
    z = zscore(x.m["basis"][x.close_row])
    with np.errstate(invalid="ignore"):
        return x.both(once(z <= -2.5), once(z >= 2.5))


# ---- Fibonacci

def retracement(x, value):
    """First return of the price to ``value`` of a leg: with the leg. Stop at its start, target its end."""
    ia, a, ib, b, s, known = x.legs
    level = b - value * (b - a)
    i = _touch(x.h, x.l, s, level, np.zeros(len(s)), ib, ib + 1, ib + ALIVE, b, known)
    return pack(i, s, a, b, [(ia, a), (ib, b), (i, level)])


def fan(x, value):
    """First return to the line from the start of a leg through its retracement ``value`` under the end."""
    ia, a, ib, b, s, known = x.legs
    at = b - value * (b - a)
    slope = (at - a) / (ib - ia)
    i = _touch(x.h, x.l, s, at, slope, ib, ib + 1, ib + ALIVE, b, known)
    y = at + slope * (i - ib)
    return pack(i, s, a, b, [(ia, a), (ib, b), (i, y)])


def circle(x, value):
    """First contact with the circle of ``value`` legs round the end of a leg."""
    ia, a, ib, b, s, known = x.legs
    i = _circle(x.h, x.l, s, ia, a, ib, b, known, value, ib + ALIVE)
    q = np.maximum(i, 0)
    return pack(i, s, a, b, [(ia, a), (ib, b), (i, np.where(s > 0, x.l[q], x.h[q]))])


def extension(x, value):
    """The price reached ``value`` of the first leg, measured from the end of its correction: against it."""
    p, y, s, known = x.chain(3)                                        # start, end, correction; s: side of the correction's swing
    tall = np.abs(y[:, 1] - y[:, 0])
    way = -s                                                           # direction of the first leg (its correction ends on the other side)
    ok = (tall >= LEG * x.atr[known]) & ((y[:, 2] - y[:, 0]) * way > 0)
    p, y, way, known, tall = p[ok], y[ok], way[ok], known[ok], tall[ok]
    level = y[:, 2] + way * value * tall
    i = _touch(x.h, x.l, -way, level, np.zeros(len(way)), p[:, 2], p[:, 2] + 1, p[:, 2] + ALIVE, y[:, 2], known)
    return pack(i, -way, level + way * .25 * tall, level - way * .382 * np.abs(level - y[:, 2]), [(p[:, k], y[:, k]) for k in range(3)] + [(i, level)])


def time_zone(x, value):
    """``value`` (several) bars after a swing, while no newer one is confirmed: against the move made since."""
    bar, price, side, known = x.zigzag
    after = np.r_[known[1:], x.n]
    parts = []
    for count in value:
        i = bar + count
        ok = (i >= known) & (i < after) & (i < x.n)
        j = i[ok]
        s = side[ok]                                                  # after a top the price fell: long
        fine = (x.c[j] - price[ok]) * s < 0
        parts.append(pack(j[fine], s[fine], np.where(s[fine] > 0, x.low10[j[fine]], x.high10[j[fine]]), price[ok][fine], [(bar[ok][fine], price[ok][fine])]))
    return join(parts)


for _names, _f in ((RATIOS, retracement), (CIRCLES, circle), (FANS, fan), ({"FIB_EXT_1272": 1.272, "FIB_EXT_1618": 1.618}, extension), ({"FIB_TIME": COUNTS}, time_zone)):
    for _name, _r in _names.items():
        METHODS[_name] = partial(_f, value=_r)
