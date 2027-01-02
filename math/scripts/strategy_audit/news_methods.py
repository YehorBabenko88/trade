"""Trading the news (``gdelt``): what was written in the last hours, how unusual it was, how it sounded, and what the price did with it.

    use(directory)      the table of ``gdelt.join``; before it the methods have no news and say nothing

TWO NUMBERS of every topic, at every close, from files known by then (``Table.at``):
    burst   how many more articles than expected, in standard errors of a count: 2 (sqrt(n + 3/8) - sqrt(E + 3/8)). Expected is the topic's share of all articles
            in the ``USUAL`` days before, times all articles now: nights, weekends and the slow shrinking of the source cancel.
    tone    mean tone now less the mean of the ``USUAL`` days, in standard errors of a mean of so many articles; none with fewer than ``FEW``.
The window is the last hour on bars of 15m and 1h, four hours on 4h, a day on 1d. ``LINES`` are the topics, ``WORLD`` (tone of everything) and
``CONFLICT`` (hostile deeds between great countries among all new events).
METHODS ``<LINE>_<RULE>``, the sides of a pair are each other's opposite, so that whichever holds is seen:
    FOLLOW, FADE        a burst begins (``BURST``): with the move of the price over the window, against it
    GOODBAD, CONTRARY   a burst begins: long when its tone is better than usual, short when worse; the reverse
    TONEWITH, TONEAGAINST  the tone leaves its usual range (``TONE``), however many articles there are: with it, against it
    PEAK                a burst in the last four bars, the price at the extreme of 50 bars, and a bar that closes back: the turn
    BREAK               the close leaves the range of 20 bars while there is news: with it
    EMPTY               the same while there is less news than usual: against it
    DEAF                a burst that did not move the price by half an ATR: against the tone (bad news that no longer hurts)
    RELIEF              the burst of the last twelve bars is over: against the move since it began
``HEADLINES_*``: words of a rise less words of a fall in the headlines about crypto: with them, against them.
All of it was written before any price was laid beside the news. A bar without known news says nothing.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from . import gdelt
from .data import DAY, MIN
from .known import before, highest, lowest, once
from .known_classic import with_nan

USUAL, FEW, BURST, TONE, SOME = 30, 3, 3.0, 2.5, 2.0
WINDOW = {1: 4, 3: 4, 5: 4, 15: 4, 30: 4, 60: 4, 240: 16, 1440: 96}                     # quarters of an hour
LINES = (*gdelt.TOPICS[1:], "WORLD", "CONFLICT")
RULES = ("FOLLOW", "FADE", "GOODBAD", "CONTRARY", "TONEWITH", "TONEAGAINST", "PEAK", "BREAK", "EMPTY", "DEAF", "RELIEF")
OPPOSITE = {"FADE": "FOLLOW", "CONTRARY": "GOODBAD", "TONEAGAINST": "TONEWITH"}
TABLE = None


def excess(n, expected):
    """Standard errors by which a count is above its expectation (Anscombe)."""
    return 2 * (np.sqrt(n + .375) - np.sqrt(np.maximum(expected, 0) + .375))


class Table:
    """Quarters of an hour without holes in time; running sums, so that every window costs nothing."""

    def __init__(self, t, x, columns):
        step = gdelt.QUARTER
        grid = np.arange(t[0], t[-1] + step, step)
        full = np.full((len(grid), x.shape[1]), np.nan)
        full[(t - t[0]) // step] = x
        self.t, self.have = grid, np.r_[0, np.cumsum(np.isfinite(full[:, 0]))]
        self.sums = {c: np.r_[0, np.cumsum(np.nan_to_num(full[:, k]))] for k, c in enumerate(columns)}

    def last(self, when):
        """Number of quarters known at ``when``."""
        return np.searchsorted(self.t + gdelt.LATE, when, side="right")

    def span(self, name, b, k):
        """Sum over the ``k`` quarters before number ``b``."""
        s = self.sums[name]
        return s[b] - s[np.maximum(b - k, 0)]

    def at(self, line, when, k):
        """(burst, tone, articles) of a line at the moments ``when`` over the last ``k`` quarters; NaN where news or their usual measure are not known."""
        b = self.last(when)
        a, usual = np.maximum(b - k, 0), USUAL * DAY // gdelt.QUARTER
        fresh = (b >= k) & (when - (self.t[np.maximum(b - 1, 0)] + gdelt.LATE) < 2 * gdelt.QUARTER)
        seen, was = self.have[b] - self.have[a], self.have[a] - self.have[np.maximum(a - usual, 0)]
        ok = fresh & (seen >= .75 * k) & (was >= usual / 2)
        with with_nan():
            if line == "CONFLICT":
                now, old = self.span("great_deeds_bad", b, k), self.span("great_deeds_bad", a, usual)
                every, all_old = (sum(self.span(c, *q) for c in gdelt.EVENTS[:4]) for q in ((b, k), (a, usual)))
                tone = self.span("goldstein", b, k) / every - self.span("goldstein", a, usual) / all_old
                burst, tone = excess(now, every * old / all_old), tone * np.sqrt(every) / 5.0          # Goldstein's scale has a spread of about five
            else:
                name = "ALL" if line == "WORLD" else line
                now, old, every, all_old = (self.span(f"{q}_n", *w) for q, w in ((name, (b, k)), (name, (a, usual)), ("ALL", (b, k)), ("ALL", (a, usual))))
                mean, square = self.span(f"{name}_tone", a, usual) / old, self.span(f"{name}_tone2", a, usual) / old
                tone = (self.span(f"{name}_tone", b, k) / now - mean) * np.sqrt(now) / np.sqrt(np.maximum(square - mean ** 2, 1e-9))
                tone = np.where((now >= FEW) & (old >= 10 * FEW), tone, np.nan)
                burst = excess(now, every * old / all_old) if line != "WORLD" else excess(now, old * seen / was)
        return tuple(np.where(ok, v, np.nan) for v in (burst, tone, now))


def use(directory):
    global TABLE
    with np.load(Path(directory) / "news.npz") as z:
        TABLE = Table(z["t"], z["x"].astype("f8"), z["columns"].tolist())
    return TABLE


def of(x, line):
    """(burst, tone, articles) at the closes of a frame; kept on the frame."""
    kept = x.__dict__.setdefault("_news", {})
    if line not in kept:
        kept[line] = TABLE.at(line, x.t + x.width * MIN, WINDOW[x.width]) if TABLE else (np.full(x.n, np.nan),) * 3
    return kept[line]


def span_of(x):
    """Bars of the window."""
    return max(1, WINDOW[x.width] * 15 // x.width)


def rule(x, line, name):
    if name in OPPOSITE:
        z = rule(x, line, OPPOSITE[name])
        up, dn = np.zeros(x.n, bool), np.zeros(x.n, bool)
        up[z["i"][z["side"] < 0]] = dn[z["i"][z["side"] > 0]] = True
        return x.both(up, dn)
    burst, tone, _ = of(x, line)
    w = span_of(x)
    with with_nan():
        begins = (burst >= BURST) & (before(burst) < BURST)
        move = x.c - before(x.c, w)
        if name == "FOLLOW":
            return x.both(begins & (move > 0), begins & (move < 0))
        if name == "GOODBAD":
            return x.both(begins & (tone > 0), begins & (tone < 0))
        if name == "TONEWITH":
            return x.both((tone >= TONE) & (before(tone) < TONE), (tone <= -TONE) & (before(tone) > -TONE))
        if name == "PEAK":
            news = highest(burst, 4) >= BURST
            top, low = x.h >= highest(x.h, 50), x.l <= lowest(x.l, 50)
            mid = (x.h + x.l) / 2
            return x.both(news & low & (x.c > mid) & (x.c > x.o), news & top & (x.c < mid) & (x.c < x.o))
        if name in ("BREAK", "EMPTY"):
            up, dn = once(x.c > before(highest(x.h, 20))), once(x.c < before(lowest(x.l, 20)))
            return x.both(up & (burst >= SOME), dn & (burst >= SOME)) if name == "BREAK" else x.both(dn & (burst < 0), up & (burst < 0))
        if name == "DEAF":
            still = begins & (np.abs(move) < .5 * x.atr * np.sqrt(w))
            return x.both(still & (tone < 0), still & (tone > 0))
        if name == "RELIEF":
            start = np.maximum.accumulate(np.where(begins, np.arange(x.n), -1))
            age = np.arange(x.n) - start
            over = (start >= 0) & (age > 0) & (age <= 12) & (burst < .5) & (before(burst) >= .5)
            since = x.c - x.o[np.maximum(start, 0)]
            first = over & (np.maximum.accumulate(np.where(before(over.astype("f8")) > 0, np.arange(x.n), -1)) <= start)      # once after each burst
            return x.both(first & (since < 0), first & (since > 0))
    raise KeyError(name)


def headlines(x, way):
    """Headlines about crypto with words of a rise less those with words of a fall, in standard errors, leave their usual range."""
    if not TABLE:
        return x.both(np.zeros(x.n, bool), np.zeros(x.n, bool))
    when, k = x.t + x.width * MIN, WINDOW[x.width]
    b = TABLE.last(when)
    a, usual = np.maximum(b - k, 0), USUAL * DAY // gdelt.QUARTER
    known = np.isfinite(of(x, "CRYPTO")[0])
    with with_nan():
        rise, fall = (TABLE.span(f"{q}_n", b, k) for q in ("RISE", "FALL"))
        rise0, fall0 = (TABLE.span(f"{q}_n", a, usual) for q in ("RISE", "FALL"))
        usually = (rise0 - fall0) / np.maximum(rise0 + fall0, 1)
        z = np.where(known & (rise + fall >= FEW), (rise - fall - usually * (rise + fall)) / np.sqrt(rise + fall), np.nan)
        up, dn = (z >= SOME) & ~(before(z) >= SOME), (z <= -SOME) & ~(before(z) <= -SOME)
    return x.both(up, dn) if way > 0 else x.both(dn, up)


METHODS = {f"{a}_{r}": (lambda x, a=a, r=r: rule(x, a, r)) for a in LINES for r in RULES}
METHODS |= {"HEADLINES_WITH": lambda x: headlines(x, 1), "HEADLINES_AGAINST": lambda x: headlines(x, -1)}
