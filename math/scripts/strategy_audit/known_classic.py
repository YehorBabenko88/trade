"""The rest of the well-known methods: fractals, harmonic and chart figures, waves, bands, averages, oscillators, sessions.

Same rules as ``known``: only closed bars, a swing counts from the bar that confirms it, textbook parameters.
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np

from . import data
from .known import (ALIVE, HARMONIC, METHODS, _heikin, _parabolic, _runs, _supertrend, _through, _touch, before, breakout, divergence, ema, falls, highest,
                    join, lowest, method, once, pack, rises, sma, windows, wilder)

nan = np.nan
with_nan = lambda: np.errstate(invalid="ignore", divide="ignore")                                    # noqa: E731


# ---- fractals and Bill Williams

@method("BREAK", family="FRACTAL")
def fractal_break(x):
    """A close beyond the last fractal: with it. Stop at the opposite fractal."""
    top, it, low, il = x.fractals
    up, dn = x.c > top, x.c < low
    # each fractal is broken once
    first = lambda m, at: m & (np.r_[-1, np.where(m, at, -1)[:-1]] != at) & ~np.r_[False, m[:-1]]    # noqa: E731
    return x.both(first(up, it), first(dn, il), low, top, points=[((it, il), (top, low))])


@method("ALLIGATOR", family="FRACTAL")
def fractal_alligator(x):
    """The same when the fractal lies beyond the Alligator's teeth and its three lines are in order."""
    top, it, low, il = x.fractals
    jaw, teeth, lips = x.alligator
    with with_nan():
        return x.both(once((x.c > top) & (top > teeth) & (lips > teeth) & (teeth > jaw)), once((x.c < low) & (low < teeth) & (lips < teeth) & (teeth < jaw)), low, top, points=[((it, il), (top, low))])


@method("BOUNCE", family="FRACTAL")
def fractal_bounce(x):
    """A bar pierces the last fractal and closes back: against the pierce. Target the opposite fractal."""
    top, it, low, il = x.fractals
    return x.both((x.l < low) & (x.c > low) & (il >= 0), (x.h > top) & (x.c < top) & (it >= 0), x.l, x.h, top, low, points=[((il, it), (low, top))])


@method("ALLIGATOR", family="WILLIAMS")
def alligator(x):
    """The three lines of the Alligator come into order: with them."""
    jaw, teeth, lips = x.alligator
    with with_nan():
        return x.both(once((lips > teeth) & (teeth > jaw)), once((lips < teeth) & (teeth < jaw)))


@method("AO", family="WILLIAMS")
def awesome(x):
    """The Awesome Oscillator (means of 5 and 34 bar middles) crosses zero."""
    mid = (x.h + x.l) / 2
    ao = sma(mid, 5) - sma(mid, 34)
    return x.both(rises(ao, 0), falls(ao, 0))


# ---- figures of swings

def harmonic(x, name):
    """X, A, B, C are confirmed swings with the ratios of the figure; the price reaches D: against the last move."""
    lo, hi, at = HARMONIC[name]
    p, y, s, known = x.chain(4)                                         # s = 1: C is a top, D lies below, long
    xa, ab, bc = y[:, 1] - y[:, 0], y[:, 1] - y[:, 2], y[:, 3] - y[:, 2]
    with with_nan():
        ok = (ab / xa >= lo) & (ab / xa <= hi) & (bc / ab >= .382) & (bc / ab <= .886)
    p, y, s, known, xa = p[ok], y[ok], s[ok], known[ok], xa[ok]
    level = y[:, 1] - at * xa
    i = _touch(x.h, x.l, s, level, np.zeros(len(s)), p[:, 3], p[:, 3] + 1, p[:, 3] + ALIVE, y[:, 3], known)
    stop = y[:, 0] if at < 1 else level - .2 * xa
    return pack(i, s, stop, level + .618 * (y[:, 1] - level), [(p[:, k], y[:, k]) for k in range(4)] + [(i, level)])


