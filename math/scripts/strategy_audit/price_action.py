"""Price action: every trigger (what the last bars did) in every context (where and when they did it), ``<TRIGGER>_<CONTEXT>``.

All rules are written for the long side alone and read on ``View``; the short side is the same rule on prices turned upside
down, so the two cannot differ. Rules of ``known``: closed bars only, a swing counts from the bar that confirms it, nothing was
fitted here. Sizes are in ATR (``View.a``); ``signals(..., size)`` scales all of them, which ``price_check`` uses for neighbours.

STOP     the lowest low of the bars of the pattern (REVERSE123: the second low).
GOAL     the highest high of 50 bars; when it is less than one ATR away, the height of the last 20 bars from the close on.
POINTS   the extreme the stop stands on; the level of the context, when it has one.
"""
from __future__ import annotations

import re

import numpy as np

from .engine import njit
from .known import before, ema, highest, lowest, once, pack, rises, sma
from .known_classic import with_nan

NEAR, OLD = .5, 200                                       # ATR from a level that still touch it; bars a swing stays a level
STEPS = (1_000, 5_000, 10_000, 50_000)                    # round prices: the first step of at least four ATR


class View:
    """Bars as the long side sees them (``side`` 1), or upside down (-1). ``h2``: the high two bars before."""

    def __init__(self, x, side, size=1.0):
        self.x, self.side, self.n, self.v, self.width = x, side, x.n, np.nan_to_num(x.v), x.width
        self.o, self.c = x.o * side, x.c * side
        self.h, self.l = (x.h, x.l) if side > 0 else (-x.l, -x.h)
        self.a = x.atr * size
        self.body, self.r = self.c - self.o, self.h - self.l
        self.low = np.minimum(self.o, self.c) - self.l     # the lower shadow
        self.low3 = lowest(self.l, 3)
        self.ema20, self.ema50, self.ema200 = (ema(self.c, k) for k in (20, 50, 200))
        bar, price, way, known = x.zigzag
        self.lows, self.tops = ((bar[way == s], price[way == s] * side, known[way == s]) for s in (-side, side))

    def __getattr__(self, name):
        if not re.fullmatch(r"[ohlcarv][1-9]|body[1-9]|low_[1-9]", name):
            raise AttributeError(name)
        out = self.__dict__[name] = before(getattr(self, name[:-1].rstrip("_")), int(name[-1]))
        return out

    def last(self, swings, k=1):
        """Price and bar of the ``k``-th newest swing known at every bar."""
        bar, price, known = swings
        q = np.searchsorted(known, np.arange(self.n), side="right") - k
        ok = q >= 0
        if not len(bar):
            return np.full(self.n, np.nan), np.full(self.n, -1)
        return np.where(ok, price[np.maximum(q, 0)], np.nan), np.where(ok, bar[np.maximum(q, 0)], -1)


# ------------------------------------------------------------------ triggers: mask, or (mask, stop, bar of the stop)

TRIGGERS, LENGTH = {}, {}


def trigger(name, bars):
    def keep(f):
        TRIGGERS[name], LENGTH[name] = f, bars
        return f
    return keep


@trigger("PIN", 1)
def pin(v):
    """A lower shadow of two thirds of the bar."""
    return (v.low >= 2 / 3 * v.r) & (v.r >= .75 * v.a)


@trigger("ENGULF", 2)
def engulfing(v):
    """A rising body over the whole falling body before it."""
    return (v.body1 < 0) & (v.o <= v.c1 + .05 * v.a) & (v.c > v.o1) & (v.body >= .5 * v.a)


@trigger("OUTSIDE", 2)
def outside(v):
    """Lower than the bar before it, and closed over its high."""
    return (v.l < v.l1) & (v.c > v.h1)


@trigger("RAILS", 2)
def railway(v):
    """Two long bodies of about one size, down and up again."""
    return (v.body1 <= -.8 * v.a) & (v.body >= .8 * v.a) & (np.abs(v.body + v.body1) <= .25 * np.abs(v.body1)) & (np.abs(v.l - v.l1) <= .3 * v.a)


