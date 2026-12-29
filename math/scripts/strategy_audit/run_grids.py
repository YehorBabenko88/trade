"""Grids and averaging baskets over the minute history: many settings, open losses always counted.

    python -m strategy_audit.run_grids assess <directory> [processes]     (audit-grids.json, grids-trades.npz)

* ``GRID_<side>_<end>_<start>``: ``n`` resting orders one step apart below the anchor (above it for shorts); each fill
  is closed one step back. Without a position the anchor follows the price. ``N`` runs a long and a short grid at once.
  When the price leaves the last order: ``WAIT`` keeps everything, ``STOP`` closes everything one step further and
  starts again, ``SHIFT`` sells the worst order and moves the grid one step.
* ``DCA_<side>_<end>_<start>``: a market entry, then ``n - 1`` further orders, closed TOGETHER at the average price plus
  a target. ``HOLD`` waits without a stop; ``STOP`` closes one spacing beyond the last order. ``M`` goes with the 7 day
  trend, ``C`` against a 2 % move of the last day.
* Settings: step (0.25-4 %, or a quarter of the day's volatility), number of orders, size of the next order (x1, x1.5,
  x2: martingale), spacing growth, target.
* A grid starts always (``ALL``), in calm or middling volatility (``CALM``), with the 7 day trend not against it
  (``TREND``), without a trend (``FLAT``), or with an untouched daily / weekly level or daily POC at most 1 % behind
  the first order's side (``LEVEL``). Running positions are never cut by the start rule.

Money: all orders of a setting together are 1 (one unit of full exposure), whatever their number and growth. Limit
orders fill when a minute trades THROUGH them and pay the maker fee, market orders pay taker fee and slippage; funding
at every settlement. If one minute reaches both the next order and a target, only the order counts; nothing opened in a
minute is closed at a profit in it. The value of the account is taken at every day's close AND at the worst price of
every minute: drawdown, and whether a margin of 1, 1/2, 1/3, 1/5, 1/10 of the full exposure survives.

A grid earns small sums often and loses rarely and much, so closed trades say nothing: everything is judged on daily
VALUES. ``alpha`` is what is left after the same average exposure to the price itself. Settings are chosen on past
daily values only, half year by half year; 2026 is sealed. Written before any result was looked at.
"""
from __future__ import annotations

import itertools
import json
import math
import sys
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, run_untouched as ut, stats
from .engine import njit

STRATEGY = ("grid_baskets", "1.0")
MAKER, MARKET = engine.COSTS.maker, engine.COSTS.taker + engine.COSTS.slip_bps / 1e4
STARTS = ("ALL", "CALM", "TREND", "FLAT", "LEVEL")
ENDS = ("WAIT", "STOP", "SHIFT")
STEPS = (.0025, .005, .01, .02, "V")                 # "V": a quarter of the last day's volatility
ORDERS, GROWTH = (5, 10, 20), (1.0, 1.5)
DCA_SIDES, DCA_ENDS, DCA_STARTS = ("L", "S", "M", "C"), ("HOLD", "STOP"), ("ALL", "CALM")
DCA = tuple(itertools.product((.005, .01, .02, .04), (4, 8), (1.0, 1.5, 2.0), (1.0, 1.5), (.005, .0115, .02)))
MARGINS = (1, 2, 3, 5, 10)
MAINTENANCE = .005


def grid_settings(end):
    return tuple(itertools.product(STEPS, ORDERS, GROWTH if end != "SHIFT" else (1.0,)))


def name_of(kind, setting):
    if kind == "GRID":
        step, n, growth = setting
        return f"s{step if step == 'V' else f'{step * 100:g}'}/n{n}/x{growth:g}"
    step, n, growth, spread, goal = setting
    return f"s{step * 100:g}/n{n}/x{growth:g}/d{spread:g}/tp{goal * 100:g}"


# ------------------------------------------------------------------ one account over the whole history