for _name in HARMONIC:
    METHODS[f"HARMONIC_{_name}"] = (lambda x, name=_name: harmonic(x, name))


@method("ABCD", family="HARMONIC")
def abcd(x):
    """The second leg becomes as long as the first after a correction of 38 to 89 %: against it."""
    p, y, s, known = x.chain(3)                                         # s = 1: C is a top
    ab, bc = y[:, 0] - y[:, 1], y[:, 2] - y[:, 1]
    with with_nan():
        ok = (bc / ab >= .382) & (bc / ab <= .886)
    p, y, s, known, ab = p[ok], y[ok], s[ok], known[ok], ab[ok]
    level = y[:, 2] - ab
    i = _touch(x.h, x.l, s, level, np.zeros(len(s)), p[:, 2], p[:, 2] + 1, p[:, 2] + ALIVE, y[:, 2], known)
    return pack(i, s, level - .3 * ab, level + .618 * ab, [(p[:, k], y[:, k]) for k in range(3)] + [(i, level)])


@method("WAVE3", family="ELLIOTT")
def third_wave(x):
    """Wave 2 took back 50 to 79 % of wave 1; the close beyond the end of wave 1: with it, target 1.618 of wave 1."""
    p, y, s, known = x.chain(3)
    way = -s                                                            # the correction ends on the other side of the trend
    one, two = (y[:, 1] - y[:, 0]) * way, (y[:, 1] - y[:, 2]) * way
    ok = (two / one >= .5) & (two / one <= .786)
    p, y, way, known, one = p[ok], y[ok], way[ok], known[ok], one[ok]
    i = _through(x.c, way, y[:, 1], known, p[:, 2] + ALIVE, y[:, 2])
    return pack(i, way, y[:, 2], y[:, 2] + way * 1.618 * one, [(p[:, k], y[:, k]) for k in range(3)])


@method("WAVE5", family="ELLIOTT")
def after_fifth(x):
    """Five waves by the rules (3 is not the shortest, 4 does not enter 1) are complete: against them."""
    p, y, s, known = x.chain(6)
    z = y * s[:, None]                                                  # as if the fifth wave went up
    one, three, five = z[:, 1] - z[:, 0], z[:, 3] - z[:, 2], z[:, 5] - z[:, 4]
    ok = (z[:, 2] > z[:, 0]) & (z[:, 3] > z[:, 1]) & (z[:, 4] > z[:, 1]) & (z[:, 5] > z[:, 3]) & (three > np.minimum(one, five))
    return pack(known[ok], -s[ok], y[ok, 5], y[ok, 4], [(p[ok, k], y[ok, k]) for k in range(6)])


@method("DOUBLE", family="FIGURE")
def double_top(x):
    """Two tops within half an ATR and the close under the low between them: short, target the height of the figure."""
    p, y, s, known = x.chain(3)
    tall = np.abs(y[:, 1] - y[:, 2])
    ok = np.abs(y[:, 0] - y[:, 2]) <= .5 * x.atr[known]
    p, y, s, known, tall = p[ok], y[ok], s[ok], known[ok], tall[ok]
    i = _through(x.c, -s, y[:, 1], known, p[:, 2] + 50, y[:, 2])
    return pack(i, -s, y[:, 2], y[:, 1] - s * tall, [(p[:, k], y[:, k]) for k in range(3)])


@method("HEAD", family="FIGURE")
def head_and_shoulders(x):
    """A top between two lower ones of similar height; the close under the mean of the lows between: short."""
    p, y, s, known = x.chain(5)
    z = y * s[:, None]
    neck = (y[:, 1] + y[:, 3]) / 2
    ok = (z[:, 2] > z[:, 0]) & (z[:, 2] > z[:, 4]) & (np.abs(z[:, 0] - z[:, 4]) <= 1.5 * x.atr[known])
    p, y, s, known, neck = p[ok], y[ok], s[ok], known[ok], neck[ok]
    i = _through(x.c, -s, neck, known, p[:, 4] + 50, y[:, 2])
    return pack(i, -s, y[:, 4], neck - (y[:, 2] - neck), [(p[:, k], y[:, k]) for k in range(5)])


