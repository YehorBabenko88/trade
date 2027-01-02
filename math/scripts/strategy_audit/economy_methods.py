"""Trading bitcoin on the numbers of the economy (``economy``), alone, together with the news (``news_methods``) and by a small model.

    use(directory)      reads ``economy.npz`` and ``news.npz``; before it the methods know nothing and say nothing

METHODS ``<LINE>_<RULE>``. "Good" is the side on which the line is usually said to help risky things (``economy.GOOD``). Every rule has its opposite,
so that whichever holds is seen; all act at the close of the first bar at which the number is known.
    SHOCK, SHOCKFADE    the last change is at least ``SHOCK`` usual changes: long when it is good, short when bad; the reverse
    TREND, TRENDFADE    the number crosses its mean of 20 values: with it; against it
    TURN, TURNFADE      it stood ``FAR`` spreads or more from its mean of a year and came back inside: with the way back; against it
    BREAK, BREAKFADE    the price leaves its range of 20 bars, and the month of the number agrees (``AGREE``): with the price; against it
    CATCH, CATCHFADE    the week of the number was good (``AGREE``) and the price did not rise, or bad and it did not fall: the price catches up; the reverse
``FOMC_*``  scheduled decisions of the American central bank. DRIFT: long a day before the statement (known from shares); FOLLOW: an hour after it, with the move
    since the last close before it. Their opposites: DRIFTFADE, FADE.
``<NEWS>_<LINE>_WITH|FADE``  number and news agree: a change of at least one usual change, and in the day before the topic was written about more than usual
    (``SOME``) with a tone on the same side; with both, against both.
``MATH_*``, calculated once a day at midnight UTC on days that were over:
    FAIR       the daily move of bitcoin explained by the shocks of the same day (ridge regression over the ``WINDOW`` days before); what stays unexplained is summed over
               20 days. ``RICH`` spreads too cheap: long, too dear: short
    NEXT       ridge regression of the NEXT day's move on shocks and months of all lines; a forecast beyond one spread of its own past forecasts is traded
    NEXTNEWS   the same with the tone and the burst of every topic of the news beside them
    SWITCH     a shock of ``MACRO`` is followed while the days of bitcoin run on (variance ratio of 5 days over ``USUAL`` days above one), faded while they turn back
    each with its opposite ``_FADE``.
All of it was written before any price was laid beside these numbers. A bar without known numbers says nothing.
"""
from __future__ import annotations

import numpy as np

from . import economy, news_methods as nm
from .data import DAY, MIN
from .economy import GOOD, LINES, MONTH, USUAL
from .known import before, highest, lowest, once
from .known_classic import with_nan

SHOCK, FAR, AGREE, SOME, RICH = 1.5, 2.0, 1.0, 2.0, 1.5
WINDOW, LEAST, RIDGE = 365, 180, .1                            # days; the ridge as a share of the days
RULES = ("SHOCK", "TREND", "TURN", "BREAK", "CATCH")
TOLD, FELT = ("FED", "INFLATION", "MARKETS", "TRADE", "WAR"), ("RATE2", "FEAR")
HOUR = 3_600_000
ECONOMY = None


def use(directory):
    global ECONOMY
    from pathlib import Path
    ECONOMY = economy.load(directory)
    if (Path(directory) / "news.npz").exists():
        nm.use(directory)
    return ECONOMY


def sides(x, s):
    """Signals of a column of sides: above 0 long, below 0 short."""
    s = np.nan_to_num(s)
    return x.both(s > 0, s < 0)


def closes(x):
    return x.t + x.width * MIN


def fresh(x, line):
    """(number of the value at each close, whether it became known since the close before)."""
    k = line.last(closes(x))
    return k, (k >= 0) & (k > np.r_[len(line.t), k[:-1]])


