"""What the clusters of a bar show: the set-ups of footprint trading as rules, each on closed bars only.

Written for the long side; the short side is the long side of the bars turned upside down (``flip``). ``usual`` is the mean of
the fifty bars before (volume of a level: of the bar itself). Every set-up names the bar that completes it, the price its stop
belongs behind, and what is drawn on the chart.

``ABSORB``   absorption: takers sold heavily in the lowest third of the bar (net at least the usual delta, half of all selling of the
             bar), the lower tail is at least 40 % of the bar, and it closed above its largest cluster (POC). Stop: the low.
``STACK3``   three or more levels on top of each other where buying was at least 3 times the selling one level lower. A LIMIT order
``STACK4``   at the upper border of the zone waits for the first return (``WAIT`` bars). Stop: the lower border. 4: 4 times.
``EXHAUST``  a new low of twenty bars on drying volume (the lowest level at most a fifth of an ordinary one, each of the next two larger)
             while the selling was already weaker than in one of the five bars before; entry when a bar closes back above
             the broken low, at most three bars later. Stop: the lowest price since.
``DIVERGE``  the bar closed lower, but takers bought (delta at least the usual one). Stop: the low.
``UNFIN``    unfinished auction above: a top (higher than three bars on both sides) whose highest level traded on BOTH sides; when the price has
             closed one usual bar height below it, within 24 bars and without having been back: long, target that top. Stop: the lowest price since.
``TRAPPED``  sellers trapped: heavy selling in the lowest third of a bar that closed in its lower half, and the next bar closes above the
             whole body of it. Stop: the lower of both lows.
``POCSIDE``  control: POC in the lowest third, the close in the upper half and above the open, more buying than selling. Stop: the low.
"""
from __future__ import annotations

import numpy as np

from .engine import njit

USUAL, RECENT, WAIT, RETURN, BACK, SWING, WITHIN = 50, 20, 48, 24, 3, 3, 5
TAIL, HALF, THIN = .4, .5, .2
SETUPS = ("ABSORB", "STACK3", "STACK4", "EXHAUST", "DIVERGE", "UNFIN", "TRAPPED", "POCSIDE")
RESTING = ("STACK3", "STACK4")


@njit(cache=True)
def _reversed(ends, x):
    out, a = np.empty_like(x), 0
    for e in ends:
        for k in range(a, e):
            out[k] = x[e - 1 - (k - a)]
        a = e
    return out


def flip(b):
    n = np.diff(np.r_[0, b["ends"]])
    return dict(b, o=-b["o"], h=-b["l"], l=-b["h"], c=-b["c"], buy=b["sell"], sell=b["buy"], first=-(b["first"] + n),
                buys=_reversed(b["ends"], b["sells"]), sells=_reversed(b["ends"], b["buys"]))


