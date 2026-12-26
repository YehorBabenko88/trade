"""Levels of every timeframe, what price did at them, and what the tape and the book showed then.

Levels (``FAMILIES``): confirmed swing extremes (two bars on each side, as
``research.smc``) of 5m, 15m, 1h, 4h and 1d bars, and the high and low of each
completed hour, 4 h, day and week (the rule of Grid's ``historical_levels``).
A level exists from the close of the bar that completes it.

Events, each decided at the CLOSE of bar ``i`` (``dir`` is the side of the trade
it suggests; ``s`` = +1 for a level above the price, -1 below):

* ``BREAK``: first close beyond the level; dir = s. ``held`` is its LABEL (no
  close back within the next ``CONFIRM`` bars): known later, never an input;
* ``FALSE``: pierced and closed back in the same bar, or a close back within
  ``CONFIRM`` bars after a close beyond; dir = -s;
* ``BOUNCE``: came within ``NEAR`` ATR without piercing; dir = -s;
* ``RETEST``: after a held break, the first return to within ``NEAR`` ATR of the
  level that closes on the far side again; dir = s.

A level ends with its held break (after the retest or ``RETEST_BARS``) or after
``MAX_AGE`` bars. Of several levels with the same event at one bar the oldest is
kept: one move is one event.
"""
from __future__ import annotations

import numpy as np

from . import data
from .engine import njit
from .signals import day_profiles, mean_last, previous_day

BREAK, FALSE, BOUNCE, RETEST = 0, 1, 2, 3
KINDS = ("BREAK", "FALSE", "BOUNCE", "RETEST")
CONFIRM, RETEST_BARS, MAX_AGE = 3, 50, 300
NEAR, AWAY = .1, .5                 # ATR
# name: (minutes of the level's own bars, minutes of the bars the price is watched on, swing or period extreme)
FAMILIES = {"swing_5m": (5, 5, True), "swing_15m": (15, 15, True), "swing_1h": (60, 60, True), "swing_4h": (240, 240, True),
            "swing_1d": (1440, 1440, True), "period_1h": (60, 5, False), "period_4h": (240, 15, False),
            "period_1d": (1440, 60, False), "period_1w": (10080, 240, False)}
CLOSE_TO = .0015                    # two levels within 0.15 % are one zone


def atr(b, n=20):
    prev = np.r_[b["o"][:1], b["c"][:-1]]
    tr = np.maximum(b["h"] - b["l"], np.maximum(np.abs(b["h"] - prev), np.abs(b["l"] - prev)))
    return mean_last(tr, n)


def swings(b):
    """(price, side, known at) of confirmed swing extremes."""
    h, l, t = b["h"], b["l"], b["t"]
    step = int(np.diff(t).min()) if len(t) > 1 else 0
    i = np.arange(2, len(t) - 2)
    top = (h[i] > h[i - 1]) & (h[i] > h[i - 2]) & (h[i] > h[i + 1]) & (h[i] > h[i + 2])
    low = (l[i] < l[i - 1]) & (l[i] < l[i - 2]) & (l[i] < l[i + 1]) & (l[i] < l[i + 2])
    return _merge(h[i[top]], l[i[low]], t[i[top] + 2] + step, t[i[low] + 2] + step)


def periods(b, minutes):
    known = b["t"] + minutes * data.MIN
    return _merge(b["h"], b["l"], known, known)


def _merge(up, down, t_up, t_down):
    price, side = np.r_[up, down], np.r_[np.ones(len(up), "i8"), -np.ones(len(down), "i8")]
    known = np.r_[t_up, t_down]
    k = np.argsort(known, kind="stable")
    return price[k], side[k], known[k]


@njit(cache=True)
def _put(ev, k, i, kind, side, level, extreme, visits, age, held, q):
    ev[k, 0], ev[k, 1], ev[k, 2], ev[k, 3], ev[k, 4] = i, kind, side, level, extreme
    ev[k, 5], ev[k, 6], ev[k, 7], ev[k, 8] = visits, age, held, q


