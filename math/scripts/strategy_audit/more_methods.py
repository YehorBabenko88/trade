"""Known methods that were still missing after ``known`` and ``known_classic``: more indicators, volume, price charts without
time (Renko, point and figure, line break, Kagi), Wyckoff, figures, volatility breakouts, filters and regimes, the calendar.

Same rules as ``known``: closed bars only, a swing counts from the bar that confirms it, the parameters are those the methods
are taught with. Where a method learns something (``hmm``, the calendar) it learns from finished bars of the past alone.
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np

from . import data
from .engine import njit
from .known import _through, before, breakout, ema, falls, highest, join, lowest, once, pack, rises, sma, smooth, wilder, windows
from .known_classic import _days, _per_day, session, with_nan

METHODS = {}


def method(name):
    def keep(f):
        METHODS[name] = f
        return f
    return keep


def wma(x, k):
    w = np.arange(1, k + 1) / (k * (k + 1) / 2)
    return windows(x, k, lambda q, axis: q @ w)


def total(x, k):
    return windows(x, k, np.sum)


def true_range(x):
    with with_nan():
        return np.where(np.arange(x.n) > 0, np.maximum(x.h, before(x.c)) - np.minimum(x.l, before(x.c)), x.h - x.l)


def volume(x):
    return np.nan_to_num(x.v)


def nothing(x):
    return x.both(np.zeros(x.n, bool), np.zeros(x.n, bool))


# ---- indicators of trend

@method("TREND_AROON")
def aroon(x):
    """The newer of the highest high and the lowest low of 25 bars changes: with it."""
    up = windows(x.h, 26, lambda w, axis: 25 - np.argmax(w[:, ::-1], axis))
    dn = windows(x.l, 26, lambda w, axis: 25 - np.argmin(w[:, ::-1], axis))
    return x.both(rises(up, dn) & (up > 17.5), falls(up, dn) & (dn > 17.5))


@method("TREND_VORTEX")
def vortex(x):
    """VI+ of 14 bars crosses VI-."""
    with with_nan():
        r = total(true_range(x), 14)
        plus, minus = total(np.nan_to_num(np.abs(x.h - before(x.l))), 14) / r, total(np.nan_to_num(np.abs(x.l - before(x.h))), 14) / r
    return x.both(rises(plus, minus), falls(plus, minus))


@method("TREND_TRIX")
def trix(x):
    """The change of the threefold mean of 15 bars crosses its mean of 9."""
    line = ema(ema(ema(np.log(x.c), 15), 15), 15)
    line = line - before(line)
    signal = ema(line, 9)
    return x.both(rises(line, signal), falls(line, signal))


@method("TREND_HULL")
def hull(x):
    """Hull's mean of 20 bars turns."""
    y = 2 * wma(x.c, 10) - wma(x.c, 20)
    y = np.r_[np.full(19, np.nan), wma(y[19:], 4)] if x.n > 30 else np.full(x.n, np.nan)
    step = y - before(y)
    return x.both(rises(step, 0), falls(step, 0))


@njit(cache=True)
def _kama(c, k, fast, slow):
    out, y = np.full(len(c), np.nan), c[k] if len(c) > k else 0.0
    for i in range(k + 1, len(c)):
        way = 0.0
        for j in range(i - k + 1, i + 1):
            way += abs(c[j] - c[j - 1])
        e = abs(c[i] - c[i - k]) / way if way > 0 else 0.0
        a = (e * (fast - slow) + slow) ** 2
        y += a * (c[i] - y)
        out[i] = y
    return out


@method("TREND_KAMA")
def kama(x):
    """The close crosses Kaufman's adaptive mean (10, 2, 30)."""
    y = _kama(x.c, 10, 2 / 3, 2 / 31)
    return x.both(rises(x.c, y), falls(x.c, y))


@method("TREND_CHOPPINESS")
def choppiness(x):
    """The Choppiness index of 14 bars falls under 38.2: the market runs; with the move of those bars."""
    with with_nan():
        y = 100 * np.log10(total(true_range(x), 14) / (highest(x.h, 14) - lowest(x.l, 14))) / np.log10(14)
        move = x.c - before(x.c, 14)
    return x.both(falls(y, 38.2) & (move > 0), falls(y, 38.2) & (move < 0))


@method("TREND_GUPPY")
def guppy(x):
    """All six fast means (3 to 15) come above all six slow ones (30 to 60)."""
    fast, slow = (np.stack([ema(x.c, k) for k in ks]) for ks in ((3, 5, 8, 10, 12, 15), (30, 35, 40, 45, 50, 60)))
    with with_nan():
        return x.both(once(fast.min(0) > slow.max(0)), once(fast.max(0) < slow.min(0)))


@method("TREND_DEMA")
def double_mean(x):
    """The double exponential means of 12 and 26 bars cross."""
    a, b = (2 * ema(x.c, k) - ema(ema(x.c, k), k) for k in (12, 26))
    return x.both(rises(a, b), falls(a, b))