@njit(cache=True)
def _ladders(ends, buys, sells, ratio):
    """Per bar: level of the POC, net selling and gross selling of the lowest third, the longest stack (first level, levels),
    volumes of the three lowest levels, bought and sold at the highest one, levels."""
    n = len(ends)
    out = np.zeros((n, 11))
    a = 0
    for i in range(n):
        e = ends[i]
        k = e - a
        best, at, total = -1.0, 0, 0.0
        for q in range(k):
            v = buys[a + q] + sells[a + q]
            total += v
            if v > best:
                best, at = v, q
        third = max(1, k // 3)
        sold, bought = 0.0, 0.0
        for q in range(third):
            sold += sells[a + q]
            bought += buys[a + q]
        least = .5 * total / k
        run, longest, where = 0, 0, 0
        for q in range(1, k):
            if buys[a + q] >= least and buys[a + q] >= ratio * sells[a + q - 1]:
                run += 1
                if run >= longest:
                    longest, where = run, q - run + 1
            else:
                run = 0
        out[i, 0], out[i, 1], out[i, 2], out[i, 3], out[i, 4] = at, sold - bought, sold, where, longest
        for q in range(min(3, k)):
            out[i, 5 + q] = buys[a + q] + sells[a + q]
        out[i, 8], out[i, 9], out[i, 10] = buys[e - 1], sells[e - 1], k
        a = e
    return out


def before(x, n=USUAL):
    """Mean of the ``n`` values before each one (NaN at the start)."""
    s = np.cumsum(np.r_[0.0, x])
    out = np.full(len(x), np.nan)
    out[n:] = (s[n:-1] - s[:-n - 1]) / n
    return out


def lowest(x, n):
    """Smallest of the ``n`` values before each one."""
    out = np.full(len(x), np.nan)
    if len(x) > n:
        out[n:] = np.lib.stride_tricks.sliding_window_view(x[:-1], n).min(1)
    return out


class Bars:
    """The bars of one side with everything the set-ups compare."""

    def __init__(self, b):
        self.b = b
        for k in ("o", "h", "l", "c", "buy", "sell", "t0", "t1", "step", "first"):
            setattr(self, k, b[k])
        x = _ladders(b["ends"], b["buys"], b["sells"], 3.0)
        self.levels = x[:, 10]
        self.poc, self.poc_top = (self.first + x[:, 0]) * self.step, (self.first + x[:, 0] + 1) * self.step
        self.poc_at = x[:, 0] / np.maximum(x[:, 10] - 1, 1)
        self.net_low, self.sold_low, self.thin = x[:, 1], x[:, 2], x[:, 5:8]
        self.top_buy, self.top_sell = x[:, 8], x[:, 9]
        self.stacks = {3: x[:, 3:5], 4: _ladders(b["ends"], b["buys"], b["sells"], 4.0)[:, 3:5]}
        self.delta, self.range = self.buy - self.sell, self.h - self.l
        self.usual_delta = np.sqrt(before(self.delta ** 2))
        self.usual_range = before(self.range)
        self.n = len(self.c)


def _pack(x, i, stop, goal=None, limit=None, lo=None, hi=None, bar=None):
    """``bar``: the bar the drawing belongs to; ``lo hi``: its zone."""
    i = np.asarray(i, "i8")
    nan = np.full(len(i), np.nan)
    ok = np.isfinite(x.usual_range[i]) & (x.usual_range[i] > 0) & np.isfinite(stop)
    z = {"i": i, "stop": stop, "goal": nan if goal is None else goal, "limit": nan if limit is None else limit,
         "lo": x.poc[i] if lo is None else lo, "hi": x.poc_top[i] if hi is None else hi, "bar": i if bar is None else np.asarray(bar, "i8")}
    return {k: v[ok] for k, v in z.items()}


def absorb(x):
    tail = np.minimum(x.o, x.c) - x.l
    k = np.flatnonzero((x.net_low >= x.usual_delta) & (x.sold_low >= HALF * x.sell) & (tail >= TAIL * x.range) & (x.range > 0) & (x.c > x.poc_top))
    return _pack(x, k, x.l[k])


def stack(x, ratio):
    s = x.stacks[ratio]
    lo, hi = (x.first + s[:, 0]) * x.step, (x.first + s[:, 0] + s[:, 1]) * x.step
    k = np.flatnonzero((s[:, 1] >= 3) & (x.c > hi))
    return _pack(x, k, lo[k], limit=hi[k], lo=lo[k], hi=hi[k])


@njit(cache=True)
def _regain(l, c, broken, new, most):
    """(bar of the close back above, lowest price since, bar of the new low) for each new low; a newer low takes the place of an older one."""
    out = []
    for i in np.flatnonzero(new):
        low = l[i]
        for j in range(i, min(len(c), i + most + 1)):
            if j > i and l[j] < low:                                             # this bar has its own turn if it qualifies
                low = l[j]
                if new[j]:
                    break
            if c[j] > broken[i]:
                out.append((j, low, i))
                break
    return out


def exhaust(x):
    level = lowest(x.l, RECENT)
    mean = (x.buy + x.sell) / np.maximum(x.levels, 1)
    weaker = -x.delta < -lowest(x.delta, WITHIN)
    new = (x.l < level) & (x.levels >= 6) & (x.thin[:, 0] <= THIN * mean) & (x.thin[:, 0] < x.thin[:, 1]) & (x.thin[:, 1] < x.thin[:, 2]) & weaker
    r = _regain(x.l, x.c, level, new, BACK)
    if not len(r):
        return _pack(x, [], np.empty(0))
    j, low, i = (np.array(v) for v in zip(*r))
    return _pack(x, j, low, lo=low, hi=level[i], bar=i)


def diverge(x):
    k = np.flatnonzero((x.c < x.o) & (x.delta >= x.usual_delta))
    return _pack(x, k, x.l[k])


@njit(cache=True)
def _tops(h, l, c, height, swing, within):
    """(bar that has fallen away, top bar, lowest price since) for every top."""
    out = []
    n = len(h)
    for p in range(swing, n - swing):
        top = True
        for q in range(p - swing, p + swing + 1):
            if q != p and h[q] >= h[p]:
                top = False
                break
        if not top:
            continue
        low = np.inf
        for j in range(p + 1, min(n, p + within + 1)):
            if h[j] >= h[p]:
                break
            low = min(low, l[j])
            if j >= p + swing and c[j] <= h[p] - height[j]:
                out.append((j, p, low))
                break
    return out


def tops(x):
    r = _tops(x.h, x.l, x.c, x.usual_range, SWING, RETURN)
    return tuple(np.array(v) for v in zip(*r)) if len(r) else (np.empty(0, "i8"), np.empty(0, "i8"), np.empty(0))


def unfinished(x, p):
    return (x.top_buy[p] > 0) & (x.top_sell[p] > 0)


def unfin(x):
    j, p, low = tops(x)
    k = unfinished(x, p)
    j, p, low = j[k], p[k], low[k]
    return _pack(x, j, low, goal=x.h[p], lo=x.h[p] - x.step[p], hi=x.h[p], bar=p)


def trapped(x):
    heavy = (x.net_low >= x.usual_delta) & (x.c <= (x.h + x.l) / 2)
    k = np.flatnonzero(heavy[:-1] & (x.c[1:] > np.maximum(x.o, x.c)[:-1])) + 1
    third = x.l[k - 1] + np.maximum(1, x.levels[k - 1] // 3) * x.step[k - 1]
    return _pack(x, k, np.minimum(x.l[k], x.l[k - 1]), lo=x.l[k - 1], hi=third, bar=k - 1)


def pocside(x):
    k = np.flatnonzero((x.poc_at <= 1 / 3) & (x.levels >= 6) & (x.c >= (x.h + x.l) / 2) & (x.c > x.o) & (x.delta > 0))
    return _pack(x, k, x.l[k])


FIND = {"ABSORB": absorb, "STACK3": lambda x: stack(x, 3), "STACK4": lambda x: stack(x, 4), "EXHAUST": exhaust, "DIVERGE": diverge, "UNFIN": unfin, "TRAPPED": trapped, "POCSIDE": pocside}


def find(name, sides):
    """Signals of both sides in order of time; ``sides`` = {1: Bars, -1: Bars of ``flip``}. Prices are upright again."""
    parts = []
    for s, x in sides.items():
        z = FIND[name](x)
        lo, hi = (z["lo"], z["hi"]) if s > 0 else (-z["hi"], -z["lo"])
        parts.append({"i": z["i"], "bar": z["bar"], "side": np.full(len(z["i"]), s, "i8"), "stop": s * z["stop"], "goal": s * z["goal"], "limit": s * z["limit"], "lo": lo, "hi": hi})
    z = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
    order = np.argsort(z["i"], kind="stable")
    return {k: v[order] for k, v in z.items()}