@method("TRIANGLE", family="FIGURE")
def triangle(x):
    """Four swings that draw together; the first close beyond the last two of them: with it."""
    p, y, s, known = x.chain(4)
    a = .3 * x.atr[known]
    ok = ((y[:, 1] - y[:, 3]) * s >= a) & ((y[:, 2] - y[:, 0]) * s >= a)
    p, y, s, known = p[ok], y[ok], s[ok], known[ok]
    ends = known + 50
    first, second = (_through(x.c, w, lv, known, ends, kill) for w, lv, kill in ((s, y[:, 3], y[:, 2]), (-s, y[:, 2], y[:, 3])))   # each dies when the other comes first
    tall = np.abs(y[:, 1] - y[:, 0])
    pts = [(p[:, k], y[:, k]) for k in range(4)]
    return join([pack(first, s, y[:, 2], y[:, 3] + s * tall, pts), pack(second, -s, y[:, 3], y[:, 2] - s * tall, pts)])


@method("FLAG", family="FIGURE")
def flag(x):
    """A move of at least 4 ATR in 10 bars, 7 bars within 40 % of it, the close out of them in its direction: with it."""
    pole = before(x.c, 8) - before(x.c, 18)
    top, low = before(highest(x.h, 7)), before(lowest(x.l, 7))
    with with_nan():
        tight = (top - low <= .4 * np.abs(pole)) & (np.abs(pole) >= 4 * x.atr)
        return x.both(once(tight & (pole > 0) & (x.c > top)), once(tight & (pole < 0) & (x.c < low)), low, top, top + pole, low + pole)


# ---- channels, bands, averages

