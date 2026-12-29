"""Strategies on untouched POCs and levels: towards them after the price went away, and at their first touch.

    python -m strategy_audit.run_untouched assess <directory>     (audit-untouched.json, untouched-trades.npz)
    python -m strategy_audit.run_untouched publish <directory>    (POSTGRES_DSN; journal, reasons, entry statistics)

Needs ``minutes.npz`` (``strategy_audit.data``), ``clusters.npz`` (``run_clusters export``) and ``book-minutes``.

A target is the volume POC of a candle (1m, 15m, 1h, 4h, 1d) or the high / low of a completed 1h, 4h, 1d, 1w
period. It is UNTOUCHED from the moment its candle closed until a minute's range reaches it (tolerance 0.015 %,
as in Grid's ``poc_lifecycle``).

* ``UT_<TARGET>_<FILTER>``: the first minute that closes 1.5, 2.5 or 4 % away from a still untouched target. The
  order goes towards it at the next minute's open; the take-profit is the target itself, the stop 0.5, 1 or 2
  times that distance on the other side. A target nearer than the audit's 1 % net floor opens nothing.
* ``UR_<TARGET>_BOUNCE_<FILTER>`` / ``..._BREAK_...``: the first touch of a target untouched for a day or a week,
  away from it or through it; stop 1.5 or 3 ATR of 1 h bars, the audit's least target (1 % net), one day.

``FILTERS`` are conditions at the entry from the tape, the order book, clusters, candles, derivatives and the target
itself. Everything here was written before any return was looked at; 2026 is sealed: reported once, chooses nothing.

Entries are checked twice: by the rules here and by ``verify``, a separate reading of the raw minutes (was the
signal known, was the target untouched, does the fill, the stop, the target and the exit agree with the prices).
"""
from __future__ import annotations

import itertools
import json
import math
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import books, data, engine, evaluate, levels as lv, run_clusters as rc, stats
from .engine import njit

STRATEGY = ("untouched_levels", "1.0")
NOTIONAL = 100.0
TOUCH = .00015
AWAY = (.015, .025, .04)
RATIOS = (.5, 1.0, 2.0)
HOLDS = (1440, 4320)
AGES = (1, 7)                        # days untouched before a touch counts
REACTION_STOPS = (1.5, 3.0)
REACTION_HOLD = 1440
MAX_WAIT = 90 * 1440                 # minutes a target may take to be left behind
ZONE = .001                          # targets within 0.1 % are one zone
POCS = {"POC_1M": 1, "POC_15M": 15, "POC_1H": 60, "POC_4H": 240, "POC_1D": 1440}
LEVELS = {"LVL_1H": 60, "LVL_4H": 240, "LVL_1D": 1440, "LVL_1W": data.WEEK_MIN}
REACTIONS = ("POC_1H", "POC_4H", "POC_1D", "LVL_4H", "LVL_1D", "LVL_1W")
FAMILIES = (*POCS, *LEVELS)
MODES = ("TOWARD", "BOUNCE", "BREAK")


# ------------------------------------------------------------------ targets

@njit(cache=True)
def _away(h, l, c, price, start, away, tol, most):
    """Row of the first close at least ``away[q]`` from each still untouched price (-1: never)."""
    out = np.full((len(price), len(away)), -1)
    n = len(c)
    for k in range(len(price)):
        p, q = price[k], 0
        for j in range(start[k], min(n, start[k] + most)):
            if l[j] <= p * (1 + tol) and h[j] >= p * (1 - tol):
                break
            while q < len(away) and abs(c[j] / p - 1) >= away[q]:
                out[k, q] = j
                q += 1
            if q == len(away):
                break
    return out