@trigger("STAR", 3)
def morning_star(v):
    """A long falling body, a small one, a rising one that closes over the middle of the first."""
    return (v.body2 <= -.8 * v.a) & (np.abs(v.body1) <= .3 * v.a) & (v.body > 0) & (v.c > (v.o2 + v.c2) / 2)


@trigger("THREEBAR", 3)
def three_bars(v):
    """The middle low is the lowest of three, and the third bar closes over the highs of the other two."""
    return (v.l1 < v.l2) & (v.l1 < v.l) & (v.c > np.maximum(v.h1, v.h2))


@trigger("HARAMI", 2)
def harami(v):
    """A rising bar inside a long falling one."""
    return (v.body1 <= -.8 * v.a) & (v.h < v.h1) & (v.l > v.l1) & (v.body > 0)


@trigger("INSIDE", 3)
def inside(v):
    """A close over the mother bar of an inside bar."""
    return (v.h1 < v.h2) & (v.l1 > v.l2) & (v.c > v.h2)


@trigger("FAKEY", 4)
def fakey(v):
    """An inside bar, a break of its low within two bars, and a close over its high."""
    return (v.h2 < v.h3) & (v.l2 > v.l3) & (np.minimum(v.l, v.l1) < v.l2) & (v.c > v.h2) & ~(v.c1 > v.h2)


@trigger("TWEEZER", 2)
def tweezer(v):
    """Two equal lows, the lowest of ten bars, falling and then rising."""
    return (np.abs(v.l - v.l1) <= .1 * v.a) & (v.body1 < 0) & (v.body > 0) & (np.minimum(v.r, v.r1) >= .5 * v.a) & (v.c > (v.h1 + v.l1) / 2) & (np.minimum(v.l, v.l1) <= lowest(v.l, 10))


@trigger("SOLDIERS", 3)
def soldiers(v):
    """Three rising bodies in a row that close near their highs."""
    ok = (v.body >= .4 * v.a) & (v.h - v.c <= v.r / 3)
    return ok & (before(ok) == 1) & (before(ok, 2) == 1) & (v.c > v.c1) & (v.c1 > v.c2)


@trigger("MARUBOZU", 1)
def trend_bar(v):
    """A bar of 1.5 ATR that is nearly all body."""
    return (v.body >= .8 * v.r) & (v.r >= 1.5 * v.a)


@trigger("KEY", 2)
def key_reversal(v):
    """A new low of ten bars, and a close over the close before in the upper half of a wide bar."""
    return (v.l < before(lowest(v.l, 10))) & (v.c > v.c1) & (v.r >= v.a) & (v.c > (v.h + v.l) / 2)


@trigger("DOJI", 2)
def doji(v):
    """A bar without a body at the low of five, and a close over its high."""
    return (np.abs(v.body1) <= .1 * v.r1) & (v.r1 >= .5 * v.a) & (v.l1 <= before(lowest(v.l, 5))) & (v.c > v.h1)


@trigger("PIERCE", 2)
def piercing(v):
    """A lower low after a long falling body, and a close in its upper half but under its open."""
    return (v.body1 <= -.8 * v.a) & (v.l < v.l1) & (v.c > (v.o1 + v.c1) / 2) & (v.c < v.o1)


@trigger("TWOTAILS", 2)
def two_tails(v):
    """Two lower shadows of half a bar, side by side."""
    return (v.low >= .5 * v.r) & (v.low_1 >= .5 * v.r1) & (np.minimum(v.r, v.r1) >= .5 * v.a) & (np.abs(v.l - v.l1) <= .25 * v.a)


@trigger("EXHAUST", 2)
def exhaustion(v):
    """Three ATR down in three bars, then a rising bar that closes near its high."""
    return (v.c1 - v.c4 <= -3 * v.a) & (v.body > 0) & (v.h - v.c <= .4 * v.r)


