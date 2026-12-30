"""Everything a price does at a level, each signal its own trade, WITHOUT a stop (and, on the same signals, with one).

    python -m strategy_audit.run_situations assess <directory>     (audit-situations.json, situations-*.npz)
    python -m strategy_audit.run_situations check <directory>      (a second reading of the stored trades)

Levels (``SOURCES``): highs and lows of completed 1h, 4h, 1d, 1w candles, their volume POCs, confirmed swing extremes,
round numbers, the borders of a quiet day (range of 24 h within ``BOX`` ATR) and yesterday's value area. A level has an
ORIGIN side: where the price was when it was at least 0.6 % away. Distances x below are measured from the level,
positive on the origin side, closes of one-minute candles:

* ``AWAY``: an untouched level is left 2 % behind; ``T`` goes back towards it;
* ``NEAR``: first close within 0.2 % BEFORE any touch; ``F`` against the approach (bounce), ``T`` with it;
* ``MISS``: it was near, never touched, and closed 0.4 % away again; ``F``;
* ``TOUCH1/2/3``: first, second, third touch (between touches the price was 0.6 % away); ``F`` and ``T``;
* ``LIMIT``: an order resting AT the level since the approach began, filled when a minute trades through it; ``F``;
* ``DEEP``: the same 0.3 % beyond the level (the sweep of the stops); ``F``;
* ``REBOUND``: touched, pierced by at most 0.1 %, closed 0.3 % back; ``F``. ``SWEEP``: pierced deeper, came back; ``F``;
* ``STALL``: an hour after the touch neither back nor through; ``F`` and ``T``;
* ``BREAK``: closed 0.2 % beyond; ``T`` with the break, ``F`` against it. ``RUN``: closed 0.6 % beyond; both;
* ``FAILED``: after BREAK closed 0.3 % back on the origin side; ``F``;
* ``RETEST``: after RUN the price came back to the level; ``T``. ``RETESTOK``: then left 0.3 % with the break; ``T``.
  ``RETESTBAD``: then closed 0.3 % back on the origin side; ``F``.

``F`` = towards the origin side (fade), ``T`` = through the level. AWAY is the exception: ``T`` is towards the level.

Every signal opens its own position of the same size, also while others are open. Exits: a take-profit (0.5 %, 1.15 %
= 1 % net, 2 %, 4 %, or the next untouched level 1-10 % away), a stop (none, 1 %, 3 %), a longest holding time
(1, 7, 30 days or none). An open position is valued every day: a rule must not look good because its losers are still
open. Rules are chosen on such DAILY VALUES of the past only, half year by half year; 2026 is sealed.
Without a stop nearly every take-profit is reached one day, so a hit rate proves nothing. Therefore each result stands
beside entries at any other time of the same month and side with the same exits, beside the worst unrealised loss, the
number of positions held at once and what an isolated margin of 1/2 ... 1/20 would have survived.

All of this was written before any result was looked at.
"""
from __future__ import annotations

import itertools
import json
import math
import sys
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, levels as lv, run_clusters as rc, run_untouched as ut, stats
from .engine import njit

STRATEGY = ("level_situations", "1.0")
SITUATIONS = ("AWAY", "NEAR", "MISS", "TOUCH1", "TOUCH2", "TOUCH3", "LIMIT", "DEEP", "REBOUND", "SWEEP", "STALL", "BREAK", "RUN", "FAILED",
              "RETEST", "RETESTOK", "RETESTBAD")
ways = {"AWAY": "T", "NEAR": "FT", "TOUCH1": "FT", "TOUCH2": "FT", "TOUCH3": "FT", "STALL": "FT", "BREAK": "TF", "RUN": "TF", "RETEST": "T", "RETESTOK": "T"}
RULES = tuple((s, w) for s in SITUATIONS for w in ways.get(s, "F"))
RESTING = ("LIMIT", "DEEP")
ARM, FAR, NEAR, BACK, MISSED, PIERCE, BROKEN, STALL, DEEP = .006, .02, .002, .003, .004, .001, .002, 60, .003
TOL = ut.TOUCH
DAYS = 1440
# name: longest life in minutes
SOURCES = {"LVL_1H": 7 * DAYS, "LVL_4H": 30 * DAYS, "LVL_1D": 90 * DAYS, "LVL_1W": 180 * DAYS, "POC_1H": 7 * DAYS, "POC_4H": 30 * DAYS,
           "POC_1D": 90 * DAYS, "SWING_1H": 14 * DAYS, "SWING_4H": 60 * DAYS, "SWING_1D": 180 * DAYS, "ROUND": 7 * DAYS, "BOX": 3 * DAYS, "VALUE": 3 * DAYS}
