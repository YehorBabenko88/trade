"""Stop and take-profit that move by themselves, on the entries of EVERY strategy of the journal.

    python -m strategy_audit.journal_export <directory>            (journal/*.npz, needed first)
    python -m strategy_audit.run_moving minutes <directory>        (moving.npz: every entry under every setting)
    python -m strategy_audit.run_moving seconds <directory> [n]    (moving-seconds.npz: the scalper's signals on the seconds of the book)
    python -m strategy_audit.run_moving assess <directory>         (audit-moving.json, moving-trades.npz)
    python -m strategy_audit.run_moving publish <directory>        (POSTGRES_DSN; ``moving_exits 1.0``)

The entries are those already stored (time, side, price); only the exit is replaced. Everything below was written before any
result was looked at; 2026 is sealed: reported once, chooses nothing.

``d`` is a distance: 1, 2 or 4 times the average hourly range (ATR of 20 closed 1 h candles before the entry, at least 0.2 %);
for the scalper 5, 10 or 20 bp. ``best`` is the most favourable price of the minutes (seconds) that are over. Settings:

* ``FIXED``   stop d, take-profit 2 d, nothing moves: the control every other row is compared with;
* ``TRAIL``   the stop follows ``best`` at distance d; no take-profit;
* ``TIGHT``   stop d; once the gain has reached d the stop follows ``best`` at d / 2;
* ``LADDER``  stop d, take-profit 2 d; when the price is within 0.4 d of the take-profit (80 % of the first way) BOTH move: the
  take-profit by d farther, the stop to d behind ``best``; repeated as long as the price goes on (the default, 2 ATR or 10 bp);
* ``MELT``    the stop follows ``best`` at d while the take-profit comes nearer: from 3 d at the entry to d / 2 at the end.

At most 3 days (scalper: 30 minutes), then out at market. A stop never moves back. A move made in a minute counts from the next
one. Inside a minute the stop is looked at first; a minute that opens beyond the stop fills at its open; a take-profit fills only
when the price trades through it. An entry in the middle of a minute may be stopped by the whole range of that minute and
gains nothing from it. Costs are those of ``strategy_audit.engine`` (scalper: of ``run_scalper``), entry at market.
Every signal is its own trade; confidence intervals are drawn over blocks of days, so that trades of the same days count as one.
Second control: entries at random minutes with random side.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, journal_export, levels, stats

try:
    from numba import njit, prange
except ImportError:                                                              # pragma: no cover - depends on the installation
    njit, prange = engine.njit, range

STRATEGY = ("moving_exits", "1.0")
FIXED, TRAIL, TIGHT, LADDER, MELT = range(5)
MODES = ("FIXED", "TRAIL", "TIGHT", "LADDER", "MELT")
UNITS = (1.0, 2.0, 4.0)
BPS = (5e-4, 10e-4, 20e-4)
SETTINGS = [(m, u) for m in range(5) for u in range(3)]
DEFAULT = SETTINGS.index((LADDER, 1))
MOVING = [k for k, (m, _) in enumerate(SETTINGS) if m != FIXED]
HOLD, HOLD_S = 4320, 1800
LEAST = .002
RANDOM_ENTRIES = 200_000
TP, SL, TIME, END = 1, 2, 3, 4
WHY = {TP: "TP", SL: "SL", TIME: "TIME", END: "GAP"}
TESTS = [f"{y}-{m}-01" for y in range(2021, 2026) for m in ("01", "07")] + [evaluate.HOLDOUT]
LEAST_TRADES = 100
SECONDS = "second_scalper"


def label(k, seconds=False):
    m, u = SETTINGS[k]
    return f"{MODES[m]}/{BPS[u] * 1e4:g}bp" if seconds else f"{MODES[m]}/{UNITS[u]:g}atr"


# ------------------------------------------------------------------ minutes

@njit(cache=True)
def _first(mode, d):
    return -d, (2 * d if mode in (FIXED, LADDER) else 3 * d if mode == MELT else np.inf)


@njit(cache=True)
def _shift(mode, d, best, stop, goal, part):
    """New stop and take-profit (signed distances from the entry) after a step; ``part``: share of the time that is over."""
    if mode == TRAIL or mode == MELT:
        stop = max(stop, best - d)
    elif mode == TIGHT:
        if best >= d:
            stop = max(stop, best - d / 2)
    elif mode == LADDER:
        while best >= goal - .4 * d:
            goal += d
            stop = max(stop, best - d)
    if mode == MELT:
        goal = max(.5 * d, 3 * d - 2.5 * d * part)
    return stop, goal


@njit(cache=True, parallel=True)
def _minutes(t, o, h, l, c, fund, entry, side, price, opened, unit, modes, times, hold, taker, maker, slip, leave, gross, net, why, moved):
    n = len(t)
    for q in prange(len(entry)):
        for z in range(len(modes)):
            i, s, px, mode, d = entry[q], side[q], price[q], modes[z], unit[q] * times[z]
            stop, goal = _first(mode, d)
            best, paid, moves, j, reason, out, cheap = 0.0, 0.0, 0, i, 0, 0.0, False
            while True:
                if j > i and t[j] - t[j - 1] != 60000:
                    j -= 1
                    reason, out = END, (c[j] / px - 1) * s
                    break
                first = j == i
                if not first and fund[j] == fund[j]:
                    paid += s * fund[j] * o[j] / px
                at = (o[j] / px - 1) * s
                high, low = (((h[j] if s > 0 else l[j]) / px - 1) * s), (((l[j] if s > 0 else h[j]) / px - 1) * s)
                if not first and at <= stop:
                    reason, out = SL, at
                elif low <= stop:
                    reason, out = SL, stop
                elif not first and mode == MELT and at >= goal:                  # the order came to the price: it fills like a market order
                    reason, out = TP, at
                elif (not first or opened[q]) and high > goal:
                    reason, out, cheap = TP, goal, True
                elif j - i + 1 >= hold:
                    reason, out = TIME, (c[j] / px - 1) * s
                elif j == n - 1:
                    reason, out = END, (c[j] / px - 1) * s
                if reason:
                    break
                best = max(best, high if (not first or opened[q]) else (c[j] / px - 1) * s)
                a, b = _shift(mode, d, best, stop, goal, (j - i + 1) / hold)
                if a != stop or (b != goal and mode == LADDER):
                    moves += 1
                stop, goal = a, b
                j += 1
            leave[q, z], gross[q, z], why[q, z], moved[q, z] = j, out, reason, min(moves, 32000)
            net[q, z] = out - taker - slip - (maker if cheap else taker + slip) * (1 + s * out) - paid


def unit_of(m, entry):
    """Average range of the last 20 hourly candles that were closed before the entry minute, as a share of the price."""
    b = data.resample(m, 60)
    a = levels.atr(b) / b["c"]
    k = np.searchsorted(b["i1"], entry, side="right") - 1
    fresh = (k >= 0) & (entry - b["i1"][np.maximum(k, 0)] < 180)
    return np.where(fresh, np.maximum(a[np.maximum(k, 0)], LEAST), np.nan)


def simulate(m, entry, side, price, opened, unit, hold=HOLD, chunk=20_000, wait=None):
    n, z, x = len(entry), len(SETTINGS), engine.COSTS
    out = {"leave": np.empty((n, z), "i4"), "gross": np.empty((n, z), "f4"), "net": np.empty((n, z), "f4"), "why": np.empty((n, z), "i1"), "moved": np.empty((n, z), "i2")}
    modes, times = np.array([a for a, _ in SETTINGS]), np.array([UNITS[b] for _, b in SETTINGS])
    for a in range(0, n, chunk):
        if wait:
            wait()
        p = slice(a, a + chunk)
        _minutes(m["t"], m["o"], m["h"], m["l"], m["c"], m["funding"], entry[p], side[p], price[p], opened[p], unit[p], modes, times, hold,
                 x.taker, x.maker, x.slip_bps / 1e4, *(v[p] for v in out.values()))
    return out


def entries(m, journal):
    """Distinct (minute, side, price) of all journals and, for each journal, which of them each of its trades is (-1: not in the minutes)."""
    parts, spans, at = [], {}, 0
    for key, x in journal.items():
        minute = x["entry_ms"] // data.MIN * data.MIN
        i = np.searchsorted(m["t"], minute)
        ok = i < len(m["t"])
        ok[ok] &= m["t"][i[ok]] == minute[ok]
        i = np.minimum(i, len(m["t"]) - 1)
        p = x["price"]
        ok &= (p <= m["h"][i] * 1.001) & (p >= m["l"][i] * .999) & np.isfinite(x["net"])
        parts.append(np.column_stack([np.where(ok, i, -1).astype("f8"), x["side"].astype("f8"), p]))
        spans[key] = slice(at, at + len(p))
        at += len(p)
    every = np.concatenate(parts)
    code = np.ascontiguousarray(every).view([("i", "f8"), ("s", "f8"), ("p", "f8")]).ravel()
    one, back = np.unique(code, return_inverse=True)
    back = np.where(every[:, 0] >= 0, back.ravel(), -1).astype("i4")
    return one["i"].astype("i8"), one["s"].astype("i8"), one["p"].copy(), {k: back[v] for k, v in spans.items()}


def minutes(directory):
    import numba

    from .seconds import pace
    numba.set_num_threads(min(5, numba.config.NUMBA_NUM_THREADS))
    began, m, journal = time.time(), data.load(directory), journal_export.load(directory)
    journal = {k: v for k, v in journal.items() if k[0] != SECONDS}
    entry, side, price, back = entries(m, journal)
    unit = np.where(entry >= 0, unit_of(m, np.maximum(entry, 0)), np.nan)
    ok = np.isfinite(unit)
    place = np.where(ok, np.cumsum(ok) - 1, -1).astype("i4")
    entry, side, price, unit = entry[ok], side[ok], price[ok], unit[ok]
    print(sum(len(v) for v in back.values()), "trades,", len(entry), "different entries,", round(time.time() - began), "s", flush=True)
    opened = np.abs(price / m["o"][entry] - 1) < 5e-4
    out = simulate(m, entry, side, price, opened, unit, wait=pace)
    rng = np.random.default_rng(20261230)
    at = np.sort(rng.integers(30 * 1440, len(m["t"]) - HOLD, RANDOM_ENTRIES))
    u = unit_of(m, at)
    at, u = at[np.isfinite(u)], u[np.isfinite(u)]
    luck = simulate(m, at, rng.choice([-1, 1], len(at)), m["o"][at], np.ones(len(at), "?"), u, wait=pace)
    part = Path(directory) / "moving.part.npz"
    np.savez(part, last=m["t"][-1], entry=entry, side=side, price=price, unit=unit, opened=opened, **out,
             **{f"r_{k}": luck[k] for k in ("leave", "gross", "net")}, r_entry=at,
             **{f"b_{a}-{b}": np.where(v >= 0, place[v], -1) for (a, b), v in back.items()})
    os.replace(part, part.with_name("moving.npz"))
    print("done", round(time.time() - began), "s", flush=True)


# ------------------------------------------------------------------ seconds

@njit(cache=True)
def _seconds(ok, bid, bid_lo, bid_in, ask_in, hi, s, modes, widths, hold, taker, maker, slip, leave, gross, net, why, moved):
    """A market order after row ``s`` under every setting; prices may be mirrored (negative). False: it cannot be filled."""
    e, n = s + 1, len(ok)
    if e + 1 >= n or not ok[e]:
        return False
    px = ask_in[e]
    w = abs(px)
    for z in range(len(modes)):
        mode, d = modes[z], widths[z]
        stop, goal = _first(mode, d)
        best, moves, j, last, reason, cheap, out = 0.0, 0, e, e, 0, False, 0.0
        while True:
            if j >= n or not ok[j]:
                reason, j, out = END, last, (bid[last] - px) / w                 # the book is lost: the last price known
                break
            first = j == e
            at = (bid_in[j] - px) / w
            if not first and at <= stop:
                reason, out = SL, at
            elif (bid_lo[j] - px) / w <= stop:
                after = (bid_in[j + 1] - px) / w if j + 1 < n and ok[j + 1] else (bid[j] - px) / w
                reason, out = SL, min(stop, after)
            elif not first and mode == MELT and at >= goal:
                reason, out = TP, at
            elif not first and (hi[j] - px) / w > goal:
                reason, out, cheap = TP, goal, True
            elif j - e + 1 >= hold:
                reason, out = TIME, (bid_in[j + 1] - px) / w if j + 1 < n and ok[j + 1] else (bid[j] - px) / w
            if reason:
                break
            best = max(best, (bid[j] - px) / w)
            a, b = _shift(mode, d, best, stop, goal, (j - e + 1) / hold)
            if a != stop or (b != goal and mode == LADDER):
                moves += 1
            stop, goal = a, b
            last = j
            j += 1
        leave[z], gross[z], why[z], moved[z] = j, out, reason, min(moves, 32000)
        net[z] = out - taker - slip - (maker if cheap else taker + slip)
    return True


def _day(directory, day):
    from . import run_scalper as R
    from .seconds import pace
    pace()
    with np.load(Path(directory) / "scalper" / f"{day}.npz") as f:
        ev = f["events"]
    raw = R.window(directory, day)
    zero = int(np.datetime64(day, "s").astype("i8")) - R.PAD
    faces, z = {1: R.upright(raw), -1: R.mirrored(raw)}, len(SETTINGS)
    modes, widths = np.array([a for a, _ in SETTINGS]), np.array([BPS[b] for _, b in SETTINGS])
    rng = np.random.default_rng(zero)
    kept = {"real": [], "random": []}
    for k in range(len(ev)):
        side = int(ev[k, 2])
        x = faces[side]
        for name, s in (("real", int(ev[k, 0]) - 1 - zero), ("random", int(rng.integers(R.PAD, R.PAD + R.DAY_S)))):
            row = np.empty(z, "i4"), np.empty(z, "f4"), np.empty(z, "f4"), np.empty(z, "i1"), np.empty(z, "i2")
            if _seconds(x["ok"], x["bid"], x["bid_lo"], x["bid_in"], x["ask_in"], x["hi"], s, modes, widths, HOLD_S, R.TAKER, R.MAKER, R.SLIP, *row):
                kept[name].append((k, zero + s + 1, side, abs(x["ask_in"][s + 1]), *row))
    out = {}
    for name, rows in kept.items():
        for i, column in enumerate(("event", "entry_s", "side", "price", "leave", "gross", "net", "why", "moved")):
            out[f"{name}_{column}"] = np.array([r[i] for r in rows]) if rows else np.empty((0, z) if i > 3 else 0)
        out[f"{name}_leave"] = out[f"{name}_leave"] + zero
    return day, len(ev), out


def seconds(directory, processes=4):
    from .books import low_priority
    days = [f.stem for f in sorted((Path(directory) / "scalper").glob("????-??-??.npz"))]
    found = {}
    low_priority()
    with ProcessPoolExecutor(int(processes), initializer=low_priority) as pool:
        for f in as_completed([pool.submit(_day, str(directory), d) for d in days]):
            day, n, out = f.result()
            found[day] = n, out
            if len(found) % 200 == 0:
                print(len(found), "days", flush=True)
    first, all_ = 0, {}
    for day in days:                                                             # the order of scalper_report.load
        n, out = found[day]
        for name in ("real", "random"):
            out[f"{name}_event"] = out[f"{name}_event"].astype("i8") + first
        first += n
        for k, v in out.items():
            all_.setdefault(k, []).append(v)
    part = Path(directory) / "moving-seconds.part.npz"
    np.savez(part, **{k: np.concatenate(v) for k, v in all_.items()})
    os.replace(part, part.with_name("moving-seconds.npz"))
    print("done", first, "signals", flush=True)


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("minutes", "seconds", "assess", "publish"):
        raise SystemExit(__doc__)
    if sys.argv[1] in ("minutes", "seconds"):
        globals()[sys.argv[1]](*sys.argv[2:])
    else:
        from . import moving_report
        getattr(moving_report, sys.argv[1])(sys.argv[2])