@njit(cache=True)
def _attempts(h, top):
    """How many times the high has passed the high before it since the last highest high, counted at the bar that does."""
    out, count, armed = np.zeros(len(h), np.int64), 0, False
    for i in range(1, len(h)):
        if h[i] >= top[i]:
            count, armed = 0, False
        elif h[i] < h[i - 1]:
            armed = True
        elif armed and h[i] > h[i - 1]:
            count, armed = count + 1, False
            out[i] = count
    return out


def _attempt(v, k):
    return (_attempts(v.h, highest(v.h, 20)) == k) & (v.body > 0) & (v.c > v.ema50)


@trigger("H1", 5)
def first_entry(v):
    """Brooks: the first bar of a pullback that passes the high before it, over the mean of 50."""
    return _attempt(v, 1)


@trigger("H2", 5)
def second_entry(v):
    """Brooks: the second such bar of the same pullback."""
    return _attempt(v, 2)


@trigger("BREAKRETEST", 3)
def break_and_retest(v):
    """A close over the highs of 20 bars, then within ten bars a return to that level that holds."""
    top = before(highest(v.h, 20))
    at = np.where(once(v.c > top), np.arange(v.n), 0)
    at = np.maximum.accumulate(at)
    level, age = top[at], np.arange(v.n) - at
    return once((at > 0) & (age >= 2) & (age <= 10) & (v.l <= level + .25 * v.a) & (v.c > level) & (v.body > 0))


@trigger("FAILBREAK", 4)
def failed_break(v):
    """A close under the lows of 20 bars, and within three bars a close back over them."""
    level = before(lowest(v.l, 20))
    under = np.where(v.c < level, level, np.nan)
    back = [v.c > before(under, k) for k in (1, 2, 3)]
    return once(back[0] | back[1] | back[2])


@trigger("MICRO", 2)
def micro_channel(v):
    """The first bar under the low before it after five rising lows, closed higher than it opened."""
    up = v.l > v.l1
    run = np.all([before(up, k) == 1 for k in range(1, 6)], 0)
    return run & (v.l < v.l1) & (v.body > 0)


@trigger("NARROW", 7)
def tight_range(v):
    """Six bars inside 1.5 ATR, and a close over them."""
    top, low = before(highest(v.h, 6)), before(lowest(v.l, 6))
    return (top - low <= 1.5 * v.a) & (v.c > top)


@trigger("REVERSE123", 1)
def one_two_three(v):
    """A fall to a low, a top, a higher low, and a close over the top."""
    (l1, b1), (l2, b2), (l3, _), (t1, bt) = v.last(v.lows), v.last(v.lows, 2), v.last(v.lows, 3), v.last(v.tops)
    return (l1 > l2) & (l2 < l3) & (b2 < bt) & (bt < b1) & rises(v.c, t1), l1, b1


@trigger("PAUSE", 3)
def pause(v):
    """A strong rising bar, a small one in its upper half, and a close over both."""
    return (v.body2 >= v.a) & (v.r1 <= .5 * v.r2) & (v.l1 >= (v.h2 + v.l2) / 2) & (v.c > np.maximum(v.h1, v.h2))


# ------------------------------------------------------------------ contexts: mask, or (mask, level, bar of the level)

CONTEXTS = {}


def context(name):
    def keep(f):
        CONTEXTS[name] = f
        return f
    return keep


@njit(cache=True)
def _levels(c, touch, a, lows, tops):
    """At each bar: the nearest unbroken low and how many stand there; the nearest top that was broken before."""
    n = len(c)
    at, count, flip = np.full(n, -1), np.zeros(n, np.int64), np.full(n, -1)
    for kind, (bar, price, known) in enumerate((lows, tops)):
        newest = -1
        for i in range(n):
            while newest + 1 < len(bar) and known[newest + 1] <= i:
                newest += 1
            best = NEAR * a[i]
            if not best > 0:
                continue
            for q in range(newest, -1, -1):
                if i - bar[q] > OLD:
                    break
                gap = abs(touch[i] - price[q])
                if i - bar[q] < 5 or gap > NEAR * a[i] or c[i] <= price[q]:
                    continue
                under, over = False, False
                for j in range(bar[q] + 1, i - 2):
                    under |= c[j] < price[q] - .25 * a[i]
                    over |= c[j] > price[q] + NEAR * a[i]
                if kind == 0 and not under:
                    count[i] += 1
                    if gap <= best:
                        best, at[i] = gap, q
                elif kind == 1 and over and gap <= best:
                    best, flip[i] = gap, q
    return at, count, flip