@method("TREND_TSMOM")
def time_series_momentum(x):
    """The move of the last 28 days changes its sign (at the close of a day): with it."""
    bars = 28 * 1440 // x.width
    k = np.flatnonzero((x.t // data.MIN + x.width) % 1440 == 0)
    way = np.sign(x.c - before(x.c, bars))[k]
    up, dn = np.zeros(x.n, bool), np.zeros(x.n, bool)
    up[k], dn[k] = (way > 0) & (before(way) <= 0), (way < 0) & (before(way) >= 0)
    return x.both(up, dn)


@njit(cache=True)
def _trail(h, l, c, atr, k, closes):
    """Side of a stop that only follows: ``k`` ATR from the extreme (or from the close)."""
    way, line = np.zeros(len(c), np.int64), np.full(len(c), np.nan)
    w, y = 0, np.nan
    for i in range(len(c)):
        if not atr[i] > 0:
            continue
        up, dn = (c[i] if closes else h[i]) - k * atr[i], (c[i] if closes else l[i]) + k * atr[i]
        if w == 0:
            w, y = 1, up
        elif w > 0:
            if c[i] < y:
                w, y = -1, dn
            else:
                y = max(y, up)
        elif c[i] > y:
            w, y = 1, up
        else:
            y = min(y, dn)
        way[i], line[i] = w, y
    return way, line


def _follow(x, k, span, closes):
    way, line = _trail(x.h, x.l, x.c, wilder(true_range(x), span), k, closes)
    was = np.r_[0, way[:-1]]
    return x.both((way == 1) & (was == -1), (way == -1) & (was == 1), line, line)


METHODS["TREND_CHANDELIER"] = lambda x: _follow(x, 3.0, 22, False)                                  # three ATR of 22 bars from the extreme
METHODS["TREND_UTBOT"] = lambda x: _follow(x, 1.0, 10, True)                                        # one ATR of 10 bars from the close


@method("TREND_TTM")
def ttm_squeeze(x):
    """Bollinger's bands leave Keltner's channel after being inside for at least six bars: with the momentum."""
    mid, sd, span = sma(x.c, 20), windows(x.c, 20, np.std), sma(true_range(x), 20)
    with with_nan():
        inside = 2 * sd < 1.5 * span
        long = lowest(before(inside.astype("f8")), 6) >= 1
        y = x.c - ((highest(x.h, 20) + lowest(x.l, 20)) / 2 + mid) / 2
        fire = ~inside & long & np.isfinite(span)
        return x.both(fire & (y > 0), fire & (y < 0), mid, mid)


# ---- oscillators

@method("OSC_CONNORS")
def connors(x):
    """Connors RSI (3, 2, 100) under 10 above the mean of 200 bars (over 90 below it): back to the trend, target the mean of 5."""
    with with_nan():
        step = np.sign(np.diff(x.c, prepend=x.c[0]))
        run = _streak(step.astype("i8"))
        d = np.diff(run, prepend=0)
        up, dn = wilder(np.maximum(d, 0), 2), wilder(np.maximum(-d, 0), 2)
        move = np.r_[0, np.diff(np.log(x.c))]
        rank = windows(move, 101, lambda w, axis: 100 * (w[:, :-1] < w[:, -1:]).mean(axis))
        y, mean, near = (x.strength(3) + 100 * up / (up + dn) + rank) / 3, sma(x.c, 200), sma(x.c, 5)
        return x.both(once((y < 10) & (x.c > mean)), once((y > 90) & (x.c < mean)), goal_up=near, goal_dn=near)


@njit(cache=True)
def _streak(way):
    out, run = np.zeros(len(way)), 0
    for i in range(len(way)):
        run = 0 if way[i] == 0 else (run + way[i] if run * way[i] > 0 else way[i])
        out[i] = run
    return out


@method("OSC_ULTIMATE")
def ultimate(x):
    """The Ultimate Oscillator (7, 14, 28) comes back over 30 or under 70."""
    with with_nan():
        low, r = np.fmin(x.l, before(x.c)), true_range(x)
        a, b, c = (total(x.c - low, k) / total(r, k) for k in (7, 14, 28))
        y = 100 * (4 * a + 2 * b + c) / 7
    return x.both(rises(y, 30), falls(y, 70))


@njit(cache=True)
def _fisher(raw):
    out, v, f = np.full(len(raw), np.nan), 0.0, 0.0
    for i in range(len(raw)):
        if raw[i] == raw[i]:
            v = min(max(.66 * (raw[i] - .5) + .67 * v, -.999), .999)
            f = .5 * np.log((1 + v) / (1 - v)) + .5 * f
            out[i] = f
    return out


@method("OSC_FISHER")
def fisher(x):
    """Fisher's transform of ten bars turns beyond 1.5: against the move."""
    mid = (x.h + x.l) / 2
    with with_nan():
        y = _fisher((mid - lowest(mid, 10)) / (highest(mid, 10) - lowest(mid, 10)))
    return x.both(rises(y, before(y)) & (before(y) < -1.5), falls(y, before(y)) & (before(y) > 1.5))


@method("OSC_WILLIAMS_R")
def williams_r(x):
    """Williams' %R of 14 bars comes back over -80 or under -20."""
    top, low = highest(x.h, 14), lowest(x.l, 14)
    with with_nan():
        y = -100 * (top - x.c) / (top - low)
    return x.both(rises(y, -80), falls(y, -20))


@method("OSC_STOCHRSI")
def stochastic_rsi(x):
    """%K of the RSI (14, 14, 3, 3) crosses %D under 20 or over 80."""
    r = x.rsi
    with with_nan():
        k = sma((r - lowest(r, 14)) / (highest(r, 14) - lowest(r, 14)) * 100, 3)
        d = sma(k, 3)
        return x.both(rises(k, d) & (d < 20), falls(k, d) & (d > 80))


@method("OSC_TSI")
def true_strength(x):
    """The True Strength Index (25, 13) crosses its mean of 7."""
    d = np.diff(x.c, prepend=x.c[0])
    with with_nan():
        y = ema(ema(d, 25), 13) / ema(ema(np.abs(d), 25), 13)
        s = ema(y, 7)
    return x.both(rises(y, s), falls(y, s))


@method("OSC_SCHAFF")
def schaff(x):
    """Schaff's trend cycle (23, 50, 10) comes over 25 or under 75."""
    def cycle(y):
        low, top = lowest(y, 10), highest(y, 10)
        with with_nan():
            return smooth(np.where(top > low, 100 * (y - low) / (top - low), np.nan), .5)
    y = cycle(cycle(ema(x.c, 23) - ema(x.c, 50)))
    return x.both(rises(y, 25), falls(y, 75))


@method("OSC_COPPOCK")
def coppock(x):
    """Coppock's curve (14, 11, 10) turns up under zero, down over zero."""
    with with_nan():
        y = x.c / before(x.c, 14) + x.c / before(x.c, 11) - 2
    y = np.r_[np.full(14, np.nan), wma(y[14:], 10)] if x.n > 30 else np.full(x.n, np.nan)
    step = y - before(y)
    with with_nan():
        return x.both(rises(step, 0) & (y < 0), falls(step, 0) & (y > 0))


@method("OSC_KST")
def know_sure_thing(x):
    """Pring's KST crosses its mean of 9."""
    with with_nan():
        y = sum(w * sma(x.c / before(x.c, a) - 1, b) for w, a, b in ((1, 10, 10), (2, 15, 10), (3, 20, 10), (4, 30, 15)))
    s = sma(y, 9)
    return x.both(rises(y, s), falls(y, s))


@method("OSC_WAVETREND")
def wavetrend(x):
    """WaveTrend (10, 21) crosses its mean of 4 under -53 or over 53."""
    p = (x.h + x.l + x.c) / 3
    with with_nan():
        e = ema(p, 10)
        y = ema((p - e) / (.015 * ema(np.abs(p - e), 10)), 21)
        s = sma(y, 4)
        return x.both(rises(y, s) & (y < -53), falls(y, s) & (y > 53))


# ---- volume

@method("VOLUME_MFI")
def money_flow(x):
    """The Money Flow index of 14 bars comes back over 20 or under 80."""
    p = (x.h + x.l + x.c) / 3
    d, flow = np.diff(p, prepend=p[0]), p * volume(x)
    with with_nan():
        up, dn = total(np.where(d > 0, flow, 0), 14), total(np.where(d < 0, flow, 0), 14)
        y = 100 * up / (up + dn)
    return x.both(rises(y, 20), falls(y, 80))


def _place(x):
    """Where the bar closed, -1 low to 1 high, times its volume."""
    with with_nan():
        return np.nan_to_num((2 * x.c - x.l - x.h) / (x.h - x.l)) * volume(x)


@method("VOLUME_CMF")
def chaikin_flow(x):
    """Chaikin's money flow of 20 bars goes over 0.05 or under -0.05."""
    with with_nan():
        y = total(_place(x), 20) / total(volume(x), 20)
    return x.both(rises(y, .05), falls(y, -.05))


@method("VOLUME_CHAIKIN")
def chaikin_oscillator(x):
    """Chaikin's oscillator (means of 3 and 10 of the accumulation line) crosses zero."""
    line = np.cumsum(_place(x))
    y = ema(line, 3) - ema(line, 10)
    return x.both(rises(y, 0), falls(y, 0))


@method("VOLUME_EOM")
def ease_of_movement(x):
    """Arms' ease of movement of 14 bars crosses zero."""
    mid = (x.h + x.l) / 2
    with with_nan():
        y = np.diff(mid, prepend=mid[0]) * (x.h - x.l) / np.maximum(volume(x), 1e-9)
    y = sma(y, 14)
    return x.both(rises(y, 0), falls(y, 0))


@method("VOLUME_KLINGER")
def klinger(x):
    """Klinger's oscillator (34, 55) crosses its mean of 13."""
    p = x.h + x.l + x.c
    force = volume(x) * np.sign(np.diff(p, prepend=p[0]))
    y = ema(force, 34) - ema(force, 55)
    s = ema(y, 13)
    return x.both(rises(y, s), falls(y, s))


@method("VOLUME_NVI")
def negative_volume(x):
    """The index that moves only on falling volume crosses its mean of 255."""
    v, r = volume(x), np.r_[0, np.diff(np.log(x.c))]
    line = np.cumsum(np.where(v < np.r_[np.inf, v[:-1]], r, 0))
    s = ema(line, 255)
    return x.both(rises(line, s), falls(line, s))


@method("VOLUME_BREAK")
def volume_break(x):
    """The close leaves the range of 20 bars with twice the usual volume: with it."""
    up, dn = breakout(x)
    with with_nan():
        big = volume(x) > 2 * before(sma(volume(x), 20))
    return x.both(once(up) & big, once(dn) & big)


@method("VOLUME_STOPPING")
def stopping_volume(x):
    """Volume spread analysis: twice the volume and a wide bar at the extreme of 20 bars that closes in its far half: against the move."""
    with with_nan():
        big = (volume(x) > 2 * before(sma(volume(x), 20))) & (x.h - x.l > 1.5 * x.atr)
        place = (x.c - x.l) / (x.h - x.l)
        return x.both(big & (x.l <= lowest(x.l, 20)) & (place > .5), big & (x.h >= highest(x.h, 20)) & (place < .5), x.l, x.h)


@method("VOLUME_NO_SUPPLY")
def no_supply(x):
    """Volume spread analysis: in a rising market a narrow falling bar with less volume than the two before; the next closes over it: with the trend."""
    v, mean = volume(x), sma(x.c, 50)
    with with_nan():
        quiet = (v < before(v)) & (v < before(v, 2)) & (x.h - x.l < .7 * x.atr)
        fell, rose = x.c < before(x.c), x.c > before(x.c)
        was = lambda q: np.r_[False, q[:-1]]                                                          # noqa: E731
        return x.both(was(quiet & fell & (x.c > mean)) & (x.c > before(x.h)), was(quiet & rose & (x.c < mean)) & (x.c < before(x.l)))


@method("ELDER_FORCE")
def force(x):
    """Elder's force index of 13 bars crosses zero."""
    y = ema(np.diff(x.c, prepend=x.c[0]) * volume(x), 13)
    return x.both(rises(y, 0), falls(y, 0))


@method("ELDER_RAY")
def elder_ray(x):
    """The mean of 13 rises, the bears' power is below zero and shrinks: long. Mirrored: short."""
    mean = ema(x.c, 13)
    bull, bear = x.h - mean, x.l - mean
    with with_nan():
        return x.both(once((mean > before(mean)) & (bear < 0) & (bear > before(bear))), once((mean < before(mean)) & (bull > 0) & (bull < before(bull))))


@method("ELDER_SCREEN")
def triple_screen(x):
    """Three screens: the mean of five times longer bars rises, the force index of 2 was below zero, the close passes the last high: long."""
    slow = ema(x.c, 65)
    f = ema(np.diff(x.c, prepend=x.c[0]) * volume(x), 2)
    with with_nan():
        return x.both(once((slow > before(slow, 5)) & (before(f) < 0) & (x.c > before(x.h))), once((slow < before(slow, 5)) & (before(f) > 0) & (x.c < before(x.l))),
                      np.fmin(x.l, before(x.l)), np.fmax(x.h, before(x.h)))


# ---- charts without time

@njit(cache=True)
def _renko(c, atr):
    """Direction of the last brick (one ATR of the moment it is laid); it turns after two bricks."""
    way, w, y = np.zeros(len(c), np.int64), 0, np.nan
    for i in range(len(c)):
        a = atr[i]
        if not a > 0:
            continue
        if y != y:
            y = c[i]
        move = c[i] - y
        if w >= 0 and move >= a or w < 0 and move >= 2 * a:
            w, y = 1, y + a * np.floor(move / a)
        elif w <= 0 and -move >= a or w > 0 and -move >= 2 * a:
            w, y = -1, y - a * np.floor(-move / a)
        way[i] = w
    return way


@method("CHART_RENKO")
def renko(x):
    """Renko bricks of one ATR turn: with them."""
    way = _renko(x.c, x.atr)
    was = np.r_[0, way[:-1]]
    return x.both((way == 1) & (was == -1), (way == -1) & (was == 1))


@njit(cache=True)
def _columns(c, atr, box, turn):
    """Point and figure on closes: +1 where a column of X passes the top of the one before, -1 mirrored."""
    out = np.zeros(len(c), np.int64)
    w, top, low, top0, low0, told = 0, np.nan, np.nan, np.nan, np.nan, False
    for i in range(len(c)):
        a = atr[i] * box
        if not a > 0:
            continue
        if w == 0:
            w, top, low = 1, c[i], c[i]
        elif w > 0:
            if c[i] >= top + a:
                top = top + a * np.floor((c[i] - top) / a)
            elif c[i] <= top - turn * a:
                top0, w, low, told = top, -1, c[i], False
        else:
            if c[i] <= low - a:
                low = low - a * np.floor((low - c[i]) / a)
            elif c[i] >= low + turn * a:
                low0, w, top, told = low, 1, c[i], False
        if w > 0 and not told and top > top0:
            out[i], told = 1, True
        elif w < 0 and not told and low < low0:
            out[i], told = -1, True
    return out


@method("CHART_PNF")
def point_and_figure(x):
    """Point and figure, box half an ATR, three boxes to turn: a column passes the one before it: with it."""
    y = _columns(x.c, x.atr, .5, 3)
    return x.both(y > 0, y < 0)


@njit(cache=True)
def _three_lines(c):
    way, w = np.zeros(len(c), np.int64), 0
    a, b = np.empty(len(c)), np.empty(len(c))                                                        # ends of the lines
    m = 0
    for i in range(len(c)):
        if m == 0:
            a[0], b[0], m, w = c[i], c[i], 1, 0
        else:
            top = low = b[m - 1]
            for k in range(max(0, m - 3), m):
                top, low = max(top, a[k], b[k]), min(low, a[k], b[k])
            if w >= 0 and c[i] > b[m - 1] or w < 0 and c[i] > top:
                a[m], b[m], w = (b[m - 1] if w >= 0 else a[m - 1]), c[i], 1
                m += 1
            elif w <= 0 and c[i] < b[m - 1] or w > 0 and c[i] < low:
                a[m], b[m], w = (b[m - 1] if w <= 0 else a[m - 1]), c[i], -1
                m += 1
        way[i] = w
    return way


@method("CHART_LINEBREAK")
def line_break(x):
    """Three line break turns: the close passes the last three lines."""
    way = _three_lines(x.c)
    was = np.r_[0, way[:-1]]
    return x.both((way == 1) & (was == -1), (way == -1) & (was == 1))


@njit(cache=True)
def _kagi(c, atr, k):
    """Thickness of the Kagi line (+1 yang, -1 yin): it changes where the line passes its last shoulder or waist; it turns after ``k`` ATR."""
    out, w, y, top, low, thick = np.zeros(len(c), np.int64), 0, np.nan, np.nan, np.nan, 0
    for i in range(len(c)):
        a = atr[i] * k
        if not a > 0:
            continue
        if w == 0:
            w, y = 1, c[i]
        elif w > 0:
            if c[i] > y:
                y = c[i]
            elif c[i] <= y - a:
                top, w, y = y, -1, c[i]
        else:
            if c[i] < y:
                y = c[i]
            elif c[i] >= y + a:
                low, w, y = y, 1, c[i]
        if w > 0 and y > top:
            thick = 1
        elif w < 0 and y < low:
            thick = -1
        out[i] = thick
    return out


@method("CHART_KAGI")
def kagi(x):
    """The Kagi line (turn: two ATR) becomes thick or thin: with it."""
    way = _kagi(x.c, x.atr, 2.0)
    was = np.r_[0, way[:-1]]
    return x.both((way == 1) & (was == -1), (way == -1) & (was == 1))


# ---- Wyckoff and figures

def _spring(x, loud):
    """A range of 40 bars not taller than 6 ATR, its edge pierced and the bar closed back inside: to the other edge."""
    top, low = before(highest(x.h, 40)), before(lowest(x.l, 40))
    v = volume(x)
    with with_nan():
        flat = top - low <= 6 * x.atr
        sound = (v > 1.5 * before(sma(v, 20))) if loud else (v < before(sma(v, 20)))
        return x.both(flat & sound & (x.l < low) & (x.c > low), flat & sound & (x.h > top) & (x.c < top), x.l, x.h, top, low)


METHODS["WYCKOFF_SPRING"] = lambda x: _spring(x, False)                                             # no supply behind the pierce
METHODS["WYCKOFF_SHAKEOUT"] = lambda x: _spring(x, True)                                            # a pierce on large volume


@method("WYCKOFF_STRENGTH")
def sign_of_strength(x):
    """The close leaves a range of 40 bars (at most 6 ATR) with a wide bar and large volume: with it, target the height of the range."""
    top, low, v = before(highest(x.h, 40)), before(lowest(x.l, 40)), volume(x)
    with with_nan():
        ok = (top - low <= 6 * x.atr) & (v > 1.5 * before(sma(v, 20))) & (x.h - x.l > x.atr)
        return x.both(ok & (x.c > top), ok & (x.c < low), (top + low) / 2, (top + low) / 2, 2 * top - low, 2 * low - top)


@method("FIGURE_TRIPLE")
def triple_top(x):
    """Three tops within half an ATR, the close under the lower of the lows between: short, target the height."""
    p, y, s, known = x.chain(5)
    a = x.atr[known]
    tops = y[:, [0, 2, 4]]
    ok = tops.max(1) - tops.min(1) <= .5 * a
    p, y, s, known = p[ok], y[ok], s[ok], known[ok]
    neck = np.where(s > 0, np.minimum(y[:, 1], y[:, 3]), np.maximum(y[:, 1], y[:, 3]))
    edge = np.where(s > 0, y[:, [0, 2, 4]].max(1), y[:, [0, 2, 4]].min(1))
    i = _through(x.c, -s, neck, known, p[:, 4] + 50, edge)
    return pack(i, -s, edge, 2 * neck - edge, [(p[:, k], y[:, k]) for k in range(5)])


@method("FIGURE_RECTANGLE")
def rectangle(x):
    """Two tops and two lows level within half an ATR; the first close beyond them: with it."""
    p, y, s, known = x.chain(4)
    a = .5 * x.atr[known]
    ok = (np.abs(y[:, 0] - y[:, 2]) <= a) & (np.abs(y[:, 1] - y[:, 3]) <= a)
    p, y, s, known = p[ok], y[ok], s[ok], known[ok]
    near, far = np.where(s > 0, np.maximum(y[:, 1], y[:, 3]), np.minimum(y[:, 1], y[:, 3])), np.where(s > 0, np.minimum(y[:, 0], y[:, 2]), np.maximum(y[:, 0], y[:, 2]))
    pts = [(p[:, k], y[:, k]) for k in range(4)]
    first, second = _through(x.c, s, near, known, known + 50, far), _through(x.c, -s, far, known, known + 50, near)
    return join([pack(first, s, far, 2 * near - far, pts), pack(second, -s, near, 2 * far - near, pts)])


@method("FIGURE_WEDGE")
def wedge(x):
    """Both edges rise and draw together, the close falls through the lower one: short, target the start of the wedge. Mirrored: long."""
    p, y, s, known = x.chain(5)                                         # s = 1: ends at a top
    z = y * s[:, None]
    up, low = (z[:, 4] - z[:, 0]) / (p[:, 4] - p[:, 0]), (z[:, 3] - z[:, 1]) / (p[:, 3] - p[:, 1])
    ok = (z[:, 2] > z[:, 0]) & (z[:, 4] > z[:, 2]) & (up > 0) & (low > up)
    p, y, s, known, low = p[ok], y[ok], s[ok], known[ok], low[ok]
    i = _line(x.c, s, y[:, 1], low * s, p[:, 1], known, known + 30, y[:, 4])
    return pack(i, -s, y[:, 4], y[:, 1], [(p[:, k], y[:, k]) for k in range(5)])


@njit(cache=True)
def _line(c, side, level, slope, origin, first, until, kill):
    """First close beyond a sloping line AGAINST ``side``; -1 when one closed beyond ``kill`` with it before."""
    out = np.full(len(side), -1)
    for k in range(len(side)):
        s = side[k]
        for j in range(first[k], min(len(c), until[k])):
            if (c[j] - kill[k]) * s > 0:
                break
            if (c[j] - level[k] - slope[k] * (j - origin[k])) * s < 0:
                out[k] = j
                break
    return out


@method("FIGURE_WOLFE")
def wolfe(x):
    """Wolfe's waves: point 5 passes the line 1-3 and is confirmed: against it, target the line 1-4 at that bar."""
    p, y, s, known = x.chain(5)                                         # s = 1: 1, 3, 5 are tops
    z = y * s[:, None]
    line = z[:, 0] + (z[:, 2] - z[:, 0]) / (p[:, 2] - p[:, 0]) * (p[:, 4] - p[:, 0])
    ok = (z[:, 2] > z[:, 0]) & (z[:, 3] > z[:, 1]) & (z[:, 3] < z[:, 0]) & (z[:, 4] >= line)
    p, y, s, known = p[ok], y[ok], s[ok], known[ok]
    goal = y[:, 0] + (y[:, 3] - y[:, 0]) / (p[:, 3] - p[:, 0]) * (known - p[:, 0])
    return pack(known, -s, y[:, 4], goal, [(p[:, k], y[:, k]) for k in range(5)])


@method("FIGURE_DRIVES")
def three_drives(x):
    """Three drives: the second and third extend the correction before them by 1.13 to 1.75 and take alike: against the third."""
    p, y, s, known = x.chain(6)                                         # start, drive 1, back, drive 2, back, drive 3
    z = y * s[:, None]
    with with_nan():
        a, b = (z[:, 3] - z[:, 2]) / (z[:, 1] - z[:, 2]), (z[:, 5] - z[:, 4]) / (z[:, 3] - z[:, 4])
    ok = (a >= 1.13) & (a <= 1.75) & (b >= 1.13) & (b <= 1.75) & (np.abs(a - b) <= .3)
    return pack(known[ok], -s[ok], y[ok, 5], y[ok, 4], [(p[ok, k], y[ok, k]) for k in range(6)])


# ---- volatility and the day

def _daily(x):
    d = data.resample(x.m, 1440)
    at = np.searchsorted(d["t"], x.day * data.DAY)
    return d, at


def _past_days(x, days):
    """Highest high, lowest low, highest and lowest close of the ``days`` whole days before each bar's own, and the open of its day."""
    d, at = _daily(x)
    known = lambda y: np.where(at >= days, y[np.clip(at - 1, 0, len(y) - 1)], np.nan)                # noqa: E731
    start = np.maximum.accumulate(np.where(np.r_[True, np.diff(x.day) > 0], np.arange(x.n), 0))
    fresh = (at >= 1) & (d["t"][np.clip(at - 1, 0, len(d["t"]) - 1)] == x.day * data.DAY - data.DAY)
    parts = [known(highest(d["h"], days)), known(lowest(d["l"], days)), known(highest(d["c"], days)), known(lowest(d["c"], days))]
    return [np.where(fresh, q, np.nan) for q in parts] + [x.o[start]]


@method("VOLATILITY_WILLIAMS")
def williams_break(x):
    """Larry Williams: the first close of a day half of yesterday's range beyond its open: with it."""
    if x.width >= 1440:
        return nothing(x)
    top, low, _, _, start = _past_days(x, 1)
    with with_nan():
        up, dn = _per_day(x, x.c > start + .5 * (top - low), x.c < start - .5 * (top - low))
    return x.both(up, dn, start, start)


@method("VOLATILITY_DUAL_THRUST")
def dual_thrust(x):
    """Dual Thrust of four days, half of the larger of (high - lowest close, highest close - low) beyond the open of the day."""
    if x.width >= 1440:
        return nothing(x)
    top, low, high_c, low_c, start = _past_days(x, 4)
    with with_nan():
        r = .5 * np.maximum(top - low_c, high_c - low)
        up, dn = _per_day(x, x.c > start + r, x.c < start - r)
    return x.both(up, dn, start - r, start + r)


@method("VOLATILITY_R_BREAKER")
def r_breaker(x):
    """R-Breaker: after the day passed the setup price (35 % of yesterday's move beyond its edge) the close falls back through the enter price: against it."""
    if x.width >= 1440:
        return nothing(x)
    h, l, c = x.yesterday
    top, low = np.full(x.n, np.nan), np.full(x.n, np.nan)
    for k in np.split(np.arange(x.n), np.flatnonzero(np.diff(x.day)) + 1):
        top[k], low[k] = np.maximum.accumulate(x.h[k]), np.minimum.accumulate(x.l[k])
    with with_nan():
        up, dn = _per_day(x, (low < l - .35 * (h - c)) & (x.c > 1.07 / 2 * (h + l) - .07 * h), (top > h + .35 * (c - l)) & (x.c < 1.07 / 2 * (h + l) - .07 * l))
    return x.both(up, dn, low, top)


@method("VOLATILITY_HV")
def historical_volatility(x):
    """Connors: the volatility of 6 bars under half of that of 100 after an inside or narrowest bar: with the close beyond it."""
    r = np.r_[0, np.diff(np.log(x.c))]
    wide = x.h - x.l
    with with_nan():
        ok = (windows(r, 6, np.std) < .5 * windows(r, 100, np.std)) & ((wide <= lowest(wide, 4)) | (x.h < before(x.h)) & (x.l > before(x.l)))
        was = np.r_[False, ok[:-1]]
        return x.both(was & (x.c > before(x.h)), was & (x.c < before(x.l)), before(x.l), before(x.h))


def _opens(x, zone, hour, minute):
    out = []
    for d in _days(x).tolist():
        day = datetime.fromtimestamp(d * 86_400, timezone.utc)
        if day.weekday() < 5:
            out.append(int(datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(zone)).timestamp() * 1000))
    return out


@method("SESSION_LONDON")
def opening_london(x):
    """Range of the first hour of London, Monday to Friday."""
    return session(x, _opens(x, "Europe/London", 8, 0), 60, 7)


@method("SESSION_NY30")
def opening_new_york_half(x):
    """Range of the first half hour of the New York stock session."""
    return session(x, _opens(x, "America/New_York", 9, 30), 30, 6)


@method("SESSION_TOKYO")
def opening_tokyo(x):
    """Range of the first hour of Tokyo, Monday to Friday."""
    return session(x, _opens(x, "Asia/Tokyo", 9, 0), 60, 6)


# ---- filters, regressions, regimes

@njit(cache=True)
def _kalman(y, q):
    """Slope of a local linear trend; noise of the observation 1, of the slope ``q`` per bar. Returns slope over its own error."""
    out = np.full(len(y), np.nan)
    a, b, p, r, s = y[0], 0.0, 1.0, 0.0, 1.0
    for i in range(1, len(y)):
        a += b
        p, r, s = p + 2 * r + s, r + s, s + q
        k, g = p / (p + 1), r / (p + 1)
        e = y[i] - a
        a, b = a + k * e, b + g * e
        p, r, s = p * (1 - k), r * (1 - k), s - g * r
        if i > 200:
            out[i] = b
    return out


@method("FILTER_KALMAN")
def kalman(x):
    """The slope of a Kalman filter of a local trend changes its sign."""
    y = _kalman(np.log(x.c), 1e-4)
    return x.both(rises(y, 0), falls(y, 0))


def _regression(y, k):
    """Value at the last bar of the line through ``k`` closes, its slope and the deviation round it."""
    u = np.arange(k) - (k - 1) / 2
    mean = sma(y, k)
    slope = windows(y, k, lambda w, axis: w @ u) / (u @ u)
    var = windows(y, k, np.var) - slope ** 2 * (u @ u) / k
    return mean + slope * u[-1], slope, np.sqrt(np.maximum(var, 0))


@method("FILTER_CHANNEL")
def regression_channel(x):
    """The close comes back inside two deviations of the line through 100 closes: to the line."""
    line, _, sd = _regression(x.c, 100)
    return x.both(rises(x.c, line - 2 * sd), falls(x.c, line + 2 * sd), goal_up=line, goal_dn=line)


@method("FILTER_SLOPE")
def regression_slope(x):
    """The line through 50 closes explains at least 80 % of them: with it."""
    _, slope, sd = _regression(x.c, 50)
    with with_nan():
        fit = 1 - sd ** 2 / windows(x.c, 50, np.var) >= .8
        return x.both(once(fit & (slope > 0)), once(fit & (slope < 0)))


@method("FILTER_NADARAYA")
def nadaraya_watson(x):
    """The close comes back inside three mean deviations of a kernel mean (width 8) that looks only backwards: to the mean."""
    w = np.exp(-np.arange(99, -1, -1.0) ** 2 / (2 * 8 ** 2))
    line = windows(x.c, 100, lambda q, axis: q @ (w / w.sum()))
    with with_nan():
        off = np.abs(x.c - line)
    band = np.full(x.n, np.nan)
    if x.n > 200:
        band[99:] = 3 * sma(off[99:], 100)
    return x.both(rises(x.c, line - band), falls(x.c, line + band), goal_up=line, goal_dn=line)


@method("FILTER_OU")
def ornstein_uhlenbeck(x):
    """The last 100 closes return to their mean (half life 2 to 30 bars) and the price is two deviations away: to the mean."""
    y = np.log(x.c)
    a, b = before(y), y
    mean_a, mean_b = sma(np.nan_to_num(a, nan=y[0]), 100), sma(b, 100)
    a = np.nan_to_num(a, nan=y[0])
    base = y[0]
    cov = sma((a - base) * (b - base), 100) - (mean_a - base) * (mean_b - base)
    with with_nan():
        rho = cov / windows(a, 100, np.var)
        half, sd = -np.log(2) / np.log(np.where((rho > 0) & (rho < 1), rho, np.nan)), windows(y, 100, np.std)
        z, ok = (y - mean_b) / sd, (half >= 2) & (half <= 30)
        goal = np.exp(mean_b)
        return x.both(once(ok & (z < -2)), once(ok & (z > 2)), goal_up=goal, goal_dn=goal)


def _variance_ratio(x, lag=4, k=200):
    y = np.log(x.c)
    with with_nan():
        one, many = np.nan_to_num(y - before(y)), np.nan_to_num(y - before(y, lag))
        return windows(many, k, np.var) / (lag * windows(one, k, np.var))


def _regime(x, trend):
    ratio, (up, dn) = _variance_ratio(x), breakout(x)
    with with_nan():
        ok = ratio > 1.15 if trend else ratio < .85
    up, dn = once(up) & ok, once(dn) & ok
    return x.both(up, dn) if trend else x.both(dn, up, x.l, x.h)


METHODS["REGIME_VR_TREND"] = lambda x: _regime(x, True)                                             # moves go on: a breakout of 20 bars with it
METHODS["REGIME_VR_REVERT"] = lambda x: _regime(x, False)                                           # moves are taken back: against it


@njit(cache=True)
def _filter(r, mean, var, stay, start):
    """Filtered probability of state 1 and the likelihood of two Gaussian states."""
    p, out, like = start, np.empty(len(r)), 0.0
    for i in range(len(r)):
        q = p * stay[1] + (1 - p) * (1 - stay[0])
        a = np.exp(-.5 * (r[i] - mean[0]) ** 2 / var[0]) / np.sqrt(var[0]) * (1 - q)
        b = np.exp(-.5 * (r[i] - mean[1]) ** 2 / var[1]) / np.sqrt(var[1]) * q
        p = b / (a + b) if a + b > 0 else q
        like += np.log(max(a + b, 1e-300))
        out[i] = p
    return out, like


@njit(cache=True)
def _learn(r, rounds):
    """Baum and Welch for two Gaussian states with their own mean and variance."""
    m, v, n = r.mean(), r.var(), len(r)
    mean, var, stay, start = np.array([m - .5 * v ** .5, m + .5 * v ** .5]), np.array([v, v]), np.array([.95, .95]), .5
    for _ in range(rounds):
        f, like = _filter(r, mean, var, stay, start)
        g, last = np.empty(n), f[-1]                                     # smoothed
        g[-1] = last
        kept, left = np.zeros(2), np.zeros(2)
        for i in range(n - 2, -1, -1):
            q = f[i] * stay[1] + (1 - f[i]) * (1 - stay[0])
            one = g[i + 1] * f[i] * stay[1] / max(q, 1e-300)
            zero = (1 - g[i + 1]) * (1 - f[i]) * stay[0] / max(1 - q, 1e-300)
            g[i] = one + (1 - g[i + 1]) * f[i] * (1 - stay[1]) / max(1 - q, 1e-300)
            kept[1] += one
            kept[0] += zero
            left[1] += g[i]
            left[0] += 1 - g[i]
        for s in range(2):
            w = g if s else 1 - g
            total = max(w.sum(), 1e-9)
            mean[s] = (w * r).sum() / total
            var[s] = max((w * (r - mean[s]) ** 2).sum() / total, v * 1e-3)
            stay[s] = min(max(kept[s] / max(left[s], 1e-9), .5), .999)
        start = g[0]
    return mean, var, stay, start


@method("REGIME_HMM")
def hidden_markov(x):
    """Two hidden states of the market, learned each half year on the 5,000 bars before it: the state with the higher mean
    becomes 80 % likely: long, the lower one: short. Nothing where both means have the same sign."""
    r = np.r_[0, np.diff(np.log(x.c))] * 1e2
    half = np.array([d.year * 2 + (d.month > 6) for d in (datetime.fromtimestamp(t / 1000, timezone.utc) for t in x.t.tolist())])
    likely, ok = np.full(x.n, np.nan), np.zeros(x.n, bool)
    for a in np.flatnonzero(np.diff(half)) + 1:
        b = a + int(np.searchsorted(half[a:], half[a], side="right"))
        past = r[max(0, a - 5000):a]
        if len(past) < 300:
            continue
        mean, var, stay, _ = _learn(past, 60)
        high = int(mean[1] > mean[0])
        p = _filter(r[max(0, a - 300):b], mean, var, stay, .5)[0][a - max(0, a - 300):]
        likely[a:b], ok[a:b] = p if high else 1 - p, mean[high] > 0 > mean[1 - high]
    with with_nan():
        return x.both(rises(likely, .8) & ok, falls(likely, .2) & ok)


# ---- the calendar

@njit(cache=True)
def _slots(move, slot, count, least):
    """t of the mean move of each bar's NEXT slot over its earlier appearances (``move[i]``: of the bar i itself)."""
    n, s, q, out = np.zeros(count), np.zeros(count), np.zeros(count), np.zeros(len(move))
    for i in range(len(move)):
        k = slot[i]
        if move[i] == move[i]:
            n[k] += 1
            s[k] += move[i]
            q[k] += move[i] ** 2
        k = (slot[i] + 1) % count
        if n[k] >= least:
            v = q[k] / n[k] - (s[k] / n[k]) ** 2
            out[i] = s[k] / n[k] / np.sqrt(v / n[k]) if v > 0 else 0.0
    return out


def _next_slot(x, slot, count, least):
    """Signals where the past mean of the coming slot is two errors from zero."""
    y = _slots(np.log(x.c / x.o), slot, count, least)
    return x.both(y > 2, y < -2)


@method("CALENDAR_HOUR")
def hour_of_day(x):
    """The coming bar of the day rose (fell) on average on all days before, by more than two errors, at least 90 days: with it."""
    if x.width >= 1440:
        return nothing(x)
    return _next_slot(x, x.t % data.DAY // (x.width * data.MIN), 1440 // x.width, 90)


@method("CALENDAR_WEEK")
def hour_of_week(x):
    """The same for the place in the week, at least 40 weeks."""
    return _next_slot(x, (x.t // data.MIN - 4 * 1440) % 10080 // x.width, 10080 // x.width, 40)


@method("CALENDAR_MONTH_TURN")
def turn_of_month(x):
    """Long at the last close before the last day of a month (the days round the turn are said to rise)."""
    after = [datetime.fromtimestamp((t + x.width * data.MIN) / 1000, timezone.utc) for t in x.t.tolist()]
    last = np.array([a.hour == 0 and a.minute == 0 and datetime.fromtimestamp(a.timestamp() + 86_400, timezone.utc).day == 1 for a in after], bool)
    return x.both(last, np.zeros(x.n, bool))


@method("CALENDAR_WEEKEND")
def weekend(x):
    """The move from Friday's New York close to Sunday 22:00 UTC is taken back: against it, when it is more than one ATR of a day."""
    minute = (x.t // data.MIN + x.width - 4 * 1440) % 10080                                         # of the close, from Monday 00:00 UTC
    if x.width >= 1440:
        return nothing(x)
    at = minute == 6 * 1440 + (1320 if x.width <= 60 else 1200)
    friday = before(x.c, (2 * 1440) // x.width)
    with with_nan():
        big = np.abs(x.c - friday) > x.atr * np.sqrt(1440 / x.width)
        return x.both(at & big & (x.c < friday), at & big & (x.c > friday), goal_up=friday, goal_dn=friday)