def rule(x, name, kind):
    """Side at every close, 0 where nothing is said."""
    if ECONOMY is None:
        return np.zeros(x.n)
    line, good = ECONOMY.lines[name], GOOD.get(name, 1)
    k, new = fresh(x, line)
    q = np.maximum(k, 0)
    with with_nan():
        if kind == "SHOCK":
            z = line.shock[q]
            return np.where(new & (np.abs(z) >= SHOCK), np.sign(z) * good, 0)
        if kind == "TREND":
            now, was = line.above[q], before(line.above)[q]
            return np.where(new & (now * was < 0), now * good, 0)
        if kind == "TURN":
            now, was = line.place[q], before(line.place)[q]
            return np.where(new & (np.abs(was) >= FAR) & (np.abs(now) < FAR), -np.sign(was) * good, 0)
        if kind == "BREAK":
            up, dn = once(x.c > before(highest(x.h, 20))), once(x.c < before(lowest(x.l, 20)))
            z = np.where(k >= 0, line.month[q], np.nan) * good
            return np.where(up & (z >= AGREE), 1, np.where(dn & (z <= -AGREE), -1, 0))
        if kind == "CATCH":
            move, z = x.c - before(x.c, max(1, 5 * DAY // (x.width * MIN))), line.week[q] * good
            return np.where(new & (z >= AGREE) & (move <= 0), 1, np.where(new & (z <= -AGREE) & (move >= 0), -1, 0))
    raise KeyError(kind)


def decision(x, kind):
    if ECONOMY is None:
        return np.zeros(x.n)
    end, out = closes(x), np.zeros(x.n)
    for t in ECONOMY.meetings:
        k = int(np.searchsorted(end, t - DAY if kind == "DRIFT" else t + HOUR))
        if k >= x.n or k == 0 or end[k] - (t - DAY if kind == "DRIFT" else t + HOUR) >= max(x.width * MIN, HOUR):
            continue
        if kind == "DRIFT":
            out[k] = 1 if end[k] < t else 0                                # a bar of a day may close only after the statement
        else:
            b = int(np.searchsorted(end, t, side="right")) - 1              # the last close before the statement
            out[k] = np.sign(x.c[k] - x.c[b]) if b >= 0 and k > b else 0
    return out


def both_say(x, topic, name):
    if ECONOMY is None or nm.TABLE is None:
        return np.zeros(x.n)
    line = ECONOMY.lines[name]
    k, new = fresh(x, line)
    burst, tone, _ = nm.TABLE.at(topic, closes(x), 96)
    with with_nan():
        z = line.shock[np.maximum(k, 0)] * GOOD.get(name, 1)
        return np.where(new & (np.abs(z) >= 1) & (burst >= SOME) & (tone * z > 0), np.sign(z), 0)


# ------------------------------------------------------------------ a small model of the days

def ridge(x, y):
    """Weights of a regression drawn towards zero, and the means it stands on."""
    a, b = x.mean(0), y.mean()
    u = x - a
    return np.linalg.solve(u.T @ u + RIDGE * len(x) * np.eye(x.shape[1]), u.T @ (y - b)), a, b


def taught(x, y, lag):
    """Forecast of ``y`` for every day from the ``WINDOW`` days whose ``y`` was over: ``lag`` 1 for the move of the next day, which is known a day later."""
    out, whole = np.full(len(y), np.nan), np.isfinite(x).all(1)
    good = whole & np.isfinite(y)
    for d in range(LEAST, len(y)):
        past = np.arange(max(0, d - WINDOW - lag), d - lag)                 # never the day itself, nor one whose move is not over
        past = past[good[past]]
        if whole[d] and len(past) >= LEAST:
            w, a, b = ridge(x[past], y[past])
            out[d] = (x[d] - a) @ w + b
    return out


def days_of(x):
    """(ends of whole days at midnight UTC, move of bitcoin in each in units of its usual daily move, number of the bar that closes it)."""
    end = closes(x)
    k = np.flatnonzero(end % DAY == 0)
    c = np.log(x.c[k])
    r = np.diff(c, prepend=np.nan)
    r[np.r_[DAY, np.diff(end[k])] != DAY] = np.nan
    usual = np.full(len(r), np.nan)
    usual[1:] = economy.rolling(r[1:], USUAL)[1]
    with with_nan():
        return end[k], np.clip(r / np.where(usual > 0, usual, np.nan), -4, 4), k


def inputs(when, news):
    """What is known at the end of each day: shocks that became known in it (none: 0) and months of the lines; tones and bursts of the topics."""
    cols = []
    for line in (ECONOMY.lines[n] for n in GOOD):
        k = line.last(when)
        new = (k >= 0) & (when - line.t[np.maximum(k, 0)] < DAY)
        cols += [np.where(k >= 0, np.where(new, line.at("shock", when), 0), np.nan), line.at("month", when)]
    if news:
        for topic in nm.LINES:
            burst, tone, _ = nm.TABLE.at(topic, when, 96)
            cols += [burst, np.where(np.isfinite(burst), np.nan_to_num(tone), np.nan)]       # too few articles for a tone: a usual one
    return np.clip(np.column_stack(cols), -4, 4)


def model(x, kind):
    if ECONOMY is None or (kind == "NEXTNEWS" and nm.TABLE is None):
        return np.zeros(x.n)
    when, r, bar = days_of(x)
    out, says = np.zeros(x.n), np.zeros(len(when))
    with with_nan():
        if kind == "SWITCH":
            line = ECONOMY.lines["MACRO"]
            k, new = line.last(when), np.zeros(len(when), bool)
            new[1:] = (k[1:] >= 0) & (k[1:] > k[:-1])
            z = line.shock[np.maximum(k, 0)]
            five = np.convolve(np.nan_to_num(r), np.ones(5))[:len(r)]
            a, b = economy.rolling(five, USUAL)[1], economy.rolling(np.nan_to_num(r), USUAL)[1]
            runs = a ** 2 / (5 * b ** 2)
            says = np.where(new & (np.abs(z) >= SHOCK) & np.isfinite(runs), np.sign(z) * np.where(runs > 1, 1, -1), 0)
        elif kind == "FAIR":
            shocks = inputs(when, False)[:, ::2]
            left = r - taught(shocks, r, 0)
            total = np.convolve(np.nan_to_num(left), np.ones(MONTH))[:len(r)]
            total[np.convolve(~np.isfinite(left), np.ones(MONTH))[:len(r)] > 2] = np.nan
            z = total / MONTH ** .5
            z[:MONTH] = np.nan
            says = np.where((z <= -RICH) & ~(before(z) <= -RICH), 1, np.where((z >= RICH) & ~(before(z) >= RICH), -1, 0))
        else:
            f = taught(inputs(when, kind == "NEXTNEWS"), np.r_[r[1:], np.nan], 1)
            spread = np.full(len(f), np.nan)
            seen = np.flatnonzero(np.isfinite(f))
            spread[seen] = economy.rolling(f[seen], USUAL)[1]
            says = np.where(np.abs(f) >= spread, np.sign(f), 0)
    out[bar] = np.nan_to_num(says)
    return out


METHODS = {}


def _add(name, other, f):
    METHODS[name] = lambda x: sides(x, f(x))
    METHODS[other] = lambda x: sides(x, -f(x))


for _n in LINES:
    for _r in RULES:
        _add(f"{_n}_{_r}", f"{_n}_{_r}FADE", lambda x, n=_n, r=_r: rule(x, n, r))
_add("FOMC_DRIFT", "FOMC_DRIFTFADE", lambda x: decision(x, "DRIFT"))
_add("FOMC_FOLLOW", "FOMC_FADE", lambda x: decision(x, "FOLLOW"))
for _t in TOLD:
    for _n in FELT:
        _add(f"{_t}_{_n}_WITH", f"{_t}_{_n}_FADE", lambda x, t=_t, n=_n: both_say(x, t, n))
for _k in ("FAIR", "NEXT", "NEXTNEWS", "SWITCH"):
    _add(f"MATH_{_k}", f"MATH_{_k}_FADE", lambda x, k=_k: model(x, k))