@njit(cache=True)
def _grid(o, h, l, c, fund, day, begin, vol, s, step, n, growth, end, record):
    """end: 0 WAIT, 1 STOP, 2 SHIFT. Returns daily value, daily worst value, exposure at the close, trades."""
    days = day[-1] + 1
    value, worst, held = np.zeros(days), np.full(days, np.inf), np.zeros(days)
    size = np.array([growth ** k for k in range(n)])
    size /= size.sum()
    coin, at, price = np.zeros(n + 1), np.zeros(n + 1, np.int64), np.zeros(n + 1)
    trades, count = np.empty((1024 if record else 1, 8)), 0
    cash, m, on = 0.0, 0, False                      # m: orders filled; always the first m
    A = d = 0.0
    q = basis = 0.0                                  # coins held, and their cost
    for j in range(len(c)):
        if q and fund[j] == fund[j]:
            cash -= s * fund[j] * o[j] * q
        if on:
            filled = False
            adverse, good = (l[j], h[j]) if s > 0 else (h[j], l[j])
            while m < n and (A - s * d * (m + 1) - adverse) * s > 0:
                p = A - s * d * (m + 1)
                m += 1
                coin[m], at[m], price[m] = size[m - 1] / p, j, p
                q += coin[m]
                basis += size[m - 1]
                cash -= MAKER * size[m - 1]
                filled = True
            stop = A - s * d * (n + 1)
            if end == 1 and m == n and (adverse - stop) * s <= 0:
                out = stop if (o[j] - stop) * s > 0 or at[m] == j else o[j]
                # the worst value of the minute is the stop itself
                worst[day[j]] = min(worst[day[j]], cash + s * (out * q - basis))
                for k in range(1, m + 1):
                    cash += s * (out - price[k]) * coin[k] - MARKET * out * coin[k]
                    if record:
                        if count == len(trades):
                            trades = np.concatenate((trades, np.empty_like(trades)))
                        trades[count] = np.array([at[k], j, price[k], out, coin[k] * price[k], k, A, 2], np.float64)
                        count += 1
                m, on, q, basis = 0, False, 0.0, 0.0
            elif end == 2 and m == n:
                while (A - s * d * (n + 1) - adverse) * s > 0:
                    out = A - s * d * (n + 1)
                    cash += s * (out - price[1]) * coin[1] - MARKET * out * coin[1] - MAKER * size[0]
                    q -= coin[1]
                    basis -= coin[1] * price[1]
                    if record:
                        if count == len(trades):
                            trades = np.concatenate((trades, np.empty_like(trades)))
                        trades[count] = np.array([at[1], j, price[1], out, coin[1] * price[1], 1, A, 2], np.float64)
                        count += 1
                    for k in range(1, n):
                        coin[k], at[k], price[k] = coin[k + 1], at[k + 1], price[k + 1]
                    coin[n], at[n], price[n] = size[0] / out, j, out
                    q += coin[n]
                    basis += size[0]
                    A -= s * d
                    filled = True
            if q:
                worst[day[j]] = min(worst[day[j]], cash + s * (adverse * q - basis))
            if on and not filled:
                while m > 0 and (good - (A - s * d * (m - 1))) * s > 0:
                    out = A - s * d * (m - 1)
                    cash += s * (out - price[m]) * coin[m] - MAKER * out * coin[m]
                    q -= coin[m]
                    basis -= coin[m] * price[m]
                    if record:
                        if count == len(trades):
                            trades = np.concatenate((trades, np.empty_like(trades)))
                        trades[count] = np.array([at[m], j, price[m], out, coin[m] * price[m], m, A, 1], np.float64)
                        count += 1
                    m -= 1
        if m == 0:
            q = basis = 0.0
            on = on and begin[j]                     # without a position the start rule holds for the orders too
            if begin[j] and (not on or (c[j] - A) * s > d):
                width = step if step > 0 else min(max(.25 * vol[j], .002), .04)
                if width == width:
                    A, d, on = c[j], c[j] * width, True
        x = day[j]
        value[x] = cash + s * (c[j] * q - basis)
        held[x] = s * c[j] * q
        worst[x] = min(worst[x], value[x])
    if record:
        for k in range(1, m + 1):
            if count == len(trades):
                trades = np.concatenate((trades, np.empty_like(trades)))
            trades[count] = np.array([at[k], len(c) - 1, price[k], c[-1], coin[k] * price[k], k, A, 4], np.float64)
            count += 1
    return value, worst, held, trades[:count]