def _channel(x, k):
    up, dn = breakout(x, k)
    return x.both(once(up), once(dn), before(lowest(x.l, k // 2)), before(highest(x.h, k // 2)))


METHODS["TREND_DONCHIAN20"], METHODS["TREND_DONCHIAN55"] = (lambda x: _channel(x, 20)), (lambda x: _channel(x, 55))


@method("TURTLE_SOUP", family="REVERSAL")
def turtle_soup(x):
    """A new extreme of 20 bars, the one before it at least 4 bars old, and the bar closes back: against it."""
    low, top = before(lowest(x.l, 20)), before(highest(x.h, 20))
    old_l, old_h = low < before(lowest(x.l, 4)), top > before(highest(x.h, 4))
    return x.both((x.l < low) & (x.c > low) & old_l, (x.h > top) & (x.c < top) & old_h, x.l, x.h)


@method("EMA9_21", family="TREND")
def averages(x):
    a, b = ema(x.c, 9), ema(x.c, 21)
    return x.both(rises(a, b), falls(a, b))


@method("SMA50_200", family="TREND")
def golden_cross(x):
    a, b = sma(x.c, 50), sma(x.c, 200)
    return x.both(rises(a, b), falls(a, b))


@method("PULLBACK", family="TREND")
def pullback(x):
    """Above a rising mean of 50 bars the price touches the mean of 20 and closes above it: with the trend."""
    a, b = ema(x.c, 20), ema(x.c, 50)
    with with_nan():
        return x.both(once((a > b) & (b > before(b, 5)) & (x.l <= a) & (x.c > a)), once((a < b) & (b < before(b, 5)) & (x.h >= a) & (x.c < a)))


@method("MACD", family="TREND")
def macd(x):
    line, signal = x.macd
    return x.both(rises(line, signal), falls(line, signal))


@method("SUPERTREND", family="TREND")
def supertrend(x):
    way, line = _supertrend(x.h, x.l, x.c, wilder(x.atr, 10), 3.0)
    was = np.r_[0, way[:-1]]
    return x.both((way == 1) & (was == -1), (way == -1) & (was == 1), line, line)


@method("PSAR", family="TREND")
def parabolic(x):
    way, line = _parabolic(x.h, x.l, .02, .2)
    was = np.r_[0, way[:-1]]
    return x.both((way == 1) & (was == -1), (way == -1) & (was == 1), line, line)


@method("ADX", family="TREND")
def directional(x):
    """+DI crosses -DI while the ADX of 14 bars is above 25."""
    up, dn = np.diff(x.h, prepend=x.h[0]), -np.diff(x.l, prepend=x.l[0])
    with with_nan():
        tr = np.maximum(x.h, before(x.c)) - np.minimum(x.l, before(x.c))
        a = wilder(tr, 14)
        plus, minus = wilder(np.where((up > dn) & (up > 0), up, 0.0), 14) / a, wilder(np.where((dn > up) & (dn > 0), dn, 0.0), 14) / a
        adx = 100 * wilder(np.abs(plus - minus) / (plus + minus), 14)
        return x.both(rises(plus, minus) & (adx > 25), falls(plus, minus) & (adx > 25))


def _ichimoku(x):
    middle = lambda k: (highest(x.h, k) + lowest(x.l, k)) / 2                                         # noqa: E731
    fast, slow = middle(9), middle(26)
    a, b = before((fast + slow) / 2, 26), before(middle(52), 26)
    return fast, slow, np.fmax(a, b), np.fmin(a, b)


@method("ICHIMOKU_CROSS", family="TREND")
def ichimoku_cross(x):
    """Tenkan crosses Kijun with the price beyond the cloud."""
    fast, slow, top, low = _ichimoku(x)
    return x.both(rises(fast, slow) & (x.c > top), falls(fast, slow) & (x.c < low), low, top)


@method("ICHIMOKU_CLOUD", family="TREND")
def ichimoku_cloud(x):
    """The close leaves the cloud."""
    *_, top, low = _ichimoku(x)
    return x.both(rises(x.c, top), falls(x.c, low), low, top)


@method("HEIKIN", family="TREND")
def heikin(x):
    """Heikin-Ashi candles change colour after at least three of the other."""
    way = _heikin(x.o, x.h, x.l, x.c)
    long_run = np.r_[0, _runs(way)[:-1]] >= 3
    was = np.r_[0, way[:-1]]
    return x.both((way == 1) & (was == -1) & long_run, (way == -1) & (was == 1) & long_run)


@method("MOMENTUM", family="TREND")
def momentum(x):
    """The change of 12 bars changes its sign."""
    roc = x.c - before(x.c, 12)
    return x.both(rises(roc, 0), falls(roc, 0))


@method("KELTNER", family="TREND")
def keltner(x):
    """A close beyond the mean of 20 bars by two ATR: with it."""
    mid = ema(x.c, 20)
    return x.both(rises(x.c, mid + 2 * x.atr), falls(x.c, mid - 2 * x.atr), mid, mid)


def _bollinger(x):
    mid, sd = sma(x.c, 20), windows(x.c, 20, np.std)
    return mid, sd


@method("BOLLINGER", family="REVERSAL")
def bollinger(x):
    """The close comes back inside the bands of two deviations: towards the mean."""
    mid, sd = _bollinger(x)
    return x.both(rises(x.c, mid - 2 * sd), falls(x.c, mid + 2 * sd), goal_up=mid, goal_dn=mid)


@method("SQUEEZE", family="TREND")
def squeeze(x):
    """Bands at their narrowest of 120 bars within the last 5; the close beyond a band: with it."""
    mid, sd = _bollinger(x)
    with with_nan():
        wide = sd / mid
        tight = highest(((wide <= lowest(wide, 120)) & np.isfinite(wide)).astype("f8"), 5) > 0
        return x.both(once(tight & (x.c > mid + 2 * sd)), once(tight & (x.c < mid - 2 * sd)), mid, mid)


# ---- oscillators

@method("RSI", family="REVERSAL")
def rsi(x):
    """RSI of 14 comes back over 30 or under 70."""
    return x.both(rises(x.rsi, 30), falls(x.rsi, 70))


@method("RSI2", family="REVERSAL")
def rsi2(x):
    """Connors: RSI of 2 bars under 10 (over 90) on the right side of the mean of 200: back to the trend, target the mean of 5."""
    r, mean, near = x.strength(2), sma(x.c, 200), sma(x.c, 5)
    with with_nan():
        return x.both(once((r < 10) & (x.c > mean)), once((r > 90) & (x.c < mean)), goal_up=near, goal_dn=near)


METHODS["DIVERGENCE_RSI"] = lambda x: divergence(x, x.rsi)
METHODS["DIVERGENCE_MACD"] = lambda x: divergence(x, x.macd[0])
METHODS["DIVERGENCE_OBV"] = lambda x: divergence(x, np.cumsum(np.sign(np.diff(x.c, prepend=x.c[0])) * np.nan_to_num(x.v)))


@method("STOCHASTIC", family="REVERSAL")
def stochastic(x):
    """%K crosses %D under 20 or over 80."""
    low, top = lowest(x.l, 14), highest(x.h, 14)
    with with_nan():
        k = sma(100 * (x.c - low) / (top - low), 3)
        d = sma(k, 3)
        return x.both(rises(k, d) & (d < 20), falls(k, d) & (d > 80))


@method("CCI", family="REVERSAL")
def cci(x):
    """CCI of 20 comes back over -100 or under +100."""
    typical = (x.h + x.l + x.c) / 3
    mean = sma(typical, 20)
    spread = windows(typical, 20, lambda w, axis: np.abs(w - w.mean(axis, keepdims=True)).mean(axis))
    with with_nan():
        z = (typical - mean) / (.015 * spread)
    return x.both(rises(z, -100), falls(z, 100))


@method("TD9", family="REVERSAL")
def demark(x):
    """The ninth close in a row under (over) the close four bars before: against the run."""
    run = _runs(np.nan_to_num(np.sign(x.c - before(x.c, 4))).astype("i8"))
    d = x.c - before(x.c, 4)
    return x.both((run == 9) & (d < 0), (run == 9) & (d > 0))


# ---- bars, days, sessions, round prices

def _mother(x, chosen):
    """The close beyond the bar before it, when that bar is ``chosen``."""
    top, low, ok = before(x.h), before(x.l), np.r_[False, chosen[:-1]]
    return x.both(ok & (x.c > top), ok & (x.c < low), low, top)


@method("INSIDE", family="BAR")
def inside(x):
    """After a bar inside its predecessor: the close beyond it."""
    return _mother(x, (x.h < before(x.h)) & (x.l > before(x.l)))


@method("NR7", family="BAR")
def narrowest(x):
    """After the narrowest bar of seven: the close beyond it."""
    r = x.h - x.l
    return _mother(x, r <= lowest(r, 7))


def _per_day(x, up, dn):
    """The first of each day, long and short apart."""
    def first(mask):
        i = np.flatnonzero(mask)
        out = np.zeros(x.n, bool)
        out[i[np.r_[True, np.diff(x.day[i]) > 0]] if len(i) else i] = True
        return out
    return first(up), first(dn)


def _pivots(x):
    h, l, c = x.yesterday
    p = (h + l + c) / 3
    return p, 2 * p - h, 2 * p - l, p - (h - l), p + (h - l)              # P S1 R1 S2 R2


@method("PIVOT_BOUNCE", family="DAY")
def pivot_bounce(x):
    """The first bar of a day that touches S1 (R1) of the classic pivots and closes back: towards the pivot."""
    p, s1, r1, s2, r2 = _pivots(x)
    up, dn = _per_day(x, (x.l <= s1) & (x.c > s1), (x.h >= r1) & (x.c < r1))
    return x.both(up, dn, s2, r2, p, p)


@method("PIVOT_BREAK", family="DAY")
def pivot_break(x):
    """The first close of a day beyond R1 (S1): towards R2 (S2)."""
    p, s1, r1, s2, r2 = _pivots(x)
    up, dn = _per_day(x, x.c > r1, x.c < s1)
    return x.both(up, dn, p, p, r2, s2)


@method("VWAP_BAND", family="DAY")
def vwap_band(x):
    """The close comes back inside two deviations round the volume-weighted price of the UTC day: towards it."""
    if x.width >= 1440:
        return x.both(np.zeros(x.n, bool), np.zeros(x.n, bool))
    typical, v = (x.h + x.l + x.c) / 3, np.maximum(np.nan_to_num(x.v), 1e-9)
    start = np.maximum.accumulate(np.where(np.r_[True, np.diff(x.day) > 0], np.arange(x.n), 0))
    since = lambda q: np.cumsum(q) - np.r_[0, np.cumsum(q)][start]                                  # noqa: E731
    base = typical[0]                                                                                 # smaller numbers for the squares
    y = typical - base
    mean = since(y * v) / since(v)
    sd = np.sqrt(np.maximum(since(y * y * v) / since(v) - mean ** 2, 0))
    mean += base
    old = np.arange(x.n) - start >= 4
    return x.both(rises(x.c, mean - 2 * sd) & old, falls(x.c, mean + 2 * sd) & old, goal_up=mean, goal_dn=mean)


def session(x, opens, minutes, hours):
    """The first close beyond the range of the first ``minutes`` after each opening, within ``hours``: with it, one range far."""
    if x.width > minutes:
        return x.both(np.zeros(x.n, bool), np.zeros(x.n, bool))
    t, parts = x.m["t"], []
    for start in opens:
        a, b = np.searchsorted(t, (start, start + minutes * data.MIN))
        if b - a != minutes:
            continue
        top, low = x.m["h"][a:b].max(), x.m["l"][a:b].min()
        p, q = np.searchsorted(x.t, (start + minutes * data.MIN, start + (minutes + hours * 60) * data.MIN))
        out = np.flatnonzero((x.c[p:q] > top) | (x.c[p:q] < low))
        if len(out):
            i = p + out[0]
            parts.append((i, 1 if x.c[i] > top else -1, top, low, np.searchsorted(x.t, start)))
    i, s, top, low, at = np.array(parts or np.empty((0, 5)), "f8").T
    return pack(i, s, np.where(s > 0, low, top), np.where(s > 0, 2 * top - low, 2 * low - top), [(at, top), (at, low)])


def _days(x):
    return np.unique(x.day)


@method("OPEN_UTC", family="DAY")
def opening_utc(x):
    """Range of the first hour of the UTC day."""
    return session(x, _days(x) * data.DAY, 60, 8)


@method("OPEN_NY", family="DAY")
def opening_new_york(x):
    """Range of the first hour of the New York stock session, Monday to Friday."""
    zone, opens = ZoneInfo("America/New_York"), []
    for d in _days(x).tolist():
        day = datetime.fromtimestamp(d * 86_400, timezone.utc)
        if day.weekday() < 5:
            opens.append(int(datetime(day.year, day.month, day.day, 9, 30, tzinfo=zone).timestamp() * 1000))
    return session(x, opens, 60, 6)


@method("ASIA", family="DAY")
def asia(x):
    """Range of 00:00 to 07:00 UTC, broken during London's day."""
    return session(x, _days(x) * data.DAY, 420, 9)


@method("ROUND", family="DAY")
def round_price(x):
    """The first bar of a day that reaches a round thousand (from 100,000 on: five thousand) from above and closes over it: long. Mirrored: short."""
    step = np.where(x.c < 100_000, 1_000, 5_000)
    was = before(x.c)
    with with_nan():
        below, above = np.floor(was / step) * step, np.ceil(was / step) * step
        up, dn = _per_day(x, (x.l <= below) & (x.c > below), (x.h >= above) & (x.c < above))
    return x.both(up, dn, x.l, x.h)