BOX = 3.5
SAME_ZONE, SAME_TIME = .0015, 60       # one move over several levels of a zone is one signal
GOALS = (.005, .0115, .02, .04, "NEXT")
STOPS = (0.0, .01, .03)                # 0: none
HOLDS = (1 * DAYS, 7 * DAYS, 30 * DAYS, 0)       # 0: until the target or the end of the data
CONFIGS = tuple(itertools.product(GOALS, STOPS, HOLDS))
DEFAULT = CONFIGS.index((.0115, 0.0, 0))         # the question asked: no stop, no time limit, 1 % net
LEVERAGE, MAINTENANCE = (2, 3, 5, 10, 20), .005
COST = engine.COSTS
WIDTH = 512


def config_name(k):
    goal, stop, hold = CONFIGS[k]
    return f"tp{goal if goal == 'NEXT' else f'{goal * 100:g}'}/{'nosl' if not stop else f'sl{stop * 100:g}'}/{f'{hold // DAYS}d' if hold else 'open'}"


# ------------------------------------------------------------------ levels

def sources(m, bars):
    """{source: price, row known from, open time of its candle, longest life}."""
    out = {}
    for name, life in SOURCES.items():
        kind, _, tf = name.partition("_")
        width = {"1H": 60, "4H": 240, "1D": 1440, "1W": data.WEEK_MIN}.get(tf)
        if kind == "POC":
            b = bars[tf.lower()]
            k = np.flatnonzero(np.isfinite(b["poc"]))
            price, known, born = b["poc"][k], b["t"][k] + width * data.MIN, b["t"][k]
        elif kind == "LVL":
            b = data.resample(m, width)
            price, _, known = lv.periods(b, width)
            born = known - width * data.MIN
        elif kind == "SWING":
            price, _, known = lv.swings(data.resample(m, width))
            born = known - 3 * width * data.MIN
        elif kind == "ROUND":
            week = data.resample(m, data.WEEK_MIN)
            price, known = [], []
            for t, o in zip(week["t"], week["o"]):
                step = 10 ** math.floor(math.log10(o)) / 10
                p = np.arange(math.ceil(o * .85 / step), math.floor(o * 1.15 / step) + 1) * step
                price.append(p)
                known.append(np.full(len(p), t))
            price, known = np.concatenate(price), np.concatenate(known)
            born = known
        elif kind == "BOX":
            b = data.resample(m, 60)
            top, low = (np.lib.stride_tricks.sliding_window_view(x, 24) for x in (b["h"], b["l"]))
            top, low = top.max(1), low.min(1)
            tight = top - low <= BOX * lv.atr(b)[23:]
            k = np.flatnonzero(tight & ~np.r_[False, tight[:-1]])
            price, known = np.r_[top[k], low[k]], np.tile(b["t"][k + 23] + 60 * data.MIN, 2)
            born = known - 24 * 60 * data.MIN
        else:
            days, area = lv.day_profiles(m)
            price, known = np.r_[area[1], area[2]], np.tile((days + 1) * data.DAY, 2)
            born = known - data.DAY
        start = np.searchsorted(m["t"], known)
        ok = np.flatnonzero((start > 0) & (start < len(m["t"])) & np.isfinite(price))
        o = ok[np.lexsort((price[ok], start[ok]))]
        out[name] = {"price": price[o], "start": start[o], "born": born[o], "life": life}
    return out


# ------------------------------------------------------------------ situations