@njit(cache=True)
def _scan(h, l, c, a, price, side, start, near, away_k, max_age, confirm, retest):
    cap = 16 * len(price) + 16
    ev = np.empty((cap, 9))
    dead = np.empty(len(price), np.int64)
    n, k = len(c), 0
    for q in range(len(price)):
        L, s, i0 = price[q], side[q], start[q]
        dead[q] = n
        if i0 >= n or i0 < 1 or (c[i0 - 1] - L) * s > 0:
            dead[q] = i0
            continue
        visits, away = 0, True
        i = i0
        last = min(n, i0 + max_age)
        alive = True
        while i < last and alive and k < cap - 4:
            if not a[i] > 0:                    # no event before the ATR exists: a level broken by then is gone
                if (c[i] - L) * s > 0:
                    dead[q] = i
                    alive = False
                i += 1
                continue
            reach = ((h[i] if s > 0 else l[i]) - L) * s
            if reach < -near * a[i]:
                if (L - c[i]) * s > away_k * a[i]:
                    away = True
                i += 1
                continue
            if (c[i] - L) * s > 0:
                row = k
                edge = l[i] if s > 0 else h[i]
                _put(ev, k, i, BREAK, s, L, edge, visits, i - i0, -1, q)
                k += 1
                top = h[i] if s > 0 else l[i]
                back = -1
                for j in range(i + 1, min(n, i + 1 + confirm)):
                    top = max(top, h[j]) if s > 0 else min(top, l[j])
                    if (c[j] - L) * s < 0:
                        back = j
                        break
                visits += 1
                if back >= 0:
                    ev[row, 7] = 0
                    _put(ev, k, back, FALSE, -s, L, top, visits, back - i0, -1, q)
                    k += 1
                    away = False
                    i = back + 1
                    continue
                if i + confirm < n:
                    ev[row, 7] = 1
                j = i + confirm + 1
                while j < min(n, i + confirm + 1 + retest):
                    if ((l[j] if s > 0 else h[j]) - L) * s <= near * a[j]:
                        if (c[j] - L) * s > 0:
                            _put(ev, k, j, RETEST, s, L, l[j] if s > 0 else h[j], visits, j - i0, -1, q)
                            k += 1
                        break
                    j += 1
                dead[q] = min(j, n)
                alive = False
                continue
            if away:
                visits += 1
                _put(ev, k, i, FALSE if reach > 0 else BOUNCE, -s, L, h[i] if s > 0 else l[i], visits, i - i0, -1, q)
                k += 1
                away = False
            i += 1
        if alive:
            dead[q] = last
    return ev[:k], dead


@njit(cache=True)
def _near_any(at, x, price, known, dead, tol, span):
    """1 where a level known at ``at`` and not ended lies within ``tol`` of ``x``. ``known`` ascending."""
    out = np.zeros(len(at), np.int64)
    first = 0
    for k in range(len(at)):
        while first < len(price) and known[first] < at[k] - span:
            first += 1
        for q in range(first, len(price)):
            if known[q] > at[k]:
                break
            if dead[q] > at[k] and abs(price[q] / x[k] - 1) <= tol:
                out[k] = 1
                break
    return out


@njit(cache=True)
def _next_beyond(at, floor, side, price, known, dead, span, best):
    """Nearest known live level at or beyond ``floor`` in the direction ``side``; updates ``best``."""
    first = 0
    for k in range(len(at)):
        while first < len(price) and known[first] < at[k] - span:
            first += 1
        for q in range(first, len(price)):
            if known[q] > at[k]:
                break
            if dead[q] > at[k] and (price[q] - floor[k]) * side[k] >= 0 and not (best[k] - price[q]) * side[k] <= 0:
                best[k] = price[q]


