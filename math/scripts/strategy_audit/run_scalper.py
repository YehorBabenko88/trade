"""Two scalping strategies on every second of the archived order book and tape: breakout of a level, and return after a spike.

    python -m strategy_audit.run_scalper trades <directory> [processes]    (seconds/, minutes.npz -> scalper/<day>.npz)
    python -m strategy_audit.run_scalper assess <directory>                (audit-scalper.json, scalper-trades.npz)
    python -m strategy_audit.run_scalper publish <directory>               (POSTGRES_DSN; journal, reasons, entry statistics)

Rules, settings, filters and controls below were written before any return was looked at. 2026 is sealed: it is
reported once and chooses nothing. A row of seconds is known at its end; the order meets the best price
``seconds.LATENCY_MS`` after that. Long and short are mirror images; the text describes the long one.

BREAKOUT (``BO_``). Levels known at the minute's open and not traded through since they were made: the high of the UTC day
(at least 30 minutes old), of the day before, of a consolidation (4 h within 1 %), and round thousands not crossed for 4 h.

* trigger ``EATEN``: price within 3 bp below the level, where the resting offer (level and 1 bp above) was at least three
  times the usual, has halved within a minute, and takers bought at least half of what disappeared;
* trigger ``BREAK``: the first second that ends with the best bid at or above the level.

Filters: ``TOUCH`` at least two separate approaches in 24 h; ``SQUEEZE`` also rising lows and shallow pullbacks; ``TAPE`` also a
burst of taker buying; ``WALL`` also an eaten offer; ``FULL`` everything (the strategy as described by the user); ``ALL`` none.
Exits: stop 3, 8 or 15 bp behind the level; out at market when the price has not moved 2 bp in favour after 5 or 10 seconds (or no
such rule); take-profit half at 0.5 % and half at 1 %, all at 0.5 %, all at 1.5 %, or halves plus an exit when the impulse fades.

RETURN (``RV_``). The price fell by 0.5, 1 or 1.5 % within one or five minutes.

* trigger ``TURN``: no new low for ten seconds, 5-35 % of the fall already regained, takers buy: entry at market;
* trigger ``GRID``: while it falls, three resting bids (at the best bid, 15 and 30 % of the fall lower) for two minutes; a bid
  fills only when a trade goes THROUGH its price.

Filters: ``FLAT`` no trend in the day before; ``CLIMAX`` five times the usual volume; ``ABSORB`` heavy selling that no longer moves the
price; ``WALL`` an unusually large bid near; ``FAR`` far from the 24 h VWAP; ``LIQ`` falling open interest (forced exits); ``FULL``
CLIMAX and FAR and (ABSORB or WALL). Exits: take-profit after 30 or 50 % of the fall, stop beyond the low by 10 or 25 % of the fall,
at most 5, 15 or 60 minutes.

Costs: taker 5.5 bp, maker 2 bp, 0.5 bp on every market order beyond the archived best price; no size effect (100 USD).
The audit's floor of 1 % per take-profit does not apply: the user's own targets are tested.
Controls: the same trade at random seconds of the same day, the same signal in the opposite direction, the move after the
signal without any exit rule.
"""
from __future__ import annotations

import datetime as dt
import itertools
import json
import math
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

from . import data, evaluate, seconds, stats
from .engine import njit