@njit(cache=True)
def _first_touch(h, l, top, low, price, start, tol, width):
    """Row of the first minute that reaches each price; ``len(h)`` when none does."""
    n = len(h)
    out = np.full(len(price), n)
    for k in range(len(price)):
        lo, hi, j = price[k] * (1 - tol), price[k] * (1 + tol), start[k]
        while j < n:
            if j % width == 0 and j + width <= n and (low[j // width] > hi or top[j // width] < lo):
                j += width
                continue
            if l[j] <= hi and h[j] >= lo:
                out[k] = j
                break
            j += 1
    return out


def first_touch(m, price, start, width=512):
    n = len(m["t"]) // width
    top, low = m["h"][:n * width].reshape(n, width).max(1), m["l"][:n * width].reshape(n, width).min(1)
    return _first_touch(m["h"], m["l"], top, low, price, start, TOUCH, width)


@njit(cache=True)
def _density(born, dead_order, dead, zone, at, at_zone, bins):
    """How many prices of the zone (and its neighbours) are untouched at each moment ``at`` (ascending)."""
    live = np.zeros(bins + 2, np.int64)
    out = np.empty(len(at), np.int64)
    a = b = 0
    for k in range(len(at)):
        while a < len(born) and born[a] <= at[k]:
            live[zone[a] + 1] += 1
            a += 1
        while b < len(dead_order) and dead[dead_order[b]] <= at[k]:
            if born[dead_order[b]] <= at[k]:
                live[zone[dead_order[b]] + 1] -= 1
            b += 1
        z = at_zone[k] + 1
        out[k] = live[z - 1] + live[z] + live[min(z + 1, bins + 1)]
    return out


def targets(m, bars):
    """{family: price, row it is known from, open time of its candle, candle volume / usual volume}."""
    out = {}
    n = len(m["t"])
    for name, width in POCS.items():
        if width == 1:
            k = np.flatnonzero(np.isfinite(m["poc"][:-1]))
            price, start, born, volume = m["poc"][k], k + 1, m["t"][k], m["v"][k]
        else:
            b = bars[next(tf for tf, w in rc.STAT_TIMEFRAMES.items() if w == width)]
            start = rc.fill_rows(m, b["t"] + width * data.MIN)
            k = np.flatnonzero((start > 0) & np.isfinite(b["poc"]))
            price, start, born, volume = b["poc"][k], start[k], b["t"][k], (b["buy"] + b["sell"])[k]
        usual = lv.mean_last(volume, 200)
        out[name] = {"price": price, "start": start, "born": born, "volume_x": volume / np.where(usual > 0, usual, np.nan)}
    for name, width in LEVELS.items():
        b = data.resample(m, width)
        k = np.flatnonzero(b["i1"] < n)
        usual = lv.mean_last(b["v"], 50)[k]
        both = {"price": np.r_[b["h"][k], b["l"][k]], "start": np.r_[b["i1"][k], b["i1"][k]], "born": np.r_[b["t"][k], b["t"][k]],
                "volume_x": np.tile(b["v"][k] / usual, 2)}
        o = np.argsort(both["start"], kind="stable")
        out[name] = {k: v[o] for k, v in both.items()}
    return out


# ------------------------------------------------------------------ what is known at an entry

class Known:
    """Values at the entry of a trade; every one uses only minutes before the fill row."""

    def __init__(self, m, events, book_rows, candles, labels):
        self.m, self.labels, self.events, self.candles = m, labels, events, candles
        self.tape = lv.Tape(m)
        self.book = lv.Book(m, book_rows) if book_rows is not None else None
        r = np.r_[0.0, np.diff(np.log(m["c"]))]
        self.r2 = np.cumsum(np.r_[0.0, r * r])
        self.settled = data.last_known(m["t"], m["funding"], m["t"], data.DAY)

    def at(self, fill, side, target, born_row, density, volume_x):
        from .catalogue import vwap_distance
        m, last = self.m, fill - 1
        px = m["c"][last]
        x = self.tape.at(fill, side)
        if self.book is not None:
            x.update(self.book.at(fill, side))
        x.update(age_h=(fill - born_row) / 60, density=density.astype("f8"), volume_of_target_x=volume_x, distance=np.abs(target / px - 1))
        for name, back in (("1h", 60), ("4h", 240), ("1d", 1440), ("7d", 10080)):
            x["ret_" + name] = np.where(last >= back, (px / m["c"][np.maximum(last - back, 0)] - 1) * side, np.nan)
        x["volatility_1d"] = np.sqrt(self.r2[fill] - self.r2[np.maximum(fill - 1440, 0)])
        x["vwap_day"] = vwap_distance(m, fill) * side
        with np.errstate(invalid="ignore", divide="ignore"):
            for name, back in (("1h", 60), ("1d", 1440)):
                x["oi_" + name] = m["oi"][last] / m["oi"][np.maximum(last - back, 0)] - 1
        x["funding"], x["basis"], x["lsr"] = self.settled[last] * side, m["basis"][last] * side, m["lsr"][last]
        now = m["t"][last] + data.MIN
        x["hour"], x["weekday"] = (now // 3_600_000 % 24).astype("f8"), ((now // data.DAY + 3) % 7).astype("f8")
        for name, hours in (("clusters_1h", 1), ("clusters_4h", 4)):
            e = self.events
            total = np.cumsum(np.r_[0, e["side"]])
            x[name] = (total[np.searchsorted(e["known"], now, side="right")]
                       - total[np.searchsorted(e["known"], now - hours * 3_600_000, side="right")]) * side.astype("f8")
        for tf, (known, value) in self.candles.items():
            total = np.cumsum(np.r_[0.0, value])
            width = known[1] - known[0] if len(known) > 1 else data.MIN
            x["candles_" + tf] = (total[np.searchsorted(known, now, side="right")]
                                  - total[np.searchsorted(known, now - 3 * width, side="right")]) * side
        x["volatility_rank"] = self.labels[0][last].astype("f8")
        return x


def candle_signals(m, directory=None):
    """{timeframe: (known at, net direction of Grid's candle patterns)}."""
    from .catalogue import patterns
    f = Path(directory) / "candle-patterns.npz" if directory else None
    if f is not None and f.exists():
        with np.load(f) as z:
            if int(z["last"]) == int(m["t"][-1]):
                return {tf: (z["t_" + tf], z["v_" + tf]) for tf in ("1h", "4h")}
    out = {}
    for tf, width in (("1h", 60), ("4h", 240)):
        b = data.resample(m, width)
        found = [np.where(np.abs(v) == 1, v, 0.0) for v in patterns(b).values()]
        out[tf] = b["t"] + width * data.MIN, np.sign(sum(found)) if found else np.zeros(len(b["t"]))
    if f is not None:
        np.savez(f, last=m["t"][-1], **{"t_" + k: v[0] for k, v in out.items()}, **{"v_" + k: v[1] for k, v in out.items()})
    return out


AGREE = {"delta": lambda x: x["delta_15m"] >= .1, "book": lambda x: x["imbalance"] >= .2, "clusters": lambda x: x["clusters_4h"] >= 2,
         "candles": lambda x: x["candles_1h"] >= 1, "trend": lambda x: x["ret_7d"] >= .02}
# "with" = in the direction of the trade. A missing value confirms nothing.
FILTERS = {
    "ALL": None,
    "DELTA_WITH": lambda x: x["delta_15m"] >= .1, "DELTA_AGAINST": lambda x: x["delta_15m"] <= -.1,
    "CVD_WITH": lambda x: x["delta_60m"] >= .05, "CVD_AGAINST": lambda x: x["delta_60m"] <= -.05,
    "VOLUME_SPIKE": lambda x: x["volume_x"] >= 3, "VOLUME_LOW": lambda x: x["volume_x"] <= 1,
    "BIG_TRADES": lambda x: x["trade_size_x"] >= 1.5, "ABSORPTION": lambda x: (x["delta_15m"] <= -.1) & (x["move_15m"] >= 0),
    "TURNED": lambda x: (x["move_15m"] > 0) & (x["delta_5m"] > 0),
    "BOOK_WITH": lambda x: x["imbalance"] >= .2, "BOOK_AGAINST": lambda x: x["imbalance"] <= -.2,
    "WALL_EATEN": lambda x: x["eaten_front"] >= .5, "WALL_PULLED": lambda x: x["pulled_front"] >= .5,
    "THIN_PATH": lambda x: x["front_left"] <= .6, "WALL_BEHIND": lambda x: x["wall_back"] >= 1,
    "CLUSTERS_WITH": lambda x: x["clusters_4h"] >= 2, "CLUSTERS_AGAINST": lambda x: x["clusters_4h"] <= -2,
    "CANDLES_1H": lambda x: x["candles_1h"] >= 1, "CANDLES_4H": lambda x: x["candles_4h"] >= 1,
    "TREND_WITH": lambda x: x["ret_7d"] >= .02, "TREND_AGAINST": lambda x: x["ret_7d"] <= -.02,
    "OLD": lambda x: x["age_h"] >= 72, "YOUNG": lambda x: x["age_h"] <= 6,
    "DENSE": lambda x: x["density"] >= 4, "FAT": lambda x: x["volume_of_target_x"] >= 3,
    "OI_UP": lambda x: x["oi_1d"] >= .02, "OI_DOWN": lambda x: x["oi_1d"] <= -.02,
    "FUNDING_PAYS": lambda x: x["funding"] <= -.00005, "VWAP_FAR": lambda x: x["vwap_day"] <= -2,
    "CALM": lambda x: x["volatility_rank"] == 0, "HOT": lambda x: x["volatility_rank"] == 2,
    "THREE_AGREE": lambda x: sum(np.asarray(f(x)).astype(int) for f in AGREE.values()) >= 3,
}


# ------------------------------------------------------------------ signals

def signal_id(minute_ms, family, step, side, mode):
    """The same number for the same decision whatever the length of the history."""
    return (np.asarray(minute_ms, "i8") // data.MIN) * 1000 + FAMILIES.index(family) * 60 + MODES.index(mode) * 20 + step * 2 + (np.asarray(side) > 0)


def oldest(fill, side, start):
    """One signal a minute and side: that of the oldest target."""
    order = np.lexsort((start, side, fill))
    same = np.r_[False, (np.diff(fill[order]) == 0) & (np.diff(side[order]) == 0)]
    return order[~same]


def signals(m, sets, known):
    """{(mode, family, step): table of signals with everything known at the entry}."""
    n, out = len(m["t"]), {}
    touch = {f: first_touch(m, s["price"], s["start"]) for f, s in sets.items()}
    one = sets["POC_1M"]
    base = math.floor(math.log(one["price"].min()) / ZONE) - 200
    zone_of = lambda p: (np.floor(np.log(p) / ZONE) - base).astype("i8")                            # noqa: E731
    zones, order = zone_of(one["price"]), np.argsort(touch["POC_1M"], kind="stable")
    bins = int(zone_of(m["h"].max())) + 400

    def table(mode, family, step, pick, fill, side):
        s = sets[family]
        keep = np.flatnonzero((fill > 0) & (fill < n) & engine.unbroken(m["t"], np.minimum(fill, n - 1)))
        pick, fill, side = pick[keep], fill[keep], side[keep]
        if not len(keep):
            return
        k = oldest(fill, side, s["start"][pick])
        pick, fill, side = pick[k], fill[k], side[k]
        price = s["price"][pick]
        dense = _density(one["start"], order, touch["POC_1M"], zones, fill - 1, np.clip(zone_of(price), 0, bins - 1), bins)
        x = known.at(fill, side, price, s["start"][pick], dense, s["volume_x"][pick])
        out[mode, family, step] = {"fill": fill, "side": side, "target": price, "start": s["start"][pick], "born": s["born"][pick], "x": x,
                                   "id": signal_id(m["t"][fill - 1], family, step, side, mode)}

    for family, s in sets.items():
        rows = _away(m["h"], m["l"], m["c"], s["price"], s["start"], np.array(AWAY), TOUCH, MAX_WAIT)
        for step in range(len(AWAY)):
            pick = np.flatnonzero(rows[:, step] >= 0)
            j = rows[pick, step]
            table("TOWARD", family, step, pick, j + 1, np.where(s["price"][pick] > m["c"][j], 1, -1))
        if family not in REACTIONS:
            continue
        for step, days in enumerate(AGES):
            j = touch[family]
            pick = np.flatnonzero((j < n) & (j - s["start"] >= days * 1440))
            came = np.where(m["o"][j[pick]] > s["price"][pick], 1, -1)          # +1: the price came from above
            table("BOUNCE", family, step, pick, j[pick] + 1, came)
            table("BREAK", family, step, pick, j[pick] + 1, -came)
    return out


def simulate(m, sig, k, mode, atr, *, ratio=1.0, hold=4320, stop_atr=1.5, overlap=False):
    """Trades of the signals ``k``; ``signal`` of the result is the signal's id."""
    i, s = sig["fill"][k], sig["side"][k]
    raw = m["o"][i]
    if mode == "TOWARD":
        goal = sig["target"][k]
        reach = (goal / raw - 1) * s
        stop = raw * (1 - s * ratio * np.abs(sig["target"][k] / m["c"][i - 1] - 1))
        stop = np.where(reach > 0, stop, np.nan)
    else:
        goal, reach = np.full(len(k), np.nan), None
        stop, hold = m["c"][i - 1] - s * stop_atr * atr[i - 1], REACTION_HOLD
    stop = np.round(stop, 1)             # on the exchange's price grid: a rounding error must not miss a touch of the stop
    tr = engine.simulate(m, i, s, stop, goal, np.full(len(k), hold), max_reach=reach, overlap=overlap)
    tr.signal = sig["id"][k][tr.signal]
    return tr


def variant_sets(m, sig, atr):
    """{strategy: {variant: Trades}}."""
    found = {}
    for (mode, family, step), q in sig.items():
        for name, rule in FILTERS.items():
            with np.errstate(invalid="ignore"):
                k = np.arange(len(q["fill"])) if rule is None else np.flatnonzero(rule(q["x"]))
            if len(k) < 30:
                continue
            if mode == "TOWARD":
                into = found.setdefault(f"UT_{family}_{name}", {})
                for ratio, hold in itertools.product(RATIOS, HOLDS):
                    tr = simulate(m, q, k, mode, atr, ratio=ratio, hold=hold)
                    if len(tr):
                        into[f"d{AWAY[step] * 100:g}/sl{ratio:g}/{hold // 1440}d"] = tr
            else:
                into = found.setdefault(f"UR_{family}_{mode}_{name}", {})
                for stop in REACTION_STOPS:
                    tr = simulate(m, q, k, mode, atr, stop_atr=stop)
                    if len(tr):
                        into[f"age{AGES[step]}d/atr{stop:g}"] = tr
    return found


def model_sets(m, sig, atr):
    """Ridge regression of a trade's result on everything known at its entry, refitted every half year on the past."""
    from .run_new import forecast
    found = {}
    for (mode, family, step), q in sig.items():
        if step or len(q["fill"]) < 600:
            continue
        every = np.arange(len(q["fill"]))
        tr = simulate(m, q, every, mode, atr, overlap=True)
        y = np.full(len(every), np.nan)
        y[np.searchsorted(q["id"], tr.signal)] = tr.net
        names = [n for n in q["x"] if n not in ("wall_front", "wall_back")]
        f = forecast(np.column_stack([q["x"][n] for n in names]), y, m["t"][q["fill"]], (4320 if mode == "TOWARD" else REACTION_HOLD) * data.MIN, int(m["t"][-1]) + 1)
        for edge in (0.0, .001, .003):
            with np.errstate(invalid="ignore"):
                k = np.flatnonzero(f > edge)
            if len(k) >= 30:
                name = f"UT_{family}_MODEL" if mode == "TOWARD" else f"UR_{family}_{mode}_MODEL"
                found.setdefault(name, {})[f"net>{edge * 1e4:g}bp"] = simulate(m, q, k, mode, atr)
    return found


def default(variants):
    """Fixed beforehand: the nearest distance, the stop as far as the target, the longer time."""
    rank = ("d1.5/sl1/3d", "age1d/atr1.5", "net>0bp")
    return min(variants, key=lambda v: (rank.index(v) if v in rank else 9, v))


# ------------------------------------------------------------------ the check of every entry

CHECKS = ("signal_before_fill", "fill_is_next_open", "target_untouched", "far_enough", "right_side", "target_nets_1pct", "stop_on_loss_side",
          "exit_matches_prices", "result_adds_up")


def verify(m, sig, tr, mode, away=None):
    """(trades, checks) of booleans, from the raw minutes; shares no code with the simulation."""
    t, o, h, l, c = (m[k] for k in "tohlc")
    where = {int(v): k for k, v in enumerate(sig["id"])}
    out = np.zeros((len(tr), len(CHECKS)), bool)
    for r in range(len(tr)):
        k, i, j, s = where[int(tr.signal[r])], int(tr.entry[r]), int(tr.exit[r]), int(tr.side[r])
        p, a = sig["target"][k], int(sig["start"][k])
        px, stop = o[i], o[i] * (1 - s * tr.stop_dist[r])
        goal = px * (1 + s * tr.tp_dist[r])
        good = []
        good.append(t[i] - t[i - 1] == 60_000 and int(tr.signal[r]) // 1000 == t[i - 1] // 60_000 and sig["born"][k] < t[i - 1] + 60_000)
        good.append(sig["fill"][k] == i and s == sig["side"][k])
        last = i if mode == "TOWARD" else i - 1                       # at a first touch the signal minute is the touch
        good.append(not ((l[a:last] <= p * (1 + TOUCH)) & (h[a:last] >= p * (1 - TOUCH))).any()
                    and (mode == "TOWARD" or l[i - 1] <= p * (1 + TOUCH) and h[i - 1] >= p * (1 - TOUCH)))
        good.append(mode != "TOWARD" or abs(c[i - 1] / p - 1) >= away - 1e-12)
        if mode == "TOWARD":
            good.append((p - px) * s > 0 and abs(goal / p - 1) < 1e-9)
        else:
            above = o[i - 1] > p
            good.append(s == (1 if above == (mode == "BOUNCE") else -1))
        good.append((tr.tp_dist[r] - .0002 * (1 + s * tr.tp_dist[r]) - .00055 - .0002) >= .01 - 1e-9)
        good.append((px - stop) * s > 0)
        hi, lo, reason = h[i:j + 1], l[i:j + 1], int(tr.reason[r])
        hit = lo <= stop * (1 + 1e-12) if s > 0 else hi >= stop * (1 - 1e-12)
        out_px = px * (1 + s * tr.gross[r])
        if reason == engine.SL:
            fine = bool(hit[-1]) and not hit[:-1].any() and (abs(out_px / stop - 1) < 1e-9 or j > i and abs(out_px / o[j] - 1) < 1e-9 and (o[j] - stop) * s <= 0)
        elif reason == engine.TP:                                     # a dearer funding than expected may have moved the target outwards
            fine = not hit.any() and (hi[-1] > out_px * (1 - 1e-12) if s > 0 else lo[-1] < out_px * (1 + 1e-12)) and (out_px / goal - 1) * s > -1e-9
        else:
            fine = not hit.any() and abs(out_px / c[j] - 1) < 1e-9
        good.append(bool(fine))
        cost = .00055 + .0002 + (.0002 if reason == engine.TP else .00075) * out_px / px + tr.funding[r]
        good.append(abs(tr.gross[r] - cost - tr.net[r]) < 1e-9)
        out[r] = good
    return out


# ------------------------------------------------------------------ at which values entries win

def entry_statistics(m, sig, atr, buckets=5):
    """Every signal of a family traded on its own (overlaps allowed), by the value of each indicator at the entry.

    The edges of the ranges and the q-values come from entries before 2026; the results of 2026 stand beside them."""
    sealed, out = evaluate.ms(evaluate.HOLDOUT), []
    for (mode, family, step), q in sig.items():
        if step or len(q["fill"]) < 500:
            continue
        tr = simulate(m, q, np.arange(len(q["fill"])), mode, atr, overlap=True)
        k = np.searchsorted(q["id"], tr.signal)
        when, net = m["t"][tr.entry], tr.net
        old, new = m["t"][tr.exit] < sealed, when >= sealed
        name = f"UT_{family}" if mode == "TOWARD" else f"UR_{family}_{mode}"
        for feature, values in q["x"].items():
            v = np.asarray(values, "f8")[k]
            seen = np.isfinite(v)
            if (old & seen).sum() < 300:
                continue
            edges = np.unique(np.quantile(v[old & seen], np.linspace(0, 1, buckets + 1)[1:-1]))
            which = np.searchsorted(edges, v, side="right")
            for b in range(len(edges) + 1):
                a, z = old & seen & (which == b), new & seen & (which == b)
                rest = old & seen & (which != b)
                if a.sum() < 50 or not rest.any():
                    continue
                lo, hi = stats.ratio_interval(when[a] // data.DAY, net[a], runs=500)
                rlo, rhi = stats.ratio_interval(when[rest] // data.DAY, net[rest], runs=500)
                se = math.hypot(hi - lo, rhi - rlo) / 3.92
                out.append({"family": name, "feature": feature, "bucket": b, "lo": float(edges[b - 1]) if b else None,
                            "hi": float(edges[b]) if b < len(edges) else None, "trades": int(a.sum()), "win_rate": float((net[a] > 0).mean()),
                            "net_bps": float(net[a].mean() * 1e4), "ci_low_bps": lo * 1e4, "ci_high_bps": hi * 1e4,
                            "rest_bps": float(net[rest].mean() * 1e4),
                            "p": math.erfc(abs(net[a].mean() - net[rest].mean()) / se / math.sqrt(2)) if se > 0 else 1.0,
                            "sealed_trades": int(z.sum()), "sealed_win_rate": float((net[z] > 0).mean()) if z.any() else None,
                            "sealed_net_bps": float(net[z].mean() * 1e4) if z.any() else None})
    for row, value in zip(out, stats.benjamini_hochberg([x["p"] for x in out]) if out else []):
        row["q"] = float(value)
    return out


# ------------------------------------------------------------------ run and store

def prepare(directory):
    m = data.load(directory)
    events, bars = rc.load(directory)
    keep = np.isin(events["tf"], ("15m", "1h"))
    events = {k: v[keep] for k, v in events.items()}
    labels = stats.regimes(m)
    known = Known(m, events, books.load(directory), candle_signals(m, directory), labels)
    hours = data.resample(m, 60)
    atr = rc.atr_known(hours, m["t"] + data.MIN)
    return m, signals(m, targets(m, bars), known), atr


TRADE_FIELDS = ("entry", "exit", "side", "reason", "gross", "net", "funding", "mfe", "mae", "signal", "stop_dist", "tp_dist", "hold")


def joined(parts):
    return engine.Trades(**{f: np.concatenate([getattr(p, f) for p in parts]) for f in TRADE_FIELDS})


def assess(directory):
    m, sig, atr = prepare(directory)
    print({"/".join(map(str, k)): len(v["fill"]) for k, v in sig.items()}, flush=True)
    found = {**variant_sets(m, sig, atr), **model_sets(m, sig, atr)}
    records, kept = rc.assess_all(directory, m, found, default)
    stored, bad = {}, {}
    by_mode = {}
    for (mode, family, step), q in sig.items():
        by_mode.setdefault(f"UT_{family}_" if mode == "TOWARD" else f"UR_{family}_{mode}_", []).append((mode, step, q))
    for name, roles in kept.items():
        parts = {"BASE": roles.get("BASE"), "WF": joined([roles[r] for r in ("WF", "2026") if r in roles]) if "WF" in roles else None}
        for role, tr in parts.items():
            if tr is None or not len(tr):
                continue
            for mode, step, q in by_mode[next(p for p in by_mode if name.startswith(p))]:
                mine = tr.take(np.isin(tr.signal, q["id"]))
                if len(mine):
                    ok = verify(m, q, mine, mode, AWAY[step] if mode == "TOWARD" else None)
                    for c, count in zip(CHECKS, (~ok).sum(0)):
                        if count:
                            bad[c] = bad.get(c, 0) + int(count)
                    good = ok.all(1)
                    stored.setdefault(label(name, role), []).append(mine.take(good))
    print("entries that failed a check (not stored):", bad or "none", flush=True)
    arrays = {k: np.column_stack([getattr(joined(v), f).astype("f8") for f in TRADE_FIELDS]) for k, v in stored.items()}
    np.savez_compressed(Path(directory) / "untouched-trades.npz", **arrays)
    entry = entry_statistics(m, sig, atr)
    out = {"records": records, "failed_checks": bad, "checked": int(sum(len(a) for a in arrays.values())), "entry_statistics": entry}
    (Path(directory) / "audit-untouched.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(len(entry), "entry statistics; q<=0.05:", sum(x["q"] <= .05 for x in entry), flush=True)


def label(name, role):
    text = re.sub(r"[^A-Z0-9]+", "_", f"{name}_{role}".upper())
    if len(text) > 40:
        raise ValueError(text)
    return text


def number(v):
    v = float(v)
    return float(f"{v:.6g}") if math.isfinite(v) else None


def publish(directory, symbol="BTCUSDT", replace=False):
    """Journal rows, one reason per signal used, statistics by indicator. Stored trades are never changed: other rules need another version.

    ``replace`` is for the same rules on corrected data: the rows of this version are exchanged in one transaction."""
    import psycopg
    m, sig, _ = prepare(directory)
    row_of = {}
    for (mode, family, step), q in sig.items():
        for k, value in enumerate(q["id"].tolist()):
            row_of[value] = mode, family, step, k
    at = lambda i: datetime.fromtimestamp(int(m["t"][i]) / 1000, timezone.utc)                     # noqa: E731
    reasons = {engine.TP: "TP", engine.SL: "SL", engine.TIME: "TIME", engine.GAP: "GAP"}
    used, count = set(), 0
    trade_columns = ("strategy_id,strategy_version,symbol,variant,level_id,timeframe,level_type,level_price,level_start,direction,entry_ts,entry_price,"
                     "notional,take_profit,stop_loss,exit_ts,exit_price,exit_reason,gross_pnl,fees,net_pnl")
    detail_columns = "strategy_id,strategy_version,symbol,signal_id,detail"
    with np.load(Path(directory) / "untouched-trades.npz") as z, psycopg.connect(os.environ["POSTGRES_DSN"]) as con, con.cursor() as cur:
        cur.execute("CREATE TEMP TABLE j ON COMMIT DROP AS SELECT %s FROM strategy_journal_trades LIMIT 0" % trade_columns)
        cur.execute("CREATE TEMP TABLE d ON COMMIT DROP AS SELECT %s FROM strategy_signal_details LIMIT 0" % detail_columns)
        with cur.copy(f"COPY j({trade_columns}) FROM STDIN") as copy:
            for variant in z.files:
                for r in z[variant].tolist():
                    x = dict(zip(TRADE_FIELDS, r))
                    i, j, s, one = int(x["entry"]), int(x["exit"]), int(x["side"]), int(x["signal"])
                    mode, family, _, k = row_of[one]
                    q, px = sig[mode, family, row_of[one][2]], float(m["o"][i])
                    used.add(one)
                    count += 1
                    copy.write_row((*STRATEGY, symbol, variant, one, family.split("_")[1].lower(), family.split("_")[0], float(q["target"][k]),
                                    datetime.fromtimestamp(int(q["born"][k]) / 1000, timezone.utc), "LONG" if s > 0 else "SHORT", at(i), px, NOTIONAL,
                                    px * (1 + s * x["tp_dist"]), px * (1 - s * x["stop_dist"]), at(j), px * (1 + s * x["gross"]), reasons[int(x["reason"])],
                                    NOTIONAL * x["gross"], NOTIONAL * (x["gross"] - x["net"]), NOTIONAL * x["net"]))
        with cur.copy(f"COPY d({detail_columns}) FROM STDIN") as copy:
            for one in sorted(used):
                mode, family, step, k = row_of[one]
                q = sig[mode, family, step]
                detail = {"mode": mode, "family": family, "target": number(q["target"][k]), "target_born_ms": int(q["born"][k]),
                          "signal_ms": int(m["t"][q["fill"][k] - 1]) + data.MIN, "signal_price": number(m["c"][q["fill"][k] - 1]),
                          "needed_away_pct": AWAY[step] * 100 if mode == "TOWARD" else None, "needed_age_days": None if mode == "TOWARD" else AGES[step],
                          "values": {n: number(v[k]) for n, v in q["x"].items()}, "checks": list(CHECKS)}
                copy.write_row((*STRATEGY, symbol, one, json.dumps(detail)))
        if replace:
            for table in ("strategy_journal_trades", "strategy_signal_details"):
                cur.execute(f"DELETE FROM {table} WHERE strategy_id=%s AND strategy_version=%s AND symbol=%s", (*STRATEGY, symbol))
                print(cur.rowcount, "rows of", table, "replaced")
        cur.execute(f"INSERT INTO strategy_journal_trades({trade_columns}) SELECT * FROM j ON CONFLICT DO NOTHING")
        cur.execute(f"INSERT INTO strategy_signal_details({detail_columns}) SELECT * FROM d ON CONFLICT DO NOTHING")
        found = json.loads((Path(directory) / "audit-untouched.json").read_text(encoding="utf-8"))["entry_statistics"]
        names = ("family", "feature", "bucket", "lo", "hi", "trades", "win_rate", "net_bps", "ci_low_bps", "ci_high_bps", "rest_bps", "q", "sealed_trades",
                 "sealed_win_rate", "sealed_net_bps")
        cur.execute("DELETE FROM strategy_entry_stats WHERE strategy_id=%s AND strategy_version=%s AND symbol=%s", (*STRATEGY, symbol))
        cur.executemany(f"INSERT INTO strategy_entry_stats(strategy_id,strategy_version,symbol,{','.join(names)}) VALUES({','.join(['%s'] * 18)})",
                        [(*STRATEGY, symbol, *(x[n] for n in names)) for x in found])
        cur.execute("""INSERT INTO strategy_journal_state(strategy_id,strategy_version,symbol,first_ts,through,minutes,status)
          VALUES(%s,%s,%s,%s,%s,%s,'CURRENT') ON CONFLICT(strategy_id,strategy_version,symbol) DO UPDATE SET
          through=EXCLUDED.through,minutes=EXCLUDED.minutes,updated_at=now()""", (*STRATEGY, symbol, at(0), at(len(m["t"]) - 1), len(m["t"])))
    print(count, "trades,", len(used), "signals,", len(found), "entry statistics stored")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("assess", "publish", "replace"):
        raise SystemExit(__doc__)
    {"assess": assess, "publish": publish, "replace": lambda d: publish(d, replace=True)}[sys.argv[1]](sys.argv[2])