class Levels:
    """Every family of levels with its events, on bars built from the minutes."""

    def __init__(self, m):
        self.m = m
        self.bars = {n: data.resample(m, n) for n in sorted({x for f in FAMILIES.values() for x in f[:2]})}
        self.atr = {n: atr(b) for n, b in self.bars.items()}
        self.sets, self.events = {}, {}
        for name, (own, watch, swing) in FAMILIES.items():
            b, w = self.bars[own], self.bars[watch]
            price, side, known = swings(b) if swing else periods(b, own)
            step = watch * data.MIN
            start = np.searchsorted(w["t"], known)
            ev, dead = _scan(w["h"], w["l"], w["c"], self.atr[watch], price, side, start, NEAR, AWAY, MAX_AGE, CONFIRM, RETEST_BARS)
            ends = np.r_[w["t"] + step, w["t"][-1] + 2 * step]
            self.sets[name] = {"price": price, "side": side, "known": known, "dead": ends[np.minimum(dead, len(w["t"]))],
                               "span": MAX_AGE * step}
            self.events[name] = self._table(name, watch, w, ev)

    def _table(self, name, watch, w, ev):
        order = np.lexsort((-ev[:, 6], ev[:, 2], ev[:, 1], ev[:, 0]))      # the oldest level first
        ev = ev[order]
        same = np.r_[False, (np.diff(ev[:, :3], axis=0) == 0).all(1)][:len(ev)]      # no event: no rows
        ev = ev[~same]
        i = ev[:, 0].astype("i8")
        e = {"bar": i, "kind": ev[:, 1].astype("i8"), "dir": ev[:, 2].astype("i8"), "level": ev[:, 3], "extreme": ev[:, 4],
             "visits": ev[:, 5].astype("i8"), "age": ev[:, 6].astype("i8"), "held": ev[:, 7].astype("i8")}
        e.update(t=w["t"][i] + watch * data.MIN, fill=w["i1"][i], close=w["c"][i], atr=self.atr[watch][i], bar_minutes=watch)
        return e

    def confluence(self, name):
        """How many families of a HIGHER timeframe have a live level in the same 0.15 % zone (a swing
        of 1 h bars is one of 15 min bars too: lower ones say nothing), whether the previous day's
        POC / value area is in it, and a round number."""
        e = self.events[name]
        count = np.zeros(len(e["t"]), "i8")
        for other, s in self.sets.items():
            if FAMILIES[other][0] > FAMILIES[name][0]:
                count += _near_any(e["t"], e["level"], s["price"], s["known"], s["dead"], CLOSE_TO, s["span"])
        if not hasattr(self, "_profile"):
            self._profile = day_profiles(self.m)
        with np.errstate(invalid="ignore"):
            near = (np.abs(previous_day(self._profile, e["t"]) / e["level"] - 1) <= CLOSE_TO).any(0)
        step = 10 ** np.floor(np.log10(e["level"])) / 10
        step = np.where(e["level"] / step >= 20, step * 5, step)            # 500 at 8,000; 5,000 at 40,000
        rounded = np.abs(np.round(e["level"] / step) * step / e["level"] - 1) <= CLOSE_TO / 2
        return count, near, rounded

    def target(self, name, floor):
        """Nearest live level of any family at or beyond ``floor`` in the event's direction (NaN: none)."""
        e = self.events[name]
        best = np.full(len(e["t"]), np.nan)
        for s in self.sets.values():
            _next_beyond(e["t"], floor, e["dir"], s["price"], s["known"], s["dead"], s["span"], best)
        return best


def trailing(x, n):
    """Sum of the ``n`` minutes before each minute row (row ``i`` excluded; NaN counts as nothing)."""
    p = np.cumsum(np.r_[0.0, np.nan_to_num(x)])
    i = np.arange(len(x) + 1)
    return (p - p[np.maximum(i - n, 0)])


class Tape:
    """Confirmations by trades: every value uses only minutes before the fill row."""

    def __init__(self, m):
        self.m = m
        signed = m["buy"] - m["sell"]
        self.sums = {n: (trailing(signed, n), trailing(m["buy"] + m["sell"], n)) for n in (5, 15, 60)}
        self.volume, self.count = trailing(m["v"], 15), trailing(m["n"], 15)
        self.day, self.day_count = trailing(m["v"], 1440), trailing(m["n"], 1440)
        with np.errstate(invalid="ignore", divide="ignore"):
            r = np.nan_to_num(signed / (m["buy"] + m["sell"]))
        self.run = _runs(r, .2)
        self.known = np.r_[np.isfinite(m["buy"]), True]

    def at(self, fill, side):
        out = {}
        with np.errstate(invalid="ignore", divide="ignore"):
            for n, (d, v) in self.sums.items():
                out[f"delta_{n}m"] = d[fill] / v[fill] * side
            out["volume_x"] = self.volume[fill] * 96 / self.day[fill]
            out["trade_size_x"] = (self.volume[fill] / self.count[fill]) / (self.day[fill] / self.day_count[fill])
        i = np.maximum(fill - 15, 0)
        out["move_15m"] = (self.m["c"][fill - 1] / self.m["o"][i] - 1) * side
        out["run"] = self.run[fill - 1] * side
        return {k: np.where(self.known[np.minimum(fill, len(self.known) - 1)], v, np.nan) for k, v in out.items()}


@njit(cache=True)
def _runs(r, least):
    out = np.zeros(len(r))
    for i in range(len(r)):
        s = 1 if r[i] >= least else -1 if r[i] <= -least else 0
        out[i] = 0 if s == 0 else s + (out[i - 1] if i and out[i - 1] * s > 0 else 0)
    return out