DAY_S, PAD = 86_400, 7_200
TAKER, MAKER, SLIP = 5.5e-4, 2.0e-4, .5e-4
COOLDOWN = 600
LEVELS = ("DAY", "PREV_DAY", "RANGE", "ROUND")
BO_STOPS, BO_MOMENTUM = (3e-4, 8e-4, 15e-4), (0, 5, 10)
BO_TARGETS = {"half": (.005, .010, 0), "tp0.5": (.005, .005, 0), "tp1.5": (.015, .015, 0), "fade": (.005, .010, 1)}
BO_HOLD = 1800
BO_CFG = [(s, m, t) for s in BO_STOPS for m in BO_MOMENTUM for t in BO_TARGETS]
BO_DEFAULT = BO_CFG.index((8e-4, 10, "fade"))
SPIKES = tuple(itertools.product((.005, .010, .015), (60, 300)))
RV_CFG = list(itertools.product((.3, .5), (.10, .25), (300, 900, 3600)))
RV_DEFAULT = RV_CFG.index((.5, .25, 900))
SPIKE_DEFAULT = SPIKES.index((.010, 300))
KINDS = ("BO_BREAK", "BO_EATEN", "RV_TURN", "RV_GRID")
AHEAD = (1, 3, 5, 10, 30, 60, 300, 900, 1800, 3600)
TP, SL, TIME, MOMENTUM, FADE, GAP = range(6)
REASONS = ("TP", "SL", "TIME", "MOMENTUM", "FADE", "GAP")
RANDOM = 5
FEATURES = ("level_type", "touches", "low_slope_bp", "pullback_bp", "wall_ratio", "eaten", "eaten_by_tape", "burst", "imbalance_5s", "imbalance_60s",
            "book_3bp", "big_trade", "spread_bp", "spike_pct", "spike_seconds", "regained", "climax", "absorb", "wall_near", "vwap_dist_pct", "ema_dist_pct",
            "sigma_1h_bp", "range_24h_pct", "return_1h_pct", "return_24h_pct", "oi_10m_pct", "oi_1h_pct", "basis_bp", "long_short", "hour")
F = {n: i for i, n in enumerate(FEATURES)}
TRADE = ("event", "cfg", "entry_s", "exit_s", "side", "px", "gross", "taker", "maker", "reason", "mfe", "mae", "stop", "target", "control")


# ------------------------------------------------------------------ the second rows of a day and its neighbours

FIELDS = ("bid", "ask", "bid_lo", "ask_hi", "bid_in", "ask_in", "hi", "lo", "last", "buy", "sell", "big", "wall_bid", "wall_ask")


def window(directory, day, extra=()):
    """Rows of two hours before, the day and two hours after; missing neighbours are rows that are not ``ok``."""
    n = DAY_S + 2 * PAD
    x = {f: np.zeros(n) for f in (*FIELDS, *extra)} | {"ok": np.zeros(n, "?"), "base": np.zeros(n, "i4"), "depth": np.zeros((n, 2 * seconds.BINS), "u1")}
    d = dt.date.fromisoformat(day)
    for shift, src, dst in ((-1, slice(DAY_S - PAD, None), slice(0, PAD)), (0, slice(None), slice(PAD, PAD + DAY_S)), (1, slice(0, PAD), slice(PAD + DAY_S, None))):
        f = Path(directory) / "seconds" / f"{d + dt.timedelta(shift)}.npz"
        if not f.exists():
            continue
        with np.load(f) as z:
            for k in x:
                v = z[k][src]
                x[k][dst] = v / seconds.TICKS if k in ("bid", "ask", "bid_lo", "ask_hi", "bid_in", "ask_in", "hi", "lo", "last") else v
    return x


def mirrored(x):
    """The same day upside down, so that one set of rules serves both directions: prices become ``-price``."""
    y = dict(x, bid=-x["ask"], ask=-x["bid"], bid_lo=-x["ask_hi"], ask_hi=-x["bid_lo"], bid_in=-x["ask_in"], ask_in=-x["bid_in"], last=-x["last"],
             buy=x["sell"], sell=x["buy"], big=-x["big"], wall_bid=x["wall_ask"], wall_ask=x["wall_bid"])
    traded = x["hi"] > 0
    y["hi"], y["lo"] = np.where(traded, -x["lo"], -np.inf), np.where(traded, -x["hi"], np.inf)
    return y


def upright(x):
    traded = x["hi"] > 0
    return dict(x, hi=np.where(traded, x["hi"], -np.inf), lo=np.where(traded, x["lo"], np.inf))


# ------------------------------------------------------------------ levels, known at each minute's open