def _found(v):
    if "_found" not in v.__dict__:
        v.__dict__["_found"] = _levels(v.c, v.low3, v.a, v.lows, v.tops)
    return v.__dict__["_found"]


def _level(swings, q):
    if not len(swings[0]):
        return q >= 0, np.full(len(q), np.nan), q
    return q >= 0, np.where(q >= 0, swings[1][q], np.nan), np.where(q >= 0, swings[0][q], -1)


@context("ANY")
def anywhere(v):
    """Everywhere."""
    return np.ones(v.n, bool)


@context("TREND")
def trend(v):
    """The mean of 20 over the mean of 50, and that one rising."""
    return (v.ema20 > v.ema50) & (v.ema50 > before(v.ema50, 5))


@context("AGAINST")
def against(v):
    """The opposite trend."""
    return (v.ema20 < v.ema50) & (v.ema50 < before(v.ema50, 5))


@context("STRUCT")
def structure(v):
    """The last two tops rise and the last two lows rise."""
    return (v.last(v.tops)[0] > v.last(v.tops, 2)[0]) & (v.last(v.lows)[0] > v.last(v.lows, 2)[0])


@context("RANGE")
def sideways(v):
    """Two tops and two lows each within one ATR, and the price in the lower third between them."""
    (t1, _), (t2, _), (l1, b1), (l2, _) = v.last(v.tops), v.last(v.tops, 2), v.last(v.lows), v.last(v.lows, 2)
    return (np.abs(t1 - t2) <= v.a) & (np.abs(l1 - l2) <= v.a) & (v.low3 <= l1 + (t1 - l1) / 3) & (v.c > l1), l1, b1


@context("ZONE")
def support(v):
    """At an earlier low that no close has broken."""
    return _level(v.lows, _found(v)[0])


@context("ZONE2")
def strong_support(v):
    """At two or more such lows."""
    ok, level, bar = _level(v.lows, _found(v)[0])
    return ok & (_found(v)[1] >= 2), level, bar


@context("FLIP")
def flipped(v):
    """At an earlier top that was broken: resistance turned support."""
    return _level(v.tops, _found(v)[2])


@context("EXTREME")
def extreme(v):
    """At the lowest low of 50 bars."""
    return v.low3 <= lowest(v.l, 50)


@context("ROUND")
def round_price(v):
    """At a round price, closed over it."""
    step = np.select([s >= 4 * v.a for s in STEPS], STEPS, np.nan)
    level = np.round(v.low3 / step) * step
    return (np.abs(v.low3 - level) <= .25 * v.a) & (v.c > level), level, np.arange(v.n)


@context("YESTERDAY")
def yesterday(v):
    """At the low of the day before (or under it), closed over it."""
    level = v.x.yesterday[1] if v.side > 0 else -v.x.yesterday[0]
    return (v.low3 <= level + .25 * v.a) & (v.c > level), level, np.arange(v.n)


@context("PULL50")
def retracement(v):
    """38 to 79 % back of a rise of at least three ATR."""
    (top, bt), (low, bl) = v.last(v.tops), v.last(v.lows)
    back = (top - v.low3) / (top - low)
    return (bt > bl) & (top - low >= 3 * v.a) & (back >= .382) & (back <= .786), (top + low) / 2, bt


@context("EMA20")
def at_the_mean(v):
    """Back at the rising mean of 20, closed over it."""
    return (v.low3 <= v.ema20 + .1 * v.a) & (v.c > v.ema20) & (v.ema20 > before(v.ema20, 5))


@context("BIG")
def big_trend(v):
    """Over the mean of 200."""
    return v.c > v.ema200


@context("QUIET")
def quiet(v):
    """The five bars before the last three were narrow: under three quarters of the mean of 50."""
    return before(sma(v.r, 5), 3) < .75 * before(sma(v.r, 50), 3)