class Book:
    """Confirmations by the order book from the minute rows of ``strategy_audit.books``."""
    BACK = 5                       # minutes looked at before the decision

    def __init__(self, m, rows):
        k = np.searchsorted(m["t"], rows["t"].astype("i8") // data.MIN * data.MIN)
        ok = (k < len(m["t"]))
        ok[ok] &= m["t"][k[ok]] == rows["t"][ok].astype("i8") // data.MIN * data.MIN
        self.x = {}
        for name in ("near_bid_avg", "near_ask_avg", "near_bid_min", "near_ask_min", "spread_avg", "eaten_bid", "eaten_ask",
                     "pulled_bid", "pulled_ask", "wall_bid_usd", "wall_ask_usd"):
            v = np.full(len(m["t"]), np.nan)
            v[k[ok]] = rows[name][ok]
            self.x[name] = v
        self.have = trailing(np.isfinite(self.x["near_bid_avg"]), self.BACK)
        self.have60 = trailing(np.isfinite(self.x["near_bid_avg"]), 60)
        self.sum = {(n, w): trailing(v, w) for n, v in self.x.items() for w in (self.BACK, 60)}
        self.usd = {s: trailing(m[s] * m["c"], self.BACK) for s in ("buy", "sell")}

    def at(self, fill, side):
        """Signed to the trade: ``*_front`` is the side price has to move through, ``*_back`` the one behind it."""
        up = side > 0
        both = {}
        for name in ("near_{}_avg", "eaten_{}", "pulled_{}"):
            for w in (self.BACK, 60):
                bid, ask = (self.sum[name.format(s), w][fill] for s in ("bid", "ask"))
                both[name, w] = np.where(up, ask, bid), np.where(up, bid, ask)
        have, have60 = self.have[fill], self.have60[fill]
        with np.errstate(invalid="ignore", divide="ignore"):
            front, back = (x / have for x in both["near_{}_avg", self.BACK])
            front60, back60 = (x / have60 for x in both["near_{}_avg", 60])
            hit = np.where(up, self.usd["buy"][fill], self.usd["sell"][fill])
            out = {"imbalance": (back - front) / (back + front), "front_left": front / front60, "back_left": back / back60,
                   "eaten_front": both["eaten_{}", self.BACK][0] / front60, "pulled_front": both["pulled_{}", self.BACK][0] / front60,
                   "eaten_back": both["eaten_{}", self.BACK][1] / back60, "pulled_back": both["pulled_{}", self.BACK][1] / back60,
                   "refill": np.where(front / front60 >= .8, hit / front60, 0.0),
                   "wall_front": np.where(up, self.x["wall_ask_usd"][fill - 1], self.x["wall_bid_usd"][fill - 1]) > 0,
                   "wall_back": np.where(up, self.x["wall_bid_usd"][fill - 1], self.x["wall_ask_usd"][fill - 1]) > 0}
        ok = (have == self.BACK) & (have60 >= 30)
        return {k: np.where(ok, v, np.nan) for k, v in out.items()}


# Fixed before looking at any result; a missing value confirms nothing.
CONFIRMATIONS = {
    "delta_with": lambda x: x["delta_15m"] >= .10, "delta_against": lambda x: x["delta_15m"] <= -.10,
    "cvd_1h_with": lambda x: x["delta_60m"] >= .05, "volume_spike": lambda x: x["volume_x"] >= 3,
    "volume_low": lambda x: x["volume_x"] <= 1, "large_trades": lambda x: x["trade_size_x"] >= 1.5,
    "absorption": lambda x: (x["delta_15m"] <= -.10) & (x["move_15m"] >= 0), "imbalance_run": lambda x: x["run"] >= 3,
    "book_with": lambda x: x["imbalance"] >= .2, "book_against": lambda x: x["imbalance"] <= -.2,
    "wall_eaten": lambda x: x["eaten_front"] >= .5, "wall_pulled": lambda x: x["pulled_front"] >= .5,
    "support_pulled": lambda x: x["pulled_back"] >= .5, "liquidity_left": lambda x: x["front_left"] <= .6,
    "iceberg": lambda x: x["refill"] >= 3, "wall_behind": lambda x: x["wall_back"] >= 1,
    "higher_tf": lambda x: x["confluence"] >= 1, "poc_or_va": lambda x: x["poc"] >= 1, "round": lambda x: x["round"] >= 1,
    "first_touch": lambda x: x["visits"] <= 1, "old_level": lambda x: x["age"] >= 100}
NEEDS_BOOK = {"book_with", "book_against", "wall_eaten", "wall_pulled", "support_pulled", "liquidity_left", "iceberg", "wall_behind"}


def features(lv, tape, book, name):
    e = lv.events[name]
    x = tape.at(e["fill"], e["dir"])
    count, poc, rounded = lv.confluence(name)
    x.update(confluence=count, poc=poc, visits=e["visits"], age=e["age"])
    x["round"] = rounded
    if book is not None:
        x.update(book.at(e["fill"], e["dir"]))
    return x