@njit(cache=True)
def _levels(h, l, c, first, n, sign, out):
    """``out[minute, type]`` in signed prices (NaN: none). ``h l c`` are signed too, ``first`` is the day's first row."""
    for k in range(n):
        i = first + k
        top, at = -np.inf, -1
        for j in range(first, i):
            if h[j] > top:
                top, at = h[j], j
        if k >= 60 and at <= i - 30:
            out[k, 0] = top
        before = h[first - 1440:first].max()
        if before > top:
            out[k, 1] = before
        hi, lo, at = -np.inf, np.inf, -1
        for j in range(i - 240, i):
            lo = min(lo, l[j])
            if h[j] > hi:
                hi, at = h[j], j
        if (hi - lo) <= .01 * abs(c[i - 1]) and at <= i - 15:
            out[k, 2] = hi
        r = math.ceil(abs(c[i - 1]) / 1000) * 1000.0 if sign > 0 else -math.floor(abs(c[i - 1]) / 1000) * 1000.0
        if hi < r:
            out[k, 3] = r


@njit(cache=True)
def _approaches(h, l, i, level):
    """Separate approaches within 5 bp in the 24 h before minute ``i``; between two the price was 15 bp away."""
    count, away = 0, True
    w = abs(level)
    for j in range(i - 1440, i):
        if away and h[j] >= level - 5e-4 * w and h[j] <= level + 5e-4 * w:
            count += 1
            away = False
        elif not away and h[j] < level - 15e-4 * w:
            away = True
    return count


# ------------------------------------------------------------------ triggers

DECODED = seconds.decode(np.arange(256))


@njit(cache=True)
def _offer(depth, base, table, s, level, sign):
    """Resting volume at the level and 1 bp beyond it."""
    b = int(math.floor(math.log(abs(level)) * 1e4)) - base[s]
    total = 0.0
    for k in (b, b + sign):
        if 0 <= k < depth.shape[1]:
            total += table[depth[s, k]]
    return total


@njit(cache=True)
def _breakouts(x_ok, bid, ask, hi, buy, depth, base, table, level, sign, start, stop, out):
    """Rows ``(second, trigger, type, level, wall ratio, eaten, by tape)``."""
    n = 0
    ready = np.zeros((2, level.shape[1]), "i8")
    for s in range(start, stop):
        if not x_ok[s] or not x_ok[s - 1]:
            continue
        minute = (s - start) // 60
        for q in range(level.shape[1]):
            p = level[minute, q]
            if not math.isfinite(p):
                continue
            w = abs(p)
            if bid[s] < p - 3e-4 * w or bid[s - 1] >= p:
                continue
            clean = True
            for j in range(start + minute * 60, s):
                if hi[j] > p:
                    clean = False
                    break
            if not clean:
                continue
            crossed = bid[s] >= p
            if s < ready[0 if crossed else 1, q]:
                continue
            peak, usual, m = 0.0, 0.0, 0
            for j in range(s - 60, s):
                if x_ok[j]:
                    peak = max(peak, _offer(depth, base, table, j, p, sign))
            for j in range(s - 300, s, 10):                                      # an ordinary pair of bins near the price
                if x_ok[j]:
                    for a in range(1, 5):
                        k = seconds.BINS - 1 + sign * a if sign > 0 else seconds.BINS - 1 - a
                        usual += table[depth[j, k]] * 2
                        m += 1
            usual = usual / m if m else 0.0
            now = _offer(depth, base, table, s, p, sign)
            taken = buy[s - 9:s + 1].sum()
            ratio = peak / usual if usual > 0 else 0.0
            gone = 1 - now / peak if peak > 0 else 0.0
            tape = taken / (peak - now) if peak > now else 0.0
            if not crossed and not (ask[s] <= p + 1e-4 * w and ratio >= 3 and gone >= .5 and tape >= .5):
                continue
            if n < len(out):
                out[n] = np.array([float(s), float(0 if crossed else 1), float(q), float(p), float(ratio), float(gone), float(min(tape, 99.0))])
                n += 1
            ready[0 if crossed else 1, q] = s + COOLDOWN
    return n