@njit(cache=True)
def _walk(h, l, c, price, start, life):
    """Rows (level, decision row, situation, origin side). For LIMIT and DEEP the row is the minute that filled the order."""
    out, k, n = np.empty((1 << 16, 4), np.int64), 0, len(c)
    for q in range(len(price)):
        p, w, phase, touches, at, depth = price[q], 0, 0, 0, 0, 0.0
        far = near = missed = limit = deep = False
        for j in range(start[q] - 1, min(n, start[q] + life)):
            if k + 8 > len(out):
                more = np.empty((2 * len(out), 4), np.int64)
                more[:k] = out[:k]
                out = more
            if phase == 0:                                   # which side does the price come from
                if j >= start[q] and l[j] <= p * (1 + TOL) and h[j] >= p * (1 - TOL):
                    far = True                               # crossed before the price was ever away: not untouched
                x = c[j] / p - 1
                if abs(x) >= ARM:
                    w, phase, near, missed = (1 if x > 0 else -1), 1, False, False
                if phase == 0 or j < start[q]:
                    continue
            x = (c[j] / p - 1) * w
            low = ((l[j] if w > 0 else h[j]) / p - 1) * w      # the farthest beyond the level
            high = ((h[j] if w > 0 else l[j]) / p - 1) * w
            if j < start[q]:
                continue
            if phase <= 3:
                if low < 0 and not limit:
                    limit = True
                    out[k] = (q, j, 6, w)
                    k += 1
                if low < -DEEP and not deep:
                    deep = True
                    out[k] = (q, j, 7, w)
                    k += 1
            if phase == 1:
                if low <= TOL:
                    touches += 1
                    if touches <= 3:
                        out[k] = (q, j, 2 + touches, w)
                        k += 1
                    phase, at, depth = 2, j, max(0.0, -low)
                else:
                    if x >= FAR and not far and touches == 0:
                        far = True
                        out[k] = (q, j, 0, w)
                        k += 1
                    if x <= NEAR and not near:
                        near = True
                        out[k] = (q, j, 1, w)
                        k += 1
                    elif near and not missed and x >= MISSED:
                        missed = True
                        out[k] = (q, j, 2, w)
                        k += 1
                    elif near and missed and x >= ARM:
                        near = missed = False
                    continue
            if phase == 2:
                depth = max(depth, -low)
                if x >= BACK:
                    out[k] = (q, j, 8 if depth <= PIERCE else 9, w)
                    k += 1
                    phase = 6
                elif x <= -BROKEN:
                    out[k] = (q, j, 11, w)
                    k += 1
                    phase = 3
                    continue
                elif j - at == STALL:
                    out[k] = (q, j, 10, w)
                    k += 1
            if phase == 3:
                if x >= BACK:
                    out[k] = (q, j, 13, w)
                    k += 1
                    phase = 6
                elif x <= -ARM:
                    out[k] = (q, j, 12, w)
                    k += 1
                    phase = 4
                    continue
            if phase == 6:                                   # back on the origin side: armed again from 0.6 %
                if x <= -BROKEN:                             # slipped through without a new approach: no new event
                    phase = 3
                elif x >= ARM:
                    phase, near, missed = 1, False, False
                continue
            if phase == 4 and high >= -TOL:
                out[k] = (q, j, 14, w)
                k += 1
                phase = 5
            if phase == 5 and abs(x) >= BACK:
                out[k] = (q, j, 15 if x < 0 else 16, w)
                k += 1
                break
    return out[:k]


@njit(cache=True)
def _thin(row, side, price, zone, span):
    """Of signals (ordered by row) keeps the first of each zone within ``span`` minutes."""
    keep = np.ones(len(row), np.bool_)
    first = 0
    for k in range(len(row)):
        while row[k] - row[first] > span:
            first += 1
        for q in range(first, k):
            if keep[q] and side[q] == side[k] and abs(price[q] / price[k] - 1) <= zone:
                keep[k] = False
                break
    return keep


def next_levels(m, sets, fill, side, px):
    """The nearest untouched high or low of a 4h, 1d, 1w candle or POC of a day 1 % to 10 % ahead (NaN: none)."""
    best = np.full(len(fill), np.nan)
    for name in ("LVL_4H", "LVL_1D", "LVL_1W", "POC_1D"):
        s = sets[name]
        if "touched" not in s:
            s["touched"] = ut.first_touch(m, s["price"], s["start"])
        # known at the fill: touches up to the minute before it
        lv._next_beyond(fill, px * (1 + side * .01), side, s["price"], s["start"], s["touched"] + 1, s["life"], best)
    far = np.abs(best / px - 1) > .10
    best[far] = np.nan
    return best


def signals(m, sets):
    """{(source, situation, way): fill row, side, price of the fill, whether it is a resting order, level, target}."""
    out, n = {}, len(m["t"])
    for name, s in sets.items():
        ev = _walk(m["h"], m["l"], m["c"], s["price"], s["start"], s["life"])
        for code, situation in enumerate(SITUATIONS):
            e = ev[ev[:, 2] == code]
            rests = situation in RESTING
            fill = e[:, 1] + (0 if rests else 1)
            ok = np.flatnonzero((fill < n) & engine.unbroken(m["t"], np.minimum(fill, n - 1)))
            e, fill = e[ok], fill[ok]
            order = np.lexsort((e[:, 0], fill))
            e, fill = e[order], fill[order]
            level = s["price"][e[:, 0]]
            keep = _thin(fill, e[:, 3], level, SAME_ZONE, SAME_TIME)
            e, fill, level = e[keep], fill[keep], level[keep]
            for way in ways.get(situation, "F"):
                side = e[:, 3] * (1 if way == "F" else -1)
                raw = level * (1 - e[:, 3] * DEEP * (situation == "DEEP")) if rests else m["o"][fill]
                goal = next_levels(m, sets, fill, side, raw)
                if situation == "AWAY":
                    goal = level.copy()
                    goal[(goal / raw - 1) * side < .0115] = np.nan
                out[name, situation, way] = {"fill": fill, "side": side, "px": raw, "rests": rests, "level": level, "row": e[:, 0],
                                             "born": s["born"][e[:, 0]], "start": s["start"][e[:, 0]], "goal": goal}
    return out


# ------------------------------------------------------------------ trades