@njit(cache=True)
def _basket(o, h, l, c, fund, day, side, step, n, growth, spread, goal, end, record):
    """``side``: the side a basket would open with after each minute (0: none). end: 0 HOLD, 1 STOP."""
    days = day[-1] + 1
    value, worst, held = np.zeros(days), np.full(days, np.inf), np.zeros(days)
    size = np.array([growth ** k for k in range(n)])
    size /= size.sum()
    away = np.zeros(n + 1)
    for k in range(1, n + 1):
        away[k] = away[k - 1] + step * spread ** (k - 1)
    trades, count = np.empty((1024 if record else 1, 8)), 0
    at, price = np.zeros(n, np.int64), np.zeros(n)
    cash, m, s, P, q, basis = 0.0, 0, 0, 0.0, 0.0, 0.0
    for j in range(1, len(c)):
        if m and fund[j] == fund[j]:
            cash -= s * fund[j] * o[j] * q
        filled = False
        if m == 0 and side[j - 1] != 0:
            s, P, m, filled = side[j - 1], o[j], 1, True
            at[0], price[0], q, basis = j, P, size[0] / P, size[0]
            cash -= MARKET * size[0]
        if m:
            adverse, good = (l[j], h[j]) if s > 0 else (h[j], l[j])
            while m < n and (P * (1 - s * away[m]) - adverse) * s > 0:
                p = P * (1 - s * away[m])
                at[m], price[m] = j, p
                q += size[m] / p
                basis += size[m]
                cash -= MAKER * size[m]
                m += 1
                filled = True
            out, why = 0.0, 0
            stop = P * (1 - s * away[n])
            target = basis / q * (1 + s * goal)
            if end == 1 and m == n and (adverse - stop) * s <= 0:
                out, why = (stop if (o[j] - stop) * s > 0 or at[m - 1] == j else o[j]), 2
                worst[day[j]] = min(worst[day[j]], cash + s * (out * q - basis))
            else:
                worst[day[j]] = min(worst[day[j]], cash + s * (adverse * q - basis))
                if not filled and (good - target) * s > 0:
                    out, why = target, 1
            if why:
                cash += s * (out * q - basis) - (MAKER if why == 1 else MARKET) * out * q
                if record:
                    for k in range(m):
                        if count == len(trades):
                            trades = np.concatenate((trades, np.empty_like(trades)))
                        trades[count] = np.array([at[k], j, price[k], out, s * size[k], k + 1, P, why], np.float64)
                        count += 1
                m, q, basis = 0, 0.0, 0.0
        x = day[j]
        value[x] = cash + s * (c[j] * q - basis)
        held[x] = s * c[j] * q
        worst[x] = min(worst[x], value[x])
    if record:
        for k in range(m):
            if count == len(trades):
                trades = np.concatenate((trades, np.empty_like(trades)))
            trades[count] = np.array([at[k], len(c) - 1, price[k], c[-1], s * size[k], k + 1, P, 4], np.float64)
            count += 1
    return value, worst, held, trades[:count]


@njit(cache=True)
def _behind(c, price, start, touched, most, s, out):
    """Marks minutes whose close has an untouched level at most ``most`` behind it (below for longs)."""
    for q in range(len(price)):
        for j in range(start[q], min(touched[q], len(c))):
            x = (c[j] / price[q] - 1) * s
            if 0 < x <= most:
                out[j] = True


class Market:
    def __init__(self, m, sets=None):
        """``sets``: untouched levels {name: price, start} for the LEVEL rule."""
        self.m = m
        n = len(m["t"])
        day = m["t"] // data.DAY
        self.days = np.arange(day[0], day[-1] + 1)
        self.day = (day - day[0]).astype("i8")
        r = np.r_[0.0, np.diff(np.log(m["c"]))]
        r2 = np.cumsum(np.r_[0.0, r * r])
        i = np.arange(1, n + 1)
        self.vol = np.where(i > 1440, np.sqrt(np.maximum(r2[i] - r2[np.maximum(i - 1440, 0)], 0)), np.nan)
        vol, trend = stats.regimes(m)
        warm = i > 30 * 1440
        self.back = np.where(i > 1440, m["c"] / m["c"][np.maximum(i - 1 - 1440, 0)] - 1, 0)
        self.trend = np.where(warm, trend, 0).astype("i8")
        self.begin = {}
        for s in (1, -1):
            level = np.zeros(n, bool)
            for x in (sets or {}).values():
                _behind(m["c"], x["price"], x["start"], ut.first_touch(m, x["price"], x["start"]), .01, s, level)
            self.begin[s] = {"ALL": np.ones(n, bool), "CALM": warm & (vol < 2), "TREND": warm & (trend * s >= 0), "FLAT": warm & (trend == 0), "LEVEL": level}
        last = np.searchsorted(self.day, np.arange(len(self.days)), side="right") - 1
        close = m["c"][last]
        self.price = np.r_[0.0, close[1:] / close[:-1] - 1]

    def _bars(self):
        return tuple(self.m[k] for k in ("o", "h", "l", "c", "funding")) + (self.day,)

    def run(self, kind, side, end, start, setting, record=False):
        """(value, worst value, exposure) per day and the trades of one or two accounts."""
        if kind == "GRID":
            step, n, growth = setting
            parts = [_grid(*self._bars(), self.begin[s][start], self.vol, s, 0.0 if step == "V" else step, n, growth, ENDS.index(end), record)
                     for s in {"L": (1,), "S": (-1,), "N": (1, -1)}[side]]
        else:
            calm = self.begin[1]["CALM"] if start == "CALM" else np.ones(len(self.day), bool)
            want = {"L": 1, "S": -1, "M": self.trend, "C": np.where(np.abs(self.back) >= .02, -np.sign(self.back), 0)}[side]
            step, n, growth, spread, goal = setting
            parts = [_basket(*self._bars(), np.where(calm, want, 0).astype("i8"), step, n, growth, spread, goal, DCA_ENDS.index(end), record)]
        k = len(parts)
        value, worst, held = (sum(np.where(np.isfinite(p[x]), p[x], 0) for p in parts) / k for x in range(3))
        trades = []
        for p, s in zip(parts, (1, -1) if side == "N" else (1,)):
            t = p[3]
            way = np.sign(t[:, 4]) if kind == "DCA" else np.full(len(t), {"L": 1, "S": -1}.get(side, s), "f8")
            t[:, 4] = np.abs(t[:, 4])
            trades.append(np.column_stack([t, way]))
        return value, worst, held, np.concatenate(trades)