@njit(cache=True)
def _spikes(x_ok, bid, hi, lo, buy, sell, k, width, start, stop, out):
    """Rows ``(second, trigger, top, low, seconds since the low)`` after a fall of ``k`` within ``width`` seconds."""
    n, ready, armed = 0, 0, 0
    s = start
    while s < stop:
        if not x_ok[s]:
            s += 1
            continue
        top, low, at, high_at = -np.inf, np.inf, s, s
        for j in range(s - width - 10, s + 1):
            if hi[j] > top:
                top, high_at, low, at = hi[j], j, np.inf, j
            if lo[j] < low:
                low, at = lo[j], j
        w = abs(top)
        if not (math.isfinite(top) and math.isfinite(low)) or top - low < k * w or at - high_at > width:
            s += 1
            continue
        if s >= ready and bid[s] <= top - k * w:
            if n < len(out):
                out[n] = np.array([float(s), float(1), float(top), float(low), float(s - at)])
                n += 1
            ready = s + COOLDOWN
        regained = (bid[s] - low) / (top - low)
        if s >= armed and s - at >= 10 and .05 <= regained <= .35 and buy[s - 4:s + 1].sum() > sell[s - 4:s + 1].sum():
            if n < len(out):
                out[n] = np.array([float(s), float(0), float(top), float(low), float(s - at)])
                n += 1
            armed = s + COOLDOWN
        s += 1
    return n


# ------------------------------------------------------------------ trades

@njit(cache=True)
def _market(ok, bid, bid_lo, bid_in, ask_in, hi, buy, sell, s, stop, t1, t2, fade, momentum, hold, out):
    """A market order after row ``s``. ``t1 t2``: distances of the two halves. False when it cannot be filled."""
    e = s + 1
    if e + 1 >= len(ok) or not ok[e] or bid_in[e] <= stop:
        return False
    px = ask_in[e]
    w = abs(px)
    g1, g2 = px + t1 * w, px + t2 * w
    left, gross, taker, maker, reason = 1.0, 0.0, 1.0, 0.0, TIME
    best, worst, last = 0.0, 0.0, e
    j = e
    while True:
        if j >= len(ok) or not ok[j]:
            gross += left * (bid[last] - px) / w                                 # the book is lost: the last price known
            taker += left
            reason = GAP
            j = last
            break
        worst = min(worst, (bid_lo[j] - px) / w)
        if bid_lo[j] <= stop:
            out_px = min(stop, bid_in[j + 1]) if j + 1 < len(ok) and ok[j + 1] else min(stop, bid[j])
            gross += left * (out_px - px) / w
            taker += left
            reason = SL
            break
        if j > e:
            best = max(best, (bid[j] - px) / w)
            if left == 1.0 and hi[j] > g1:
                part = .5 if t2 > t1 else 1.0
                gross += part * t1
                maker += part
                left -= part
                reason = TP
            if left > 0 and hi[j] > g2:
                gross += left * t2
                maker += left
                left = 0.0
                reason = TP
            if left == 0:
                break
        last = j
        why = -1
        if j - e + 1 >= hold:
            why = TIME
        elif momentum and j - e + 1 == momentum and (bid[j] - px) / w < 2e-4:
            why = MOMENTUM
        elif fade and best >= 10e-4:
            b, a = buy[j - 4:j + 1].sum(), sell[j - 4:j + 1].sum()
            if a - b >= .3 * (a + b) and a + b > 0:
                why = FADE
        if why >= 0:
            out_px = bid_in[j + 1] if j + 1 < len(ok) and ok[j + 1] else bid[j]
            gross += left * (out_px - px) / w
            taker += left
            reason = why
            j = min(j + 1, len(ok) - 1)
            break
        j += 1
    out[:] = np.array([float(e), float(j), float(px), float(gross), float(taker), float(maker), float(reason), float(best), float(worst), float(stop), float(g2)])
    return True