@njit(cache=True)
def _reach(x, top, first, bound, up, width):
    """First row >= ``first`` where ``x`` passes ``bound`` (``up``: strictly above; else at or below); len(x): never."""
    n = len(x)
    out = np.full(len(first), n)
    for k in range(len(first)):
        b, j = bound[k], first[k]
        if b != b:
            continue
        while j < n:
            if j % width == 0 and j + width <= n and (top[j // width] <= b if up else top[j // width] > b):
                j += width
                continue
            if (x[j] > b) if up else (x[j] <= b):
                out[k] = j
                break
            j += 1
    return out


@njit(cache=True)
def _worst(x, low, a, b, width):
    """min of x[a..b] for each pair."""
    out = np.empty(len(a))
    for k in range(len(a)):
        v, j = np.inf, a[k]
        while j <= b[k]:
            if j % width == 0 and j + width - 1 <= b[k]:
                v = min(v, low[j // width])
                j += width
            else:
                v = min(v, x[j])
                j += 1
        out[k] = v
    return out


class Market:
    """The minutes and their mirror image: a short is a long of the negative prices.

    ``configs`` are the exits compared; ``beside`` those shown on the same signals (another module may bring others)."""
    configs, default, label = CONFIGS, DEFAULT, staticmethod(config_name)
    beside = tuple(CONFIGS.index((.0115, d, hold)) for d, hold in itertools.product(STOPS, HOLDS))

    def __init__(self, m):
        self.m, n = m, len(m["t"]) // WIDTH
        block = lambda x, f: f(x[:n * WIDTH].reshape(n, WIDTH), axis=1)                                  # noqa: E731
        self.up = {1: m["h"], -1: -m["l"]}                      # in favour of the side
        self.dn = {1: m["l"], -1: -m["h"]}
        self.upb = {s: block(v, np.max) for s, v in self.up.items()}
        self.dnb = {s: block(v, np.min) for s, v in self.dn.items()}
        f = np.nan_to_num(m["funding"])
        self.funding = np.cumsum(f * m["o"])                     # paid by one coin held long, up to and with row j
        self.day = m["t"] // data.DAY
        self.days = np.arange(self.day[0], self.day[-1] + 1)
        self.last = np.searchsorted(self.day, self.days, side="right") - 1       # last row of each day

    def exits(self, q, configs=None):
        """(exit row, reason, exit price) arrays of (signals, configs). The stop is looked at first within a minute;
        a minute that opens beyond it fills at its open. A resting entry can lose, never win, in its own minute."""
        configs = self.configs if configs is None else configs
        m, n = self.m, len(self.m["t"])
        i, s, px = q["fill"], q["side"], q["px"]
        t = m["t"]
        hit, stop = {}, {}
        first = i + (1 if q["rests"] else 0)
        for goal in {c[0] for c in configs}:
            price = q["goal"] if goal == "NEXT" else px * (1 + s * goal)
            price = np.where(np.isfinite(price), price, px * (1 + s * .04)) if goal == "NEXT" else price
            row = np.full(len(i), n)
            for side in (1, -1):
                k = np.flatnonzero(s == side)
                row[k] = _reach(self.up[side], self.upb[side], first[k], price[k] * side, True, WIDTH)
            hit[goal] = row, price
        for d in {c[1] for c in configs}:
            if not d:
                stop[d] = np.full(len(i), n), np.full(len(i), np.nan)
                continue
            price = np.round(px * (1 - s * d), 1)
            row = np.full(len(i), n)
            for side in (1, -1):
                k = np.flatnonzero(s == side)
                row[k] = _reach(self.dn[side], self.dnb[side], i[k], price[k] * side, False, WIDTH)
            stop[d] = row, price
        rows, why, out = (np.empty((len(i), len(configs)), d) for d in ("i4", "i1", "f8"))
        for c, (goal, d, hold) in enumerate(configs):
            (a, tp), (b, sl) = hit[goal], stop[d]
            end = np.searchsorted(t, t[i] + hold * data.MIN) - 1 if hold else np.full(len(i), n - 1)
            j = np.minimum(np.minimum(a, b), end)
            lost, won = (b == j) & (b < n), (a == j) & (a < n) & (b != j)
            opened = m["o"][np.minimum(j, n - 1)]
            gap = lost & (j > i) & ((opened - sl) * s <= 0)
            price = np.where(won, tp, np.where(gap, opened, np.where(lost, sl, m["c"][j])))
            rows[:, c], out[:, c] = j, price
            why[:, c] = np.where(lost, engine.SL, np.where(won, engine.TP, np.where((j == n - 1) & (end >= n - 1), engine.GAP, engine.TIME)))
        return rows, why, out

    def result(self, q, j, why, out):
        """(gross, net, funding) as fractions of the entry notional."""
        i, s, px = q["fill"], q["side"], q["px"]
        gross = (out / px - 1) * s
        paid = s * (self.funding[j] - self.funding[i]) / px
        market = COST.taker + COST.slip_bps / 1e4
        fee = (COST.maker if q["rests"] else market) + np.where(why == engine.TP, COST.maker, market) * out / px
        return gross, gross - fee - paid, paid

    def daily(self, q, j, net):
        """Change of the value of all positions on each day, open ones at the day's last close, in entry notionals.
        The fees are counted on the day of the exit. The sum over all days is the sum of ``net``."""
        i, s, px = q["fill"], q["side"], q["px"]
        d0, d1 = self.day[i] - self.days[0], self.day[j] - self.days[0]
        n = len(self.days)
        w = s / px
        total = lambda d, x: np.bincount(d, x, n + 1)                                             # noqa: E731
        coins, value = total(d0, w) - total(d1, w), total(d0, s) - total(d1, s)       # held at the close of day d: d0 <= d < d1
        held, base = np.cumsum(coins)[:n], np.cumsum(value)[:n]
        close, paid = self.m["c"][self.last], self.funding[self.last]
        before = w * self.funding[i]
        funding = held * paid - np.cumsum(total(d0, before) - total(d1, before))[:n]
        unrealised = held * close - base - funding
        done = np.bincount(d1, net, n)
        return done + np.diff(np.r_[0.0, unrealised])


def usual(market, step=10):
    """Mean net result of entries at ANY minute (every tenth), by month, side and configuration, market entries."""
    m, configs = market.m, market.configs
    i = np.arange(1440, len(m["t"]) - 1, step)
    i = i[engine.unbroken(m["t"], i)]
    month = m["t"][i].astype("datetime64[ms]").astype("datetime64[M]").astype("i8")
    first = month[0]
    plain = tuple(c for c in configs if c[0] != "NEXT")
    out = np.full((int(month[-1] - first) + 1, 2, len(configs)), np.nan)
    for side in (1, -1):
        q = {"fill": i, "side": np.full(len(i), side), "px": m["o"][i], "rests": False}
        j, why, price = market.exits(q, plain)
        for c, config in enumerate(plain):
            net = market.result(q, j[:, c], why[:, c], price[:, c])[1]
            total = np.bincount(month - first, net) / np.maximum(np.bincount(month - first), 1)
            out[:, (side < 0) * 1, configs.index(config)] = total
    # the next level is on average about 2.5 % away: it is compared with the 2 % target
    for c, (goal, d, hold) in enumerate(configs):
        if goal == "NEXT":
            out[:, :, c] = out[:, :, configs.index((.02, d, hold))]
    return first, out


# ------------------------------------------------------------------ the record of a strategy

def bps(x):
    return round(float(x) * 1e4, 2) if np.isfinite(x) else None


def interval(series, count, block=30, runs=1000):
    """Mean result per trade with its 95 % interval from blocks of 30 days of daily values."""
    if not count:
        return None, None
    lo, hi = stats.interval(series, block=block, runs=runs)
    k = len(series) / count
    return bps(lo * k), bps(hi * k)


def describe(market, q, k, cols, usual_net, lo=None, hi=None):
    """Of the trades ``k`` of the signals with (exit row, reason, net, worst, paid) in ``cols``."""
    j, why, gross, net, worst, paid = cols
    if not len(k):
        return {"trades": 0}
    m, i = market.m, q["fill"][k]
    t0, t1 = m["t"][i], m["t"][j]
    days = (t1 - t0) / data.DAY
    # positions held at once and the value of all of them, day by day
    steps = np.zeros(len(market.days) + 1)
    np.add.at(steps, market.day[i] - market.days[0], 1)
    np.add.at(steps, market.day[j] - market.days[0], -1)
    held = np.cumsum(steps)[:-1]
    order = np.argsort(np.r_[i, j + 1], kind="stable")
    busy = np.cumsum(np.r_[np.ones(len(i)), -np.ones(len(j))][order])
    sub = {"fill": i, "side": q["side"][k], "px": q["px"][k], "rests": q["rests"]}
    daily = market.daily(sub, j, net)
    curve = np.cumsum(daily)
    a, b = (0, len(daily)) if lo is None else np.searchsorted(market.days * data.DAY, (lo, hi))
    ci = interval(daily[a:b], len(k))
    edge = net - usual_net
    month = m["t"][i] // (30 * data.DAY)
    elo, ehi = stats.ratio_interval(month, edge, block=2)
    out = {"trades": len(k), "long_share": round(float((sub["side"] > 0).mean()), 3), "net_bps": bps(net.mean()), "net_ci": ci, "gross_bps": bps(gross.mean()),
           "median_net_bps": bps(np.median(net)), "win_rate": round(float((net > 0).mean()), 4), "target_rate": round(float((why == engine.TP).mean()), 4),
           "stop_rate": round(float((why == engine.SL).mean()), 4), "still_open": int((why == engine.GAP).sum()),
           "days_mean": round(float(days.mean()), 2), "days_95": round(float(np.quantile(days, .95)), 2), "days_max": round(float(days.max()), 1),
           "funding_bps": bps(paid.mean()), "worst_mean_pct": round(float(worst.mean()) * 100, 2), "worst_95_pct": round(float(np.quantile(worst, .05)) * 100, 2),
           "worst_pct": round(float(worst.min()) * 100, 2), "most_open": int(busy.max()), "mean_open": round(float(held.mean()), 1),
           "sum_trades": round(float(net.sum()), 3), "max_drawdown_trades": round(float((np.maximum.accumulate(np.r_[0, curve])[1:] - curve).max()), 3),
           "usual_bps": bps(usual_net.mean()), "edge_bps": bps(edge.mean()), "edge_ci": [bps(elo), bps(ehi)]}
    out["leverage"] = {}
    for x in LEVERAGE:
        dead = worst <= -(1 / x - MAINTENANCE)
        out["leverage"][x] = {"liquidated": round(float(dead.mean()), 4), "net_bps": bps(np.where(dead, -1 / x, net).mean())}
    year = 1970 + t0.astype("datetime64[ms]").astype("datetime64[Y]").astype(int)
    out["years"] = {int(y): {"trades": int((year == y).sum()), "net_bps": bps(net[year == y].mean())} for y in np.unique(year)}
    return out


def alone(i, j):
    """Of trades in order of entry the ones taken when only one may be open."""
    out, free = [], -1
    for k, (a, b) in enumerate(zip(i.tolist(), j.tolist())):
        if a > free:
            out.append(k)
            free = b
    return np.array(out, "i8")


def one(market, name, q, table, trials):
    """The record of a strategy, the kept trades {role: (signals, configuration)} and the row of every configuration."""
    first, normal = table
    m, n, configs = market.m, len(q["fill"]), market.configs
    j, why, price = market.exits(q)
    gross, net, paid = (np.empty((n, len(configs))) for _ in range(3))
    for c in range(len(configs)):
        gross[:, c], net[:, c], paid[:, c] = market.result(q, j[:, c], why[:, c], price[:, c])
    worst = np.empty((n, len(configs)))
    for side in (1, -1):
        k = np.flatnonzero(q["side"] == side)
        for c in range(len(configs)):
            low = _worst(market.dn[side], market.dnb[side], q["fill"][k], j[k, c].astype("i8"), WIDTH)
            floor = np.where(why[k, c] == engine.SL, price[k, c] * side, low)
            worst[k, c] = np.minimum(np.maximum(low, floor) / q["px"][k] - side, 0)
    entered = m["t"][q["fill"]]
    month = entered.astype("datetime64[ms]").astype("datetime64[M]").astype("i8") - first
    common = normal[month, (q["side"] < 0) * 1]                                    # (signals, configurations)
    daily = np.stack([market.daily(q, j[:, c], net[:, c]) for c in range(len(configs))])
    when = market.days * data.DAY
    sealed, end = evaluate.ms(evaluate.HOLDOUT), int(m["t"][-1]) + 1
    old = np.flatnonzero(entered < sealed)

    def cols(k, c):
        return j[k, c], why[k, c], gross[k, c], net[k, c], worst[k, c], paid[k, c]

    def best(until):
        a = np.searchsorted(when, until)                       # values up to the day before the period, open trades included
        if (entered < until).sum() < 50:
            return None
        d = daily[:, :a]
        sd = d.std(1)
        return int(np.argmax(np.where(sd > 0, d.mean(1) / np.where(sd > 0, sd, 1), -np.inf)))

    record = {"strategy": name, "signals": n, "signals_before_2026": len(old)}
    every = np.arange(n)
    c = market.default
    record["default"] = dict(describe(market, q, every, cols(every, c), common[:, c]), config=market.label(c))
    k = alone(q["fill"], j[:, c])
    record["default_one_at_a_time"] = describe(market, q, k, cols(k, c), common[k, c])
    record["same_signals"] = {}                                 # what the stop and the time limit change, nothing else
    for v in market.beside:
        x = describe(market, q, every, cols(every, v), common[:, v])
        record["same_signals"][market.label(v)] = {f: x[f] for f in ("net_bps", "net_ci", "win_rate", "worst_pct", "max_drawdown_trades", "most_open", "edge_bps")}
    kept, folds, parts, series = {"BASE": (every, c)}, [], [], []
    for lo, hi in evaluate.periods(end):
        v = best(lo)
        if v is None:
            continue
        k = np.flatnonzero((entered >= lo) & (entered < hi))
        folds.append({"from": str(np.datetime64(lo, "ms").astype("datetime64[D]")), "config": market.label(v), "trades": len(k), "net_bps": bps(net[k, v].mean()) if len(k) else None})
        parts.append((k, np.full(len(k), v)))
    if parts:
        k, v = (np.concatenate(x) for x in zip(*parts))
        # trades of the last folds may end in 2026 and are then valued at the end of 2025
        kept["WF"] = k, v
        x = tuple(a[k, v] for a in (j, why, gross, net, worst, paid))
        d = sum(market.daily({f: (g[k[v == u]] if isinstance(g, np.ndarray) else g) for f, g in q.items()}, j[k[v == u], u], net[k[v == u], u]) for u in np.unique(v))
        lo = evaluate.ms(folds[0]["from"])
        a, b = np.searchsorted(when, (lo, sealed))
        record["walk_forward"] = dict(describe(market, q, k, x, common[k, v], lo, sealed), folds=folds, dsr=round(stats.deflated_sharpe(d[a:b], trials), 4),
                                      valued_bps=bps(d[a:b].sum() / max(len(k), 1)))
        b = np.searchsorted(when, sealed)
        record["spa_p"] = round(stats.spa(daily[:, :b], runs=500, block=30), 4)
        v = best(sealed)
        k = np.flatnonzero(entered >= sealed)
        kept["2026"] = k, v
        record["holdout"] = dict(describe(market, q, k, cols(k, v), common[k, v], sealed, end), config=market.label(v))
    record["verdict"] = judge(record)
    b = np.searchsorted(when, sealed)
    rows = [{"config": market.label(v), "trades": len(old), "net_bps": bps(daily[v, :b].sum() / max(len(old), 1)), "win_rate": round(float((net[old, v] > 0).mean()), 4) if len(old) else None,
             "t": round(float(daily[v, :b].mean() / daily[v, :b].std() * math.sqrt(b)), 3) if daily[v, :b].std() > 0 else None,
             "worst_pct": round(float(worst[old, v].min()) * 100, 2) if len(old) else None, "edge_bps": bps((net[old, v] - common[old, v]).mean()) if len(old) else None,
             "sealed_bps": bps(daily[v, b:].sum() / max(n - len(old), 1))} for v in range(len(configs))]
    # one trade per signal of a role: exits, results
    save = {}
    for role, (k, v) in kept.items():
        v = np.broadcast_to(v, len(k))
        save[role] = np.column_stack([k, v] + [a[k, v] for a in (j, why, price, gross, net, paid, worst)])
    return record, save, rows


def judge(rec):
    x = rec.get("walk_forward")
    if not x or x["trades"] < 100 or x["net_ci"][0] is None:
        return stats.VERDICTS[2]
    if x["net_ci"][1] < 0:
        return stats.VERDICTS[1]
    h = rec["holdout"]
    good = x["net_ci"][0] > 0 and x["dsr"] >= .95 and rec["spa_p"] <= .05 and (x["edge_ci"][0] or -1) > 0 and h.get("trades") and (h["net_bps"] or -1) > 0
    return stats.VERDICTS[0] if good else stats.VERDICTS[3]


# ------------------------------------------------------------------ a second reading of the stored trades

CHECKS = ("known_before_fill", "fill_price", "level_not_changed", "exit_matches_prices", "result_adds_up")


def verify(m, q, trades, sample=250, seed=0):
    """(trades, checks) for a sample, by slices of the raw minutes; shares no code with the simulation."""
    pick = np.random.default_rng(seed).permutation(len(trades))[:sample]
    out = []
    for k, v, j, why, price, gross, net, paid, worst in trades[pick]:
        k, j, (goal, d, hold) = int(k), int(j), CONFIGS[int(v)]
        i, s, px = int(q["fill"][k]), int(q["side"][k]), float(q["px"][k])
        good = [q["start"][k] <= i and m["t"][i] - m["t"][i - 1] == 60_000 and q["born"][k] < m["t"][i]]
        # a price that jumped over the order fills it at the order's own price here: never better than the market gave
        good.append((m["l"][i] <= px if s > 0 else m["h"][i] >= px) if q["rests"] else px == m["o"][i])
        good.append(px == q["level"][k] or not q["rests"] or abs(abs(px / q["level"][k] - 1) - DEEP) < 1e-9)
        tp = (q["goal"][k] if np.isfinite(q["goal"][k]) else px * (1 + s * .04)) if goal == "NEXT" else px * (1 + s * goal)
        sl = px * (1 - s * d) if d else None
        if d:                                                        # on the price grid of 0.1; a tie may go either way
            sl = min((math.floor(sl * 10) / 10, math.ceil(sl * 10) / 10), key=lambda x: (abs(x - sl) > .0501, abs(x - price)))
        hi, lo = m["h"][i:j + 1], m["l"][i:j + 1]
        won = (hi > tp) if s > 0 else (lo < tp)
        lost = np.zeros(len(won), bool) if sl is None else (lo <= sl) if s > 0 else (hi >= sl)
        if q["rests"]:
            won[0] = False
        if why == engine.TP:
            fine = won[-1] and not won[:-1].any() and not lost.any() and abs(price / tp - 1) < 1e-9
        elif why == engine.SL:
            fine = lost[-1] and not lost[:-1].any() and not won[:-1].any() and (price == sl or price == m["o"][j] and (price - sl) * s <= 0)
        else:
            fine = not won.any() and not lost.any() and price == m["c"][j] and (j == len(m["t"]) - 1 or hold and m["t"][j] < m["t"][i] + hold * 60_000 <= m["t"][j + 1])
        good.append(bool(fine))
        f = m["funding"][i + 1:j + 1]
        ok = np.isfinite(f)
        owed = s * float((f[ok] * m["o"][i + 1:j + 1][ok]).sum()) / px
        fee = (.0002 if q["rests"] else .00075) + (.0002 if why == engine.TP else .00075) * price / px
        good.append(abs(paid - owed) < 1e-7 and abs((price / px - 1) * s - fee - owed - net) < 1e-7)
        out.append(good)
    return pick, np.array(out, bool).reshape(-1, len(CHECKS))


# ------------------------------------------------------------------ run

def title(source, situation, way):
    return f"LS_{source}_{situation}_{way}"


def _start(directory):
    global MARKET, SIGNALS, TABLE
    m = data.load(directory)
    MARKET, SIGNALS = Market(m), signals(m, sources(m, rc.load(directory)[1]))
    with np.load(Path(directory) / "situations-usual.npz") as z:
        TABLE = int(z["first"]), z["table"]


def _job(job):
    key, trials = job
    q = SIGNALS[key]
    record, save, rows = one(MARKET, title(*key), q, TABLE, trials)
    bad = {}
    for role, x in save.items():
        ok = verify(MARKET.m, q, x)[1]
        for c, count in zip(CHECKS, (~ok).sum(0)):
            if count:
                bad[f"{role}:{c}"] = int(count)
    record["failed_checks"], record["checked"] = bad, int(sum(min(250, len(x)) for x in save.values()))
    return key, record, save, rows


def assess(directory, workers=3):
    from concurrent.futures import ProcessPoolExecutor
    sys.stdout.reconfigure(encoding="utf-8")
    m = data.load(directory)
    market = Market(m)
    sig = signals(m, sources(m, rc.load(directory)[1]))
    first, table = usual(market)
    np.savez(Path(directory) / "situations-usual.npz", first=first, table=table)
    keys = [k for k, q in sig.items() if len(q["fill"]) >= 100]
    trials = evaluate.TRIALS + len(keys) * len(CONFIGS)
    print(len(keys), "strategies,", len(keys) * len(CONFIGS), "configurations,", sum(len(sig[k]["fill"]) for k in keys), "signals", flush=True)
    del market, sig
    records, configs, trades = [], {}, {}
    with ProcessPoolExecutor(workers, initializer=_start, initargs=(directory,)) as pool:
        for key, record, save, rows in pool.map(_job, [(k, trials) for k in keys]):
            records.append(record)
            configs[record["strategy"]] = rows
            trades.update({f"{record['strategy']}|{role}": x for role, x in save.items()})
            d, w, h = record["default"], record.get("walk_forward") or {}, record.get("holdout") or {}
            print(f"{record['strategy']:<30}{d['trades']:>7} n{d['net_bps']} win{d['win_rate']} worst{d['worst_pct']} edge{d['edge_bps']}{d['edge_ci']} | wf n{w.get('valued_bps')}"
                  f" {w.get('net_ci')} dsr{w.get('dsr')} edge{w.get('edge_bps')} | 2026 n{h.get('net_bps')} | {record['verdict']} {record['failed_checks'] or ''}", flush=True)
    np.savez_compressed(Path(directory) / "situations-trades.npz", **trades)
    out = {"records": records, "configs": configs, "checked": sum(r["checked"] for r in records), "minutes_until": int(m["t"][-1])}
    (Path(directory) / "audit-situations.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


def check(directory, sample=400):
    """Reads stored trades again with ``verify`` and writes the counts into the record."""
    m, file = data.load(directory), Path(directory) / "audit-situations.json"
    sig = signals(m, sources(m, rc.load(directory)[1]))
    out, total, bad = json.loads(file.read_text(encoding="utf-8")), 0, {}
    by_name = {title(*k): q for k, q in sig.items()}
    with np.load(Path(directory) / "situations-trades.npz") as z:
        for rec in out["records"]:
            rec["checked"], rec["failed_checks"] = 0, {}
            for role in ("BASE", "WF", "2026"):
                if f"{rec['strategy']}|{role}" not in z.files:
                    continue
                ok = verify(m, by_name[rec["strategy"]], z[f"{rec['strategy']}|{role}"], sample, seed=7)[1]
                rec["checked"] += len(ok)
                for c, count in zip(CHECKS, (~ok).sum(0)):
                    if count:
                        rec["failed_checks"][f"{role}:{c}"] = int(count)
                        bad[c] = bad.get(c, 0) + int(count)
            total += rec["checked"]
    out["checked"], out["failed_checks"] = total, bad
    file.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(total, "trades read again; failed:", bad or "none")


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4) or sys.argv[1] not in ("assess", "check"):
        raise SystemExit(__doc__)
    {"assess": assess, "check": check}[sys.argv[1]](sys.argv[2], *map(int, sys.argv[3:]))