# ------------------------------------------------------------------ the record

def strategies():
    """{name: (kind, side, end, start, settings)}."""
    out = {}
    for side, end, start in itertools.product("LSN", ENDS, STARTS):
        out[f"GRID_{side}_{end}_{start}"] = "GRID", side, end, start, grid_settings(end)
    for side, end, start in itertools.product(DCA_SIDES, DCA_ENDS, DCA_STARTS):
        out[f"DCA_{side}_{end}_{start}"] = "DCA", side, end, start, DCA
    return out


def default(kind, settings):
    """Fixed beforehand: 1 % steps, ten equal orders; baskets of 8 with x1.5 and a target of 1 % net."""
    return settings.index((.01, 10, 1.0) if kind == "GRID" else (.01, 8, 1.5, 1.0, .0115))


def measure(market, value, worst, held, a, b):
    """Of the days [a, b): results in per cent of the full exposure."""
    d = np.diff(np.r_[0.0, value])[a:b]
    base = value[a - 1] if a else 0.0
    curve, low = value[a:b] - base, worst[a:b] - base
    top = np.maximum.accumulate(np.r_[0.0, curve])[:-1]
    move = market.price[a:b]
    before = np.r_[0.0, held][a:b]
    share = before.mean()
    alpha = d - share * move
    lo, hi = stats.interval(d, block=30, runs=500)
    alo, ahi = stats.interval(alpha, block=30, runs=500)
    year = 36500
    out = {"days": b - a, "year_pct": round(d.mean() * year, 2), "year_ci": [round(lo * year, 2), round(hi * year, 2)], "drawdown_pct": round(float((top - low).max()) * 100, 2),
           "worst_day_pct": round(float(d.min()) * 100, 2), "days_up": round(float((d > 0).mean()), 3), "exposure": round(float(np.abs(before).mean()), 3),
           "alpha_pct": round(alpha.mean() * year, 2), "alpha_ci": [round(alo * year, 2), round(ahi * year, 2)], "sharpe": round(stats.sharpe(d) * math.sqrt(365), 2)}
    out["margin"] = {}
    for x in MARGINS:
        dead = np.flatnonzero(1 / x + low <= MAINTENANCE)
        out["margin"][x] = {"liquidated_after_days": int(dead[0]) if len(dead) else None, "year_pct_on_margin": round(d.mean() * year * x, 1) if not len(dead) else None}
    return out