@njit(cache=True)
def _grid(ok, bid, bid_lo, bid_in, hi, lo, s, fall, regain, beyond, hold, out):
    """Three resting bids after row ``s``, a third of the position each; the rest is cancelled after 120 seconds or at the first exit."""
    e = s + 1
    if e + 1 >= len(ok) or not ok[e]:
        return False
    first = bid_in[e]
    w = abs(first)
    price = np.array([first, first - .15 * fall, first - .30 * fall])
    stop, goal = first - (.30 + beyond) * fall, first + regain * fall
    filled = np.zeros(3, "?")
    got, cost, begun, j, last = 0, 0.0, -1, e, e
    best, worst, taker = 0.0, 0.0, 0.0
    while True:
        if j >= len(ok) or not ok[j]:
            if not got:
                return False
            value, reason, j, taker = bid[last], GAP, last, 1.0
            break
        if j - e < 120 and j > e:
            for q in range(3):
                if not filled[q] and lo[j] < price[q] - 1e-9 * w:
                    filled[q] = True
                    got += 1
                    cost += price[q]
                    begun = j if begun < 0 else begun
        if not got:
            if j - e >= 120 or hi[j] > goal:
                return False
            last = j
            j += 1
            continue
        mean = cost / got
        worst = min(worst, (bid_lo[j] - mean) / w)
        if bid_lo[j] <= stop:
            value = min(stop, bid_in[j + 1]) if j + 1 < len(ok) and ok[j + 1] else min(stop, bid[j])
            reason, taker = SL, 1.0
            break
        if j > begun:
            best = max(best, (bid[j] - mean) / w)
            if hi[j] > goal:
                value, reason = goal, TP
                break
        last = j
        if j - begun >= hold:
            value = bid_in[j + 1] if j + 1 < len(ok) and ok[j + 1] else bid[j]
            reason, taker = TIME, 1.0
            j = min(j + 1, len(ok) - 1)
            break
        j += 1
    mean = cost / got
    share = got / 3
    out[:] = np.array([float(begun), float(j), float(mean), float(share * (value - mean) / w), float(share * taker), float(share * (2 - taker)), float(reason), float(best), float(worst), float(stop), float(goal)])
    return True


# ------------------------------------------------------------------ what is known at the signal