@context("VOLUME")
def volume(v):
    """One of the last two bars had 1.5 times the mean volume of the 20 before them."""
    return np.maximum(v.v, v.v1) >= 1.5 * before(sma(v.v, 20), 2)


@context("SWEEP")
def sweep(v):
    """The last low was taken within three bars, and the close is back over it."""
    level, bar = v.last(v.lows)
    return (v.low3 < level) & (v.c > level) & (bar < np.arange(v.n) - 2), level, bar


@context("SESSION")
def session(v):
    """The bar closes between 13:00 and 17:00 UTC, when London and New York are both open (not for daily bars)."""
    hour = (v.x.t // 60_000 + v.width) % 1440 / 60
    return (hour >= 13) & (hour <= 17) & (v.width < 1440)


def _mask(v, name):
    out = CONTEXTS[name](v)
    return out[0] if isinstance(out, tuple) else out


@context("CONFLUENCE")
def confluence(v):
    """A level (ZONE, FLIP, ROUND or YESTERDAY) in the direction of the TREND."""
    return _mask(v, "TREND") & np.any([_mask(v, k) for k in ("ZONE", "FLIP", "ROUND", "YESTERDAY")], 0)


@context("SCORE3")
def score(v):
    """Three or more of: TREND, STRUCT, ZONE or FLIP, ROUND, YESTERDAY, PULL50, EMA20, SWEEP, VOLUME."""
    parts = [_mask(v, k) for k in ("TREND", "STRUCT", "ROUND", "YESTERDAY", "PULL50", "EMA20", "SWEEP", "VOLUME")] + [_mask(v, "ZONE") | _mask(v, "FLIP")]
    return np.sum(parts, 0) >= 3


# ------------------------------------------------------------------ signals

def _sides(x, size):
    """Masks, stops and levels of both sides; computed once per frame and kept with it."""
    kept = x.__dict__.setdefault("_price_action", {})
    if size not in kept:
        kept[size] = [(View(x, s, size), {}) for s in (1, -1)]
    return kept[size]


def _read(v, memory, table, name):
    if name not in memory:
        with with_nan():
            out = table[name](v)
        memory[name] = out if isinstance(out, tuple) else (out, None, None)
    return memory[name]


def signals(x, name, where, size=1.0):
    both = []
    for v, memory in _sides(x, size):
        mask, stop, bar = _read(v, memory, TRIGGERS, name)
        there, level, origin = _read(v, memory, CONTEXTS, where)
        both.append((mask & there & np.isfinite(v.a), stop, bar, level, origin))
    parts = []
    twice = both[0][0] & both[1][0]                                                                # a bar that says both says nothing
    for (v, _), (mask, stop, bar, level, origin) in zip(_sides(x, size), both):
        i = np.flatnonzero(mask & ~twice)
        k = LENGTH[name]
        i = i[i >= max(k, 50)]
        if stop is None:
            window = np.lib.stride_tricks.sliding_window_view(v.l, k)[i - k + 1]
            far = window.argmin(1)
            sl, at = window[np.arange(len(i)), far], i - k + 1 + far
        else:
            sl, at = stop[i], bar[i]
        top, low = _range(v)
        goal = np.where(top[0][i] - v.c[i] >= v.x.atr[i], top[0][i], v.c[i] + top[1][i] - low[i])
        points = [(at, sl * v.side)]
        if level is not None:
            points.append((origin[i], level[i] * v.side))
        parts.append(pack(i, np.full(len(i), v.side), sl * v.side, goal * v.side, points))
    out = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
    order = np.argsort(out["i"], kind="stable")
    return {k: q[order] for k, q in out.items()}


def _range(v):
    if "_range" not in v.__dict__:
        v.__dict__["_range"] = (highest(v.h, 50), highest(v.h, 20)), lowest(v.l, 20)
    return v.__dict__["_range"]


METHODS = {f"{t}_{c}": (lambda x, t=t, c=c: signals(x, t, c)) for t in TRIGGERS for c in CONTEXTS}