def one(market, name, spec, trials):
    kind, side, end, start, settings = spec
    runs = [market.run(kind, side, end, start, x)[:3] for x in settings]
    value, worst, held = (np.stack([r[k] for r in runs]) for k in range(3))
    daily = np.diff(np.concatenate([np.zeros((len(value), 1)), value], 1), axis=1)
    when = market.days * data.DAY
    sealed = int(np.searchsorted(when, evaluate.ms(evaluate.HOLDOUT)))
    n = len(when)
    names = [name_of(kind, x) for x in settings]

    def best(a):
        d = daily[:, :a]
        sd = d.std(1)
        return int(np.argmax(np.where(sd > 0, d.mean(1) / np.where(sd > 0, sd, 1), -np.inf)))
    base = default(kind, settings)
    record = {"strategy": name, "default": dict(measure(market, value[base], worst[base], held[base], 0, sealed), setting=names[base])}
    folds, days, lows, exposure = [], [], [], []
    for lo, hi in evaluate.periods(int(when[-1]) + data.DAY):
        a, b = np.searchsorted(when, (lo, hi))
        v = best(a)
        folds.append({"from": str(np.datetime64(lo, "ms").astype("datetime64[D]")), "setting": names[v], "pct": round(float(daily[v, a:b].sum()) * 100, 2)})
        days.append(daily[v, a:b])
        lows.append(worst[v, a:b] - value[v, a:b])
        exposure.append(np.r_[0.0, held[v]][a + 1:b + 1])
    first = sealed - sum(map(len, days))
    d = np.concatenate(days)
    curve = np.r_[np.zeros(first), np.cumsum(d)]
    record["walk_forward"] = dict(measure(market, curve, curve + np.r_[np.zeros(first), np.concatenate(lows)], np.r_[np.zeros(first), np.concatenate(exposure)], first, sealed),
                                  folds=folds, dsr=round(stats.deflated_sharpe(d, trials), 4))
    record["spa_p"] = round(stats.spa(daily[:, :sealed], runs=300, block=30), 4)
    v = best(sealed)
    record["holdout"] = dict(measure(market, value[v], worst[v], held[v], sealed, n), setting=names[v])
    w, x = record["walk_forward"], record["holdout"]
    record["verdict"] = (stats.VERDICTS[1] if w["year_ci"][1] < 0 else stats.VERDICTS[0] if w["year_ci"][0] > 0 and w["alpha_ci"][0] > 0 and w["dsr"] >= .95
                         and record["spa_p"] <= .05 and x["year_pct"] > 0 else stats.VERDICTS[3])
    rows = []
    for k, label in enumerate(names):
        whole, last = measure_short(value[k], worst[k], 0, sealed), measure_short(value[k], worst[k], sealed, n)
        rows.append({"config": label, **whole, "sealed_pct": last["year_pct"], "sealed_drawdown_pct": last["drawdown_pct"]})
    keep = {}
    for role, k in (("BASE", base), ("BEST", v)):
        keep[role] = k, market.run(kind, side, end, start, settings[k], True)[3]
        t = keep[role][1]
        record["trades_" + role.lower()] = {"trades": len(t), "win_rate": round(float((t[:, 7] == 1).mean()), 4) if len(t) else None}
    return record, rows, keep


def measure_short(value, worst, a, b):
    base = value[a - 1] if a else 0.0
    curve, low = value[a:b] - base, worst[a:b] - base
    d = np.diff(np.r_[0.0, curve])
    top = np.maximum.accumulate(np.r_[0.0, curve])[:-1]
    return {"year_pct": round(float(d.mean()) * 36500, 2), "drawdown_pct": round(float((top - low).max()) * 100, 2),
            "sharpe": round(stats.sharpe(d) * math.sqrt(365), 2)}


def _start(directory):
    global MARKET_
    m = data.load(directory)
    MARKET_ = Market(m, levels_of(m, directory))


def levels_of(m, directory):
    from . import run_clusters as rc
    sets = ut.targets(m, rc.load(directory)[1])
    return {k: sets[k] for k in ("LVL_1D", "LVL_1W", "POC_1D")}


def _job(job):
    name, spec, trials = job
    return (name, *one(MARKET_, name, spec, trials))


def assess(directory, workers=2):
    from concurrent.futures import ProcessPoolExecutor
    sys.stdout.reconfigure(encoding="utf-8")
    todo = strategies()
    count = sum(len(s[4]) for s in todo.values())
    print(len(todo), "strategies,", count, "settings", flush=True)
    records, configs, trades = [], {}, {}
    with ProcessPoolExecutor(workers, initializer=_start, initargs=(directory,)) as pool:
        for name, record, rows, keep in pool.map(_job, [(k, s, evaluate.TRIALS + count) for k, s in todo.items()]):
            records.append(record)
            configs[name] = rows
            for role, (k, t) in keep.items():
                trades[f"{name}|{role}|{rows[k]['config']}"] = t
            d, w, h = record["default"], record["walk_forward"], record["holdout"]
            print(f"{name:<22} base {d['year_pct']}%/y dd{d['drawdown_pct']} | wf {w['year_pct']}%/y {w['year_ci']} dd{w['drawdown_pct']} alpha{w['alpha_pct']}{w['alpha_ci']}"
                  f" dsr{w['dsr']} spa{record['spa_p']} | 2026 {h['year_pct']}%/y dd{h['drawdown_pct']} {h['setting']} | {record['verdict']}", flush=True)
    np.savez_compressed(Path(directory) / "grids-trades.npz", **trades)
    (Path(directory) / "audit-grids.json").write_text(json.dumps({"records": records, "configs": configs}, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4) or sys.argv[1] != "assess":
        raise SystemExit(__doc__)
    assess(sys.argv[2], *map(int, sys.argv[3:]))