def _bars(m, i, side):
    """Values from the minutes that ended before minute row ``i``."""
    c, day, hour = m["c"], slice(i - 1440, i), slice(i - 60, i)
    r = np.diff(np.log(c[i - 61:i]))
    v = m["v"][day]
    p = c[i - 1]
    weight = np.exp(-np.arange(239, -1, -1) / 60)
    change = lambda x, n: (x[i] / x[i - n] - 1) * 100 if x[i - n] > 0 else math.nan                      # noqa: E731
    return {"vwap_dist_pct": side * (p / ((c[day] * v).sum() / v.sum()) - 1) * 100, "ema_dist_pct": side * (p / ((c[i - 240:i] * weight).sum() / weight.sum()) - 1) * 100,
            "sigma_1h_bp": r.std() * 1e4, "range_24h_pct": (m["h"][day].max() / m["l"][day].min() - 1) * 100, "return_1h_pct": side * (p / c[i - 61] - 1) * 100,
            "return_24h_pct": side * (p / c[i - 1441] - 1) * 100, "oi_10m_pct": change(m["oi"], 10), "oi_1h_pct": change(m["oi"], 60),
            "basis_bp": side * m["basis"][i] * 1e4, "long_short": m["lsr"][i], "hour": float((m["t"][i] // 3_600_000) % 24)}


def _flow(x, s, sign, usual):
    five, sixty = slice(s - 4, s + 1), slice(s - 59, s + 1)
    b5, a5, b60, a60 = x["buy"][five].sum(), x["sell"][five].sum(), x["buy"][sixty].sum(), x["sell"][sixty].sum()
    before = (x["buy"][s - 304:s - 4].sum() + x["sell"][s - 304:s - 4].sum()) / 60
    row = DECODED[x["depth"][s]]
    row = row if sign > 0 else row[::-1]
    mid = seconds.BINS - 1 if sign > 0 else seconds.BINS
    bids, asks = row[mid - 3:mid].sum(), row[mid + 1:mid + 4].sum()
    big = x["big"][five]
    return {"burst": b5 / before if before > 0 else math.nan, "imbalance_5s": (b5 - a5) / (b5 + a5) if b5 + a5 else 0.0,
            "imbalance_60s": (b60 - a60) / (b60 + a60) if b60 + a60 else 0.0, "book_3bp": (bids - asks) / (bids + asks) if bids + asks else 0.0,
            "big_trade": big[np.argmax(np.abs(big))], "spread_bp": (x["ask"][s] - x["bid"][s]) / abs(x["bid"][s]) * 1e4,
            "climax": (b60 + a60) / usual if usual > 0 else math.nan}


def _shape(x, s, level):
    """The approach of the last 30 minutes: slope of the 5-minute lows (bp per bar) and the deepest pullback of 15 minutes."""
    lows = x["lo"][s - 1799:s + 1].reshape(6, 300).min(1)
    w = abs(level)
    slope = float(np.polyfit(np.arange(6), lows / w * 1e4, 1)[0]) if np.isfinite(lows).all() else math.nan
    return {"low_slope_bp": slope, "pullback_bp": float((level - x["lo"][s - 899:s + 1].min()) / w * 1e4)}


def _absorb(x, s):
    """Selling of ten seconds against the minute before, when it no longer lowered the price by more than 2 bp."""
    sold, before = x["sell"][s - 9:s + 1].sum(), x["sell"][s - 69:s - 9].sum() / 6
    held = x["lo"][s - 9:s + 1].min() >= x["lo"][s - 69:s - 9].min() - 2e-4 * abs(x["bid"][s])
    return sold / before if held and before > 0 else 0.0


# ------------------------------------------------------------------ one day

def day_events(directory, day, m, only=None):
    """Signals of a day and their trades under every setting, the controls included."""
    raw = window(directory, day)
    ms = int(dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    first = int(np.searchsorted(m["t"], ms))
    if first < 2000 or first + 1440 > len(m["t"]) or m["t"][first] != ms:
        return None
    rng = np.random.default_rng(ms // 86_400_000)
    faces = {1: upright(raw), -1: mirrored(raw)}
    events, features, paths, trades = [], [], [], []
    row = np.zeros(11)

    def add(kind, side, s, values, reference):
        x, i = faces[side], first + (s - PAD) // 60
        known = _bars(m, i, side) | _flow(x, s, side, np.nansum(m["v"][i - 60:i]) / 60) | values
        features.append([known.get(f, math.nan) for f in FEATURES])
        one = len(events)
        events.append((ms // 1000 + s - PAD + 1, KINDS.index(kind), side, *reference))
        e = s + 1
        if x["ok"][e]:
            mid = (x["bid_in"][e] + x["ask_in"][e]) / 2
            at = np.minimum(s + np.array(AHEAD), len(x["ok"]) - 1)
            paths.append(np.where(x["ok"][at], ((x["bid"][at] + x["ask"][at]) / 2 - mid) / abs(mid), np.nan))
        else:
            paths.append(np.full(len(AHEAD), np.nan))
        return one

    def keep(one, cfg, side, control):
        trades.append((one, cfg, ms // 1000 + row[0] - PAD, ms // 1000 + row[1] - PAD, side, abs(row[2]), *row[3:9], abs(row[9]), abs(row[10]), control))

    def market(x, s, stop, t1, t2, fade, momentum, hold):
        return _market(x["ok"], x["bid"], x["bid_lo"], x["bid_in"], x["ask_in"], x["hi"], x["buy"], x["sell"], s, stop, t1, t2, fade, momentum, hold, row)

    def controls(one, cfg, side, s, stop, t1, t2, fade, momentum, hold):
        """Opposite direction, and random seconds of the day, with the same distances."""
        x, y = faces[side], faces[-side]
        away = (x["ask_in"][s + 1] - stop) / abs(stop)
        for who, k, code in [(y, s, 1)] + [(x, int(z), 2) for z in rng.integers(PAD, PAD + DAY_S, RANDOM)]:
            if who["ok"][k + 1] and market(who, k, who["ask_in"][k + 1] - away * abs(stop), t1, t2, fade, momentum, hold):
                keep(one, cfg, -side if code == 1 else side, code)

    for side, x in faces.items():
        h, l = (m["h"], m["l"]) if side > 0 else (-m["l"], -m["h"])
        level = np.full((1440, len(LEVELS)), np.nan)
        _levels(h, l, side * m["c"], first, 1440, side, level)
        found = np.zeros((4000, 7))
        n = _breakouts(x["ok"], x["bid"], x["ask"], x["hi"], x["buy"], x["depth"], x["base"], DECODED, level, side, PAD, PAD + DAY_S, found)
        for s, trigger, q, p, ratio, gone, tape in found[:n]:
            s, i = int(s), first + (int(s) - PAD) // 60
            one = add("BO_EATEN" if trigger else "BO_BREAK", side, s, {"level_type": q, "touches": _approaches(h, l, i, p), "wall_ratio": ratio, "eaten": gone,
                      "eaten_by_tape": tape, **_shape(x, s, p)}, (abs(p), 0.0, q))
            for cfg, (away, momentum, target) in enumerate(BO_CFG):
                setting = p - away * abs(p), *BO_TARGETS[target], momentum, BO_HOLD
                if market(x, s, *setting):
                    keep(one, cfg, side, 0)
                    if cfg == BO_DEFAULT:
                        controls(one, cfg, side, s, *setting)
        for q, (k, width) in enumerate(SPIKES):
            found = np.zeros((1000, 5))
            n = _spikes(x["ok"], x["bid"], x["hi"], x["lo"], x["buy"], x["sell"], k, width, PAD, PAD + DAY_S, found)
            for s, trigger, top, low, age in found[:n]:
                s, fall = int(s), top - low
                usual = np.median(x["wall_bid"][s - 300:s][x["ok"][s - 300:s]]) if x["ok"][s - 300:s].any() else 0
                one = add("RV_GRID" if trigger else "RV_TURN", side, s, {"spike_pct": fall / abs(top) * 100, "spike_seconds": width, "regained": (x["bid"][s] - low) / fall,
                          "absorb": _absorb(x, s), "wall_near": x["wall_bid"][s] / usual if usual > 0 else math.nan}, (abs(top), abs(low), q))
                for cfg, (regain, beyond, hold) in enumerate(RV_CFG):
                    if trigger:
                        if _grid(x["ok"], x["bid"], x["bid_lo"], x["bid_in"], x["hi"], x["lo"], s, top - x["bid"][s], regain, beyond, hold, row):
                            keep(one, cfg, side, 0)
                    else:
                        goal = (low + regain * fall - x["ask_in"][s + 1]) / abs(top) if x["ok"][s + 1] else 0
                        if goal <= 0:                                            # the return is already over
                            continue
                        setting = low - beyond * fall, goal, goal, 0, 0, hold
                        if market(x, s, *setting):
                            keep(one, cfg, side, 0)
                            if cfg == RV_DEFAULT:
                                controls(one, cfg, side, s, *setting)
    return {"events": np.array(events, "f8").reshape(-1, 6), "features": np.array(features, "f4").reshape(-1, len(FEATURES)),
            "paths": np.array(paths, "f4").reshape(-1, len(AHEAD)), "trades": np.array(trades, "f8").reshape(-1, len(TRADE))}


_M = {}


def _day(directory, day):
    if not _M:
        m = data.load(directory)
        keep = m["t"] >= evaluate.ms("2022-12-01")
        _M.update({k: v[keep] for k, v in m.items()})
    x = day_events(directory, day, _M)
    if x is not None:
        part = Path(directory) / "scalper" / f"{day}.{os.getpid()}.npz"
        np.savez_compressed(part, **x)
        os.replace(part, part.with_name(f"{day}.npz"))
    return day, 0 if x is None else len(x["events"]), 0 if x is None else len(x["trades"])


def run_days(directory, processes=5):
    from .books import low_priority
    (Path(directory) / "scalper").mkdir(exist_ok=True)
    days = [f.stem for f in sorted((Path(directory) / "seconds").glob("????-??-??.npz"))]
    todo = [d for d in days if not (Path(directory) / "scalper" / f"{d}.npz").exists()]
    low_priority()
    with ProcessPoolExecutor(processes, initializer=low_priority) as pool:
        jobs = {pool.submit(_day, str(directory), d): d for d in todo}
        for f in as_completed(jobs):
            try:
                print(*f.result(), flush=True)
            except Exception as exc:
                print("FAILED", jobs[f], repr(exc)[:300], flush=True)


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("trades", "assess", "publish"):
        raise SystemExit(__doc__)
    if sys.argv[1] == "trades":
        run_days(sys.argv[2], *(int(x) for x in sys.argv[3:4]))
    else:
        from . import scalper_report
        getattr(scalper_report, sys.argv[1])(sys.argv[2])
