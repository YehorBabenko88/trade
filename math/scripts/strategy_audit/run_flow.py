"""Order flow and volatility scalping on every second of the archived book and tape, with orders that are set and moved by the program.

    python -m strategy_audit.run_flow trades <directory> [processes]    (seconds/, minutes.npz -> flow/<day>.npz)
    python -m strategy_audit.run_flow assess <directory>                (audit-flow.json, flow-trades.npz)
    python -m strategy_audit.run_flow publish <directory>               (POSTGRES_DSN; ``flow_scalp 1.0``)

``run_scalper`` tested the breakout of a level and the return after a fixed fall. Here are the other set-ups of the same school. A second is
known at its end; the order meets the best price ``seconds.LATENCY_MS`` later. Long and short are mirror images; the long one is described.
LEVELS are those of ``run_scalper``: the day's, yesterday's and a quiet four hours' extreme, round thousands, known at the minute's open and
not traded through since. ``rate``: traded volume per second of the last hour.

``ABSORB``   absorption at a level: within 5 bp of a level below, takers sold in the last 30 s at three times the usual rate and at least 70 % of the
             volume, the price has made no new low for ten seconds, and in the last five seconds more was bought than sold. Stop: behind the low of the
             last minute.
``DENSITY``  the same place, a resting bid within 10 bp at least four times its median of the last five minutes, there for 20 seconds already (an
             order that has just appeared or keeps vanishing does not count), and takers buy. Stop: 10 bp below the price, where that bid ends.
``CONTINUE`` breakout with continuation: the first second with the best bid above a level, while the volume of the last five seconds is four times the
             usual rate, more than in the five before, 70 % of it bought, and the spread is one basis point at most. Stop: 5 bp behind the level.
``EXHAUST``  the end of a move: a new low of the last hour, the selling of its last minute (net) less than half of that at the low before (3 to 60 minutes
             earlier), a large sale (the largest of the last ten minutes) in the last 30 s that moved the price less than 2 bp, then a second above the
             older low. Stop: behind the low.
``IMPULSE``  out of silence: the last fifteen minutes stayed within a third of the ordinary fifteen minutes of the day; the price leaves that range upwards
             at four times the usual rate, 70 % bought. Stop: the middle of the range.
``TAIL``     back after a shot: within a minute the price fell by at least six usual minutes (and 25 bp), and has regained 10 to 40 % with
             takers buying, no new low for five seconds. Stop: behind the low; the target ``back`` is half of the fall.
``SESSION``  the first impulse of a session: in the first half hour after 00:00, 08:00 and 13:30 UTC the price leaves the range of the 30 minutes before,
             70 % of the last five seconds bought. Stop: the middle of the range.

The stop is at least ``LEAST`` and at most ``MOST`` away (nearer: moved out; farther: no trade).
TARGET one, two or three times the distance of the stop, or ``back`` (``TAIL``) and ``level`` (all others): the nearest level ahead.
MANAGEMENT ``hold``; ``even``: stop to the entry plus costs after one distance; ``trail``: the stop follows one distance behind the best price once it was
that far; ``half``: half is taken after one distance, the rest is protected at the entry and trailed; ``flow``: out when after ten seconds the
last ten were 65 % against the trade. At most 30 minutes. ``half`` has no other target, so it counts once.
FILTER ``ALL``; ``HOT``: the last hour moved more than usual for the week (volatility is really there); ``CHEAP``: the target is at least
three times the costs; ``PAUSE``: after three losses in a row nothing until the next day; ``BOOK``: the book within 3 bp leans to the trade.

Costs: taker 5.5 bp, maker 2 bp for targets, 0.5 bp on market orders; the best archived prices; 100 USD has no effect on size. Controls: the same
trade at five random seconds of the same day. Choice half year by half year on the past only, 2026 sealed. Written before any return was looked at.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import data, evaluate, run_scalper as R, seconds, stats
from .engine import njit

STRATEGY = ("flow_scalp", "1.0")
SETUPS = ("ABSORB", "DENSITY", "CONTINUE", "EXHAUST", "IMPULSE", "TAIL", "SESSION")
LEAST, MOST, HOLD, COOLDOWN, BEHIND, RANDOM = .0008, .006, 1800, 300, 1e-4, 5
TARGETS, MANAGE = ("1r", "2r", "3r", "own"), ("hold", "even", "trail", "half", "flow")
CFG = [(t, w) for t in TARGETS for w in MANAGE if w != "half" or t == "1r"]
DEFAULT = CFG.index(("2r", "hold"))
FILTERS = ("ALL", "HOT", "CHEAP", "PAUSE", "BOOK")
COST = 2 * (R.TAKER + R.SLIP)
TP, SL, TIME, FLOW, GAP, MOVED = range(6)
REASONS = ("TP", "SL", "TIME", "FLOW", "GAP", "TRAIL")
PAD, DAY_S = R.PAD, R.DAY_S
OPENINGS = (0, 8 * 3600, 13 * 3600 + 1800)
EVENT = ("second", "setup", "side", "level", "low", "high", "rate_x", "bought", "hot", "book", "range_bp", "wall_x", "level_type")
TRADE = R.TRADE + ("last_stop", "out")                                           # the reader of ``run_scalper`` serves both
E, T = {n: i for i, n in enumerate(EVENT)}, {n: i for i, n in enumerate(TRADE)}


# ------------------------------------------------------------------ set-ups

@njit(cache=True)
def _find(ok, bid, ask, hi, lo, big, wall, cb, cs, level, ordinary, usual_minute, opening, start, stop, out):
    """Rows ``(second, set-up, level, low, high, level type, wall ratio)``. ``cb cs``: cumulative volumes; ``level[minute, 2, type]``: below and above."""
    n = 0
    ready = np.zeros(7, "i8")
    last_low, last_at, last_net = np.inf, -10**9, 0.0
    older, older_at, older_net, begun = np.inf, -10**9, 0.0, 0
    for s in range(start, stop):
        if not ok[s] or not ok[s - 1]:
            continue
        minute = (s - start) // 60
        w = abs(bid[s])
        hour = (cb[s + 1] - cb[s - 3599] + cs[s + 1] - cs[s - 3599]) / 3600
        if hour <= 0:
            continue
        b5, a5 = cb[s + 1] - cb[s - 4], cs[s + 1] - cs[s - 4]
        near, kind = np.nan, -1
        for q in range(level.shape[2]):                                          # the nearest level below, not traded through this minute
            p = level[minute, 0, q]
            if p == p and p <= ask[s] and bid[s] - p <= 5e-4 * w and not (near >= p):
                clean = True
                for j in range(start + minute * 60, s + 1):
                    if lo[j] < p - 1e-4 * w:
                        clean = False
                        break
                if clean:
                    near, kind = p, q
        low60 = lo[s - 59:s + 1].min()
        if kind >= 0:
            b30, a30 = cb[s + 1] - cb[s - 29], cs[s + 1] - cs[s - 29]
            if s >= ready[0] and a30 + b30 >= 90 * hour and a30 >= .7 * (a30 + b30) and lo[s - 9:s + 1].min() > lo[s - 59:s - 9].min() and b5 > a5:
                if n < len(out):
                    out[n] = np.array([float(s), 0.0, near, low60, np.nan, float(kind), 0.0])
                    n += 1
                ready[0] = s + COOLDOWN
            if s >= ready[1] and wall[s] > 0 and b5 > a5:
                x = np.sort(wall[s - 300:s])
                middle = x[150]
                if middle > 0 and wall[s - 20:s + 1].min() >= 4 * middle:
                    if n < len(out):
                        out[n] = np.array([float(s), 1.0, near, bid[s] - 10e-4 * w, np.nan, float(kind), wall[s] / middle])
                        n += 1
                    ready[1] = s + COOLDOWN
        fast = b5 + a5 >= 20 * hour and b5 >= .7 * (b5 + a5)
        if s >= ready[2] and fast and b5 + a5 > cb[s - 4] - cb[s - 9] + cs[s - 4] - cs[s - 9] and ask[s] - bid[s] <= 1e-4 * w:
            for q in range(level.shape[2]):
                p = level[minute, 1, q]
                if p == p and bid[s] >= p > bid[s - 1]:
                    clean = True
                    for j in range(start + minute * 60, s - 5):
                        if hi[j] > p:
                            clean = False
                            break
                    if clean:
                        if n < len(out):
                            out[n] = np.array([float(s), 2.0, p, p - 5e-4 * w, np.nan, float(q), 0.0])
                            n += 1
                        ready[2] = s + COOLDOWN
                        break
        # the last low of the hour and the selling that made it
        if lo[s] <= lo[s - 3600:s].min():
            net = cs[s + 1] - cs[s - 59] - cb[s + 1] + cb[s - 59]
            if s - last_at >= 180 or last_low == np.inf:
                older, older_at, older_net = last_low, last_at, last_net
                begun = s
            last_low, last_at, last_net = lo[s], s, net
        if s >= ready[3] and last_at > 0 and s - last_at <= 120 and last_low < np.inf:
            if older < np.inf and begun - older_at <= 3600 and older > last_low and bid[s] > older and older_net > 0 and last_net < .5 * older_net:
                at, size = -1, 0.0
                for j in range(s - 29, s + 1):
                    if -big[j] > size:
                        at, size = j, -big[j]
                if at > 0 and size >= -big[s - 600:s + 1].min() and bid[at - 1] - lo[at:at + 3].min() < 2e-4 * w:
                    if n < len(out):
                        out[n] = np.array([float(s), 3.0, older, last_low, np.nan, -1.0, 0.0])
                        n += 1
                    ready[3] = s + COOLDOWN
        if s >= ready[4] and fast:
            top, bottom = hi[s - 905:s - 5].max(), lo[s - 905:s - 5].min()
            if bid[s] > top and top - bottom <= ordinary[minute] / 3 and hi[s - 5:s].max() <= top + 2e-4 * w:
                if n < len(out):
                    out[n] = np.array([float(s), 4.0, top, (top + bottom) / 2, top, -1.0, 0.0])
                    n += 1
                ready[4] = s + COOLDOWN
        if s >= ready[5] and low60 < np.inf:
            at = s
            while lo[at] > low60:
                at -= 1
            top = hi[at - 60:at + 1].max()
            fall = top - low60
            if fall >= 6 * usual_minute[minute] and fall >= 25e-4 * w and s - at >= 5 and .1 <= (bid[s] - low60) / fall <= .4 and b5 > a5:
                if n < len(out):
                    out[n] = np.array([float(s), 5.0, top, low60, top, -1.0, 0.0])
                    n += 1
                ready[5] = s + COOLDOWN
        if s >= ready[6] and opening[s - start] >= 0 and b5 + a5 > 0 and b5 >= .7 * (b5 + a5):
            o = start + opening[s - start]
            top, bottom = hi[o - 1800:o].max(), lo[o - 1800:o].min()
            if bid[s] > top and bid[s - 1] <= top and (s == o or hi[o:s - 5].max() <= top if s - 5 > o else True):
                if n < len(out):
                    out[n] = np.array([float(s), 6.0, top, (top + bottom) / 2, top, -1.0, 0.0])
                    n += 1
                ready[6] = o + 1800
    return n


# ------------------------------------------------------------------ trades

@njit(cache=True)
def _ride(ok, bid, bid_lo, bid_in, ask_in, hi, cb, cs, s, risk, goal, way, hold, even, out):
    """A market order after row ``s`` with its stop ``risk`` below and its target ``goal`` above. False when it cannot be filled."""
    e = s + 1
    if e + 1 >= len(ok) or not ok[e]:
        return False
    px = ask_in[e]
    w = abs(px)
    first = stop = px - risk
    aim = px + (risk if way == 3 else goal)
    left, gross, taker, maker, reason = 1.0, 0.0, 1.0, 0.0, TIME
    best, worst, last, j = 0.0, 0.0, e, e
    end = 0.0
    while True:
        if j >= len(ok) or not ok[j]:
            end, reason, j = bid[last], GAP, last
            break
        worst = min(worst, bid_lo[j] - px)
        if bid_lo[j] <= stop + 1e-7:                                             # a stop of 29487.100000000002 is touched at 29487.1
            end = min(stop, bid_in[j + 1]) if j + 1 < len(ok) and ok[j + 1] else min(stop, bid[j])
            reason = SL if stop == first else MOVED
            break
        if j > e:
            best = max(best, bid[j] - px)
            if hi[j] > aim + 1e-7:
                if way == 3 and left == 1.0:                                     # the first half; the rest runs on without a target
                    gross += .5 * risk / w
                    maker += .5
                    left = .5
                    aim = np.inf
                else:
                    end, reason = aim, TP
                    break
        last = j
        if j - e + 1 >= hold:
            why = TIME
        elif way == 4 and j - e + 1 >= 10 and cs[j + 1] - cs[j - 9] >= .65 * (cs[j + 1] - cs[j - 9] + cb[j + 1] - cb[j - 9]) and cs[j + 1] > cs[j - 9]:
            why = FLOW
        else:
            why = -1
        if why >= 0:
            end = bid_in[j + 1] if j + 1 < len(ok) and ok[j + 1] else bid[j]
            reason = why
            j = min(j + 1, len(ok) - 1)
            break
        if way in (1, 2, 3) and best >= risk:
            new = px + even * w if way in (1, 3) else -np.inf
            if way in (2, 3):
                new = max(new, px + best - risk)
            if new > stop and new < bid[j]:
                stop = new
        j += 1
    gross += left * (end - px) / w
    if reason == TP:
        maker += left
    else:
        taker += left
    out[:] = np.array([float(e), float(j), px, gross, taker, maker, float(reason), best / w, worst / w, first, px + goal, stop, end])
    return True


def _ahead(level, px, risk):
    """The nearest level at least ``risk`` above ``px`` (NaN: none)."""
    x = level[np.isfinite(level) & (level >= px + risk)]
    return float(x.min()) if len(x) else math.nan


def day_events(directory, day, m):
    raw = R.window(directory, day)
    ms = int(dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    first = int(np.searchsorted(m["t"], ms))
    if first < 10_200 or first + 1440 > len(m["t"]) or m["t"][first] != ms:
        return None
    rng = np.random.default_rng(ms // 86_400_000)
    faces = {1: R.upright(raw), -1: R.mirrored(raw)}
    opening = np.full(DAY_S, -1, "i8")
    for o in OPENINGS:
        opening[o:o + 1800] = o
    logs = np.diff(np.log(m["c"][first - 10_141:first + 1440]))                  # logs[k]: minute first - 10140 + k
    square = np.cumsum(np.r_[0.0, logs ** 2])
    rows = np.arange(1440) + 10_140                                              # known at the minute's open: everything before it
    hour, week = np.sqrt((square[rows] - square[rows - 60]) / 60), np.sqrt((square[rows] - square[rows - 10_080]) / 10_080)
    span = np.array([(np.lib.stride_tricks.sliding_window_view(m["h"][k - 1440:k], 15).max(1) - np.lib.stride_tricks.sliding_window_view(m["l"][k - 1440:k], 15).min(1))[::15].mean() for k in range(first, first + 1440)])
    move = np.array([np.mean(m["h"][k - 1440:k] - m["l"][k - 1440:k]) for k in range(first, first + 1440)])
    levels = {}
    for side in (1, -1):
        h, l = (m["h"], m["l"]) if side > 0 else (-m["l"], -m["h"])
        up = np.full((1440, len(R.LEVELS)), np.nan)
        R._levels(h, l, side * m["c"], first, 1440, side, up)
        levels[side] = up
    events, trades, row = [], [], np.zeros(13)

    def ride(x, s, risk, goal, way):
        return _ride(x["ok"], x["bid"], x["bid_lo"], x["bid_in"], x["ask_in"], x["hi"], x["cb"], x["cs"], s, risk, goal, way, HOLD, COST, row)

    for side, x in faces.items():
        x["cb"], x["cs"] = np.cumsum(np.r_[0.0, x["buy"]]), np.cumsum(np.r_[0.0, x["sell"]])
        level = np.stack([-levels[-side], levels[side]], 1)
        found = np.zeros((5000, 7))
        n = _find(x["ok"], x["bid"], x["ask"], x["hi"], x["lo"], x["big"], x["wall_bid"], x["cb"], x["cs"], level, span, move, opening, PAD, PAD + DAY_S, found)
        for s, setup, at, low, high, kind, ratio in found[:n]:
            s, e, minute = int(s), int(s) + 1, (int(s) - PAD) // 60
            if not x["ok"][e]:
                continue
            px = x["ask_in"][e]
            w = abs(px)
            risk = max(px - (low - BEHIND * w), LEAST * w)
            if risk > MOST * w:
                continue
            if setup == SETUPS.index("TAIL"):
                own = (low + high) / 2 - px
                own = own if own >= LEAST * w else math.nan
            else:
                own = _ahead(level[minute, 1], px, risk) - px
            flow = R._flow(x, s, side, 1.0)
            rate = (x["cb"][s + 1] - x["cb"][s - 3599] + x["cs"][s + 1] - x["cs"][s - 3599]) / 720
            both = x["cb"][s + 1] - x["cb"][s - 4] + x["cs"][s + 1] - x["cs"][s - 4]
            one = len(events)
            events.append((ms // 1000 + s - PAD + 1, setup, side, abs(at), abs(low), abs(high), both / rate if rate else 0, (x["cb"][s + 1] - x["cb"][s - 4]) / both if both else 0,
                           hour[minute] / week[minute], flow["book_3bp"], span[minute] / w * 1e4, ratio, kind))
            for c, (target, way) in enumerate(CFG):
                goal = own if target == "own" else int(target[0]) * risk
                if not goal > 0:
                    continue
                if ride(x, s, risk, goal, MANAGE.index(way)):
                    keep = [(row.copy(), 0)]
                    if c == DEFAULT:
                        for k in rng.integers(PAD, PAD + DAY_S, RANDOM):
                            if ride(x, int(k), risk, goal, 0):
                                keep.append((row.copy(), 2))
                    for r, control in keep:
                        trades.append((one, c, ms // 1000 + r[0] - PAD, ms // 1000 + r[1] - PAD, side, abs(r[2]), *r[3:9], abs(r[9]), abs(r[10]), control, abs(r[11]), abs(r[12])))
    t = np.array(trades, "f8").reshape(-1, len(TRADE))
    pick = rng.permutation(len(t))[:SAMPLE]
    bad = [reread(raw, t[k], ms // 1000 - PAD, events[int(t[k, 0])][E["second"]]) for k in pick]
    return {"events": np.array(events, "f8").reshape(-1, len(EVENT)), "trades": t, "checked": np.array([len(pick), *np.sum(np.array(bad, "i8").reshape(-1, len(CHECKS)), 0)])}


CHECKS = ("known_before_fill", "fill_price", "exit_matches_prices", "result_adds_up")
SAMPLE = 60


def reread(x, q, zero, known, way=None, hold=HOLD, flows=None):
    """One trade read again from the untouched seconds of the day with plain slices: 1 for each check that fails. ``flows``: (against a long, against a
    short) per second when something else than the tape closes the trade."""
    a, b, s = int(q[T["entry_s"]] - zero), int(q[T["exit_s"]] - zero), q[T["side"]]
    way = way or CFG[int(q[T["cfg"]])][1]
    px, stop, goal, reason, w = q[T["px"]], q[T["stop"]], q[T["target"]], int(q[T["reason"]]), q[T["px"]]
    if q[T["control"]]:
        way = "hold"
    close, worst, inside, entry = (x["bid"], x["bid_lo"], x["bid_in"], x["ask_in"]) if s > 0 else (x["ask"], x["ask_hi"], x["ask_in"], x["bid_in"])
    traded = x["hi"][a:b + 1] > 0
    far = np.where(traded, x["hi"][a:b + 1] if s > 0 else -x["lo"][a:b + 1], -np.inf)
    risk, here = abs(px - stop), close[a:b + 1] * s
    n = b - a + 1
    left_early = reason in (TIME, FLOW)                                          # those leave in the second after the decision
    seen = n - 1 if left_early else n
    peak = np.maximum.accumulate(np.r_[0.0, here[1:] - px * s])
    wish = np.full(n, -np.inf)
    if way in ("even", "half"):
        wish = np.maximum(wish, px * s + COST * w)
    if way in ("trail", "half"):
        wish = np.maximum(wish, px * s + peak - risk)
    wish = np.where((peak >= risk - 1e-9) & (wish < here), wish, -np.inf)
    level = np.maximum(stop * s, np.r_[-np.inf, np.maximum.accumulate(wish)[:-1]])
    out_at = worst[a:b + 1] * s <= level + 1e-7
    first_half = way == "half"
    halves = np.flatnonzero(far[1:] > (px * s + risk) + 1e-7) + 1 if first_half else np.empty(0, int)
    took = len(halves) and halves[0] < n and (halves[0] < seen) and not (reason in (SL, MOVED) and halves[0] == n - 1)
    won = far > goal * s + 1e-7
    won[0] = False
    fine = bool(x["ok"][a:a + seen].all()) and not out_at[:seen - 1].any() and (first_half or not won[:seen - 1].any())
    after = inside[b + 1] if b + 1 < len(x["ok"]) and x["ok"][b + 1] else close[b]
    if reason in (SL, MOVED):
        fine = fine and out_at[-1]
        out = min(level[-1], after * s) * s
        fine = fine and (reason == MOVED) == (level[-1] > stop * s + 1e-9)
    elif reason == TP:
        fine, out = fine and won[-1] and not out_at[-1] and not first_half, goal
    elif reason == GAP:
        fine, out = fine and not x["ok"][b + 1], close[b]
    else:
        fine = fine and not out_at[seen - 1]
        out = inside[b] if x["ok"][b] else close[b - 1]
        if reason == TIME:
            fine = fine and n - 1 == hold
        else:
            buy, sell = (v[b - 10:b].sum() for v in (flows[::-1] if flows else (x["buy"], x["sell"])))
            against = sell if s > 0 else buy
            fine = fine and way == "flow" and against >= .65 * (buy + sell) - 1e-6 and n - 1 >= 10
    share = .5 if took else 1.0
    gross = (.5 * risk / w if took else 0) + share * (out - px) * s / w
    maker = (.5 if took else 0) + (share if reason == TP else 0)
    known_late = not q[T["control"]] and known != a + zero                       # decided at the end of the second before
    return [known_late, abs(px - entry[a]) > 1e-6, not (fine and abs(out - q[T["out"]]) < 1e-6),
            not (abs(gross - q[T["gross"]]) < 1e-9 and abs(maker - q[T["maker"]]) < 1e-9 and abs(q[T["taker"]] + maker - 2) < 1e-9)]


_M = {}


def _day(directory, day):
    if not _M:
        m = data.load(directory)
        keep = m["t"] >= evaluate.ms("2022-12-01")
        _M.update({k: v[keep] for k, v in m.items()})
    seconds.pace()
    x = day_events(directory, day, _M)
    if x is not None:
        part = Path(directory) / "flow" / f"{day}.{os.getpid()}.npz"
        np.savez_compressed(part, **x)
        os.replace(part, part.with_name(f"{day}.npz"))
    return day, 0 if x is None else len(x["events"]), 0 if x is None else len(x["trades"])


def run_days(directory, processes=4):
    from .books import low_priority
    (Path(directory) / "flow").mkdir(exist_ok=True)
    days = [f.stem for f in sorted((Path(directory) / "seconds").glob("????-??-??.npz"))]
    todo = [d for d in days if not (Path(directory) / "flow" / f"{d}.npz").exists()]
    low_priority()
    with ProcessPoolExecutor(int(processes), initializer=low_priority) as pool:
        jobs = {pool.submit(_day, str(directory), d): d for d in todo}
        for f in as_completed(jobs):
            try:
                print(*f.result(), flush=True)
            except Exception as exc:
                print("FAILED", jobs[f], repr(exc)[:300], flush=True)


# ------------------------------------------------------------------ choice, controls, verdicts

def filters(ev, t, net, rows, tag):
    """The trades of a setting that pass a filter and are taken when only one position may be open."""
    from . import scalper_report as P
    of = t[rows, 0].astype(int)
    if tag == "HOT":
        rows = rows[ev[of, E["hot"]] > 1]
    elif tag == "BOOK":
        rows = rows[ev[of, E["book"]] > .2]
    elif tag == "CHEAP":
        rows = rows[np.abs(t[rows, T["target"]] / t[rows, T["px"]] - 1) >= 3 * COST]
    rows = P.alone(rows, t) if len(rows) else rows
    return rows[paused(t[rows, T["entry_s"]] // DAY_S, net[rows])] if tag == "PAUSE" else rows


def paused(day, net):
    """Which trades remain when three losses in a row end the day."""
    keep, streak, today = np.zeros(len(net), "?"), 0, -1
    for k, (d, x) in enumerate(zip(day.tolist(), net.tolist())):
        if d != today:
            today, streak = d, 0
        if streak < 3:
            keep[k] = True
            streak = streak + 1 if x < 0 else 0
    return keep


def load(directory):
    ev, tr, n, checked = [], [], 0, 0
    for f in sorted((Path(directory) / "flow").glob("????-??-??.npz")):
        with np.load(f) as z:
            t = z["trades"]
            t[:, 0] += n
            n += len(z["events"])
            checked = checked + z["checked"]
            ev.append(z["events"]), tr.append(t)
    return np.concatenate(ev), np.concatenate(tr), checked


def name_of(c):
    return "/".join(CFG[c])


def assess(directory):
    from . import scalper_report as P
    sys.stdout.reconfigure(encoding="utf-8")
    ev, t, checked = load(directory)
    m = data.load(directory)
    m = {k: v[m["t"] >= evaluate.ms("2022-12-01")] for k, v in m.items()}
    funding = P.funding_of(t, m)
    net = P.net_of(t, funding)
    lo_ms, sealed = evaluate.ms(P.FIRST), evaluate.ms(evaluate.HOLDOUT)
    trials = P.EARLIER_TRIALS + len(SETUPS) * len(FILTERS) * len(CFG)
    setup, real = ev[t[:, 0].astype(int), E["setup"]].astype(int), t[:, T["control"]] == 0
    bad = {c: int(n) for c, n in zip(CHECKS, checked[1:]) if n}
    print(len(ev), "events,", int(real.sum()), "trades,", int(checked[0]), "read again, failed:", bad or "none", flush=True)

    def told(rows):
        d = P.describe(rows, t, net, funding)
        if len(rows):
            d["exits"] = {n: round(float((t[rows, T["reason"]] == i).mean()), 3) for i, n in enumerate(REASONS) if (t[rows, T["reason"]] == i).any()}
        return d
    records, configs, save = [], {}, {}
    for k, label in enumerate(SETUPS):
        for tag in FILTERS:
            name = f"FL_{label}_{tag}"
            variants = {name_of(c): filters(ev, t, net, np.flatnonzero(real & (setup == k) & (t[:, 1] == c)), tag) for c in range(len(CFG))}
            variants = {c: r for c, r in variants.items() if len(r)}
            base = variants.get(name_of(DEFAULT), np.empty(0, int))
            if len(base) < 30:
                records.append({"strategy": name, "signals": int((ev[:, E["setup"]] == k).sum()), "verdict": None})
                continue
            rec = {"strategy": name, "default": name_of(DEFAULT), "variants": len(variants), "signals": int((ev[:, E["setup"]] == k).sum()), "whole_history": told(base), "controls": P.controls(base, t, net)}
            oos, folds, chosen, new = P.walk(variants, t, net)
            if oos is not None and len(oos):
                d = stats.daily((t[oos, T["exit_s"]] * 1000).astype("i8"), net[oos], evaluate.ms(P.TESTS[0]), sealed)
                rec["walk_forward"] = told(oos) | {"folds": folds, "dsr": round(stats.deflated_sharpe(d, trials), 4)}
            rec["holdout"] = told(new) | {"variant": chosen}
            many = [v for v in variants.values() if (t[v, T["exit_s"]] * 1000 < sealed).sum() >= 50]
            if many:
                rec["spa_p"] = round(stats.spa(np.array([stats.daily((t[v, T["exit_s"]] * 1000).astype("i8"), net[v], lo_ms, sealed) for v in many])), 4)
            rec["verdict"] = evaluate.judge({**rec, "walk_forward": rec.get("walk_forward") or {"trades": 0}})
            records.append(rec)
            configs[name] = P.settings(variants, t, net)
            save[f"{name}_BASE"] = base
            wf = np.concatenate([oos if oos is not None else np.empty(0, int), new]).astype(int)
            if len(wf):
                save[f"{name}_WF"] = wf
            w, o, h, c = rec["whole_history"], rec.get("walk_forward") or {}, rec["holdout"], rec["controls"]
            print(f"{name:<22}{w['trades']:>6} g{w['gross_bps']} n{w['net_bps']} {w['net_ci']} win{w['win_rate']} rnd g{(c.get('random') or {}).get('gross_bps')} better{c.get('better_than_random_bps')}"
                  f" | wf {o.get('trades')} n{o.get('net_bps')} {o.get('net_ci')} dsr{o.get('dsr')} spa{rec.get('spa_p')} | 2026 {h.get('trades')} n{h.get('net_bps')} {h.get('net_ci')} | {rec['verdict']}", flush=True)
    rows = np.unique(np.concatenate(list(save.values())))
    np.savez_compressed(Path(directory) / "flow-trades.npz", events=ev, trades=t[rows], net=net[rows], **{f"v_{k}": np.searchsorted(rows, v) for k, v in save.items()})
    out = {"records": records, "configs": configs, "checked": int(checked[0]), "failed_checks": bad, "trials": trials, "days": len(list((Path(directory) / "flow").glob("????-??-??.npz")))}
    (Path(directory) / "audit-flow.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


def publish(directory, symbol="BTCUSDT"):
    from .publish_research import NOTIONAL, Store, number
    found = json.loads((Path(directory) / "audit-flow.json").read_text(encoding="utf-8"))
    if found["failed_checks"]:
        raise SystemExit("trades failed the second reading: nothing stored")
    moment = lambda s: datetime.fromtimestamp(s, timezone.utc)                                                   # noqa: E731
    with np.load(Path(directory) / "flow-trades.npz") as z, Store(STRATEGY, symbol, data.load(directory), replace=True) as store:
        ev, t, net, used = z["events"], z["trades"], z["net"], set()
        for key in z.files:
            if not key.startswith("v_"):
                continue
            rows = z[key]
            setup = key.split("_")[2]

            def lines():
                for k in rows.tolist():
                    q, e = t[k], ev[int(t[k, 0])]
                    one = int(q[0]) * 100 + int(q[1])
                    used.add((one, k))
                    s, px = q[T["side"]], q[T["px"]]
                    yield (key[2:], one, "1s", setup, float(e[E["level"]]), moment(e[E["second"]]), "LONG" if s > 0 else "SHORT", moment(q[T["entry_s"]]), px, NOTIONAL, q[T["target"]], q[T["stop"]], moment(q[T["exit_s"]]), q[T["out"]],
                           {GAP: "TIME"}.get(int(q[T["reason"]]), REASONS[int(q[T["reason"]])]), NOTIONAL * q[T["gross"]], NOTIONAL * (q[T["gross"]] - net[k]), NOTIONAL * net[k])
            store.write(lines())

        def reasons():
            for one, k in sorted(used):
                e = ev[int(t[k, 0])]
                kind = int(e[E["level_type"]])
                yield one, {"setup": SETUPS[int(e[E["setup"]])], "setting": name_of(one % 100), "side": int(e[E["side"]]), "signal_ms": int(e[E["second"]] * 1000), "level": number(e[E["level"]], 8), "low": number(e[E["low"]], 8),
                            "high": number(e[E["high"]], 8), "level_type": R.LEVELS[kind] if kind >= 0 else None, "last_stop": number(t[k, T["last_stop"]], 8),
                            "values": {n: number(e[E[n]], 4) for n in ("rate_x", "bought", "hot", "book", "range_bp", "wall_x")}, "checks": list(CHECKS)}
        store.explain(reasons())
        store.settings(found["records"], found["configs"])


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("trades", "assess", "publish"):
        raise SystemExit(__doc__)
    {"trades": run_days, "assess": assess, "publish": publish}[sys.argv[1]](*sys.argv[2:])
