"""All strategies at once, and at every moment the one that suits the market now: by regime, place of the price, flow, crowd, news, economy.

    python -m strategy_audit.conductor offers <directory>      (conductor-offers.npz: every entry of every method with its surroundings)
    python -m strategy_audit.conductor choose <directory>      (conductor-choice.npz, audit-conductor.json: the rules)
    python -m strategy_audit.conductor teach <directory>       (conductor-model.npz: forecasts of gradient boosting, with and without news)
    python -m strategy_audit.conductor publish <directory>     (POSTGRES_DSN; ``conductor 1.0``)

Everything below was written before any result was looked at.

OFFERS. The methods of every journal (``winners_losers.trades_of``: one entry of a method in a minute and direction once). Left out, because they know
more than was known then: the settings of grids that were the best of all years (``_BEST``), and hypotheses of the engine before 2024, the years they were found in.
One account: a trade is taken only when a place is free, and a place is free only after the minute in which its trade ended.
KNOWN PAST. At every offer the conductor knows how the trades of each method went, in the same surroundings as now. A trade is known once the longest
time the method ever holds has passed since its entry (30 days at most), however early it ended: otherwise winners would be known before losers.
SURROUNDINGS (``CONTEXTS``), each cut by bounds written here, signed to the trade:
    VOL volatility of the day    TREND move of the day    REGIME both    PLACE nearest thing to the price: an untouched level in front or behind, an untouched
    POC in front or behind, the mean price of the day, nothing    REGIME_PLACE both    FLOW delta of 15 minutes and speed of the tape    SESSION    CROWD how many methods
    fired in this direction within half an hour less those against it    DERIV funding and open interest    NEWS, NEWS_REGIME ``news_methods``
    ECON the month of the economy (``economy``, line MACRO) for or against the trade (added on 2 January 2027, before the first run)
    NONE no surroundings: who has earned lately    ALL the sum of what each of them adds    RULES by hand (``allowed``): at a level methods of levels, at a
    POC those of POCs, in a trend those of trend, in a calm market those of return, on a fast tape those of the tape; among them who has earned lately
SCORE. Mean past net result of the method in these surroundings, drawn towards the method's own mean, which is drawn towards zero, each as if by ``K`` more
trades; older trades count half every ``HALF`` days. Less ``Z`` standard errors. The best score of the minute is taken when it is above ``BOUND``.
SETTINGS. HALF x K x Z x BOUND x SLOTS (one position, or three of a third) for every surrounding: ``settings()``. For each half year from July 2021 the
setting with the best t of weekly results over all time before (its trades over a week before) is used: ``COND_<SURROUNDING>`` among its own settings, ``COND_BEST``
among all, ``COND_CAREFUL`` the same but it stands aside for the half year when that t is below ``CARE``.
MODEL. Gradient boosting (``run_learning.teach``) on everything ``winners_losers`` knows, the past of the method in all surroundings, the economy, and the news:
``COND_MODEL``; ``COND_MODEL_NONEWS`` without the news, so that one sees what they are worth; a share ``TAUGHT`` of the trades, drawn by lot, teaches.
LUCK. ``COND_LUCK``: the same procedure as BEST where every method is judged by the past of another one; ``COND_RANDOM``: any offer when a place is free;
``COND_MODEL_LUCK``: taught on results moved along their time. 2026 is sealed: reported once, chooses nothing.
"""
from __future__ import annotations

import json
import math
import re
import sys
import time
from pathlib import Path

import numpy as np

from . import data, economy, evaluate, news_methods as nm, run_learning as L, stats, winners_losers as W
from .engine import njit
from .moving_report import bp

STRATEGY = ("conductor", "1.0")
SEALED, FOLDS, WEEK, HORIZON = L.SEALED, L.FOLDS, L.WEEK, L.HORIZON
HALVES, KS, ZS, BOUNDS, SLOTS = (30, 90, 180, 365), (50, 200), (0, 1, 2), (0, 5, 10, 20), (1, 3)
NEAR, CARE, LEAST, TAUGHT, MONTH = .15, 2.0, 100, .25, .75
FOUND_IN = {"math_hypotheses": evaluate.ms("2024-01-01")}
CONTEXTS = {"NONE": 1, "VOL": 3, "TREND": 3, "REGIME": 9, "PLACE": 6, "REGIME_PLACE": 54, "FLOW": 6, "SESSION": 5, "CROWD": 5, "DERIV": 6, "NEWS": 6, "NEWS_REGIME": 54, "ECON": 4}
POLICIES = (*CONTEXTS, "ALL", "RULES")
WORDS = {"VOL": ("тихо", "обычно", "бурно"), "TREND": ("день против сделки", "день без направления", "день по направлению сделки"),
         "PLACE": ("у нетронутого уровня впереди", "у нетронутого уровня позади", "у POC впереди", "у POC позади", "у средней цены дня", "вдали от уровней"),
         "FLOW": ("дельта против", "дельта ровная", "дельта за", "быстрая лента, дельта против", "быстрая лента, дельта ровная", "быстрая лента, дельта за"),
         "SESSION": ("Азия", "Европа", "США", "ночь", "выходные"), "CROWD": ("многие против", "больше против", "поровну", "больше за", "многие за"),
         "DERIV": ("фандинг платит сделке, ОИ падает", "фандинг платит сделке, ОИ растёт", "фандинг ровный, ОИ падает", "фандинг ровный, ОИ растёт", "сделка платит фандинг, ОИ падает", "сделка платит фандинг, ОИ растёт"),
         "NEWS": ("новости неизвестны", "новостей не больше обычного", "всплеск новостей о крипте, тон за сделку", "всплеск новостей о крипте, тон против", "всплеск новостей о крипте без тона", "всплеск мировых новостей"),
         "ECON": ("экономика неизвестна", "экономический фон против сделки", "экономический фон ровный", "экономический фон за сделку")}
GROUPS = {  # of methods, for RULES
    "LEVEL": r"^(LEV|UT_LVL|UR_LVL|SIT|SMC|DENS|TAPE)_|^KNOWN_(FIB|DAY|FRACTAL|FIGURE)|^PA_|^AUD_.*(LEVEL|STOP|SWEEP)", "POC": r"POC|VALUE|PROFILE|VWAP",
    "TREND": r"TREND|BREAK|MOMENT|DONCH|TURTLE|SUPER|IMPULSE|FOLLOW", "RETURN": r"^(GRID|VOL)_|REVERS|FADE|BOUNCE|RECLAIM|MEAN|RSI|BOLL|AGAINST|DIVERG|EXHAUST|CLIMAX",
    "TAPE": r"^(PRINTS|FLOW|FOOT|SCALP|DENS|TAPE)_"}


# ------------------------------------------------------------------ surroundings

def cut(x, *bounds):
    """0 .. len(bounds): in which piece a value lies; unknown counts as the middle one."""
    return np.where(np.isfinite(x), np.searchsorted(bounds, np.nan_to_num(x), side="right"), (len(bounds) + 1) // 2 if len(bounds) % 2 == 0 else 0)


def surroundings(x, names, side, when, news, eco=None):
    """{context: number of the cell} of every (moment, direction); ``x`` holds the parameters of ``winners_losers``."""
    at = {n: x[:, k] for k, n in enumerate(names)}
    out = {"NONE": np.zeros(len(x), "i8"), "VOL": np.clip(np.nan_to_num(at["volatility_rank"], nan=1), 0, 2).astype("i8")}
    with np.errstate(invalid="ignore", divide="ignore"):
        out["TREND"] = cut(at["ret_1d"] / at["volatility_1d"], -.5, .5)
        near = lambda kind, word: np.nan_to_num(np.min([at[f"{kind}_{tf}_{word}"] for tf in (("4H", "1D", "1W") if kind == "LVL" else ("4H", "1D"))], 0), nan=9.)          # noqa: E731
        far = np.stack([near("LVL", "front"), near("LVL", "back"), near("POC", "front"), near("POC", "back")])
        far = np.where(np.isfinite(far), far, 9.)
        place = np.where(far.min(0) <= NEAR, far.argmin(0), np.where(np.abs(at["vwap_day"]) <= .25, 4, 5))
        out["PLACE"] = place.astype("i8")
        out["FLOW"] = cut(at["delta_15m"], -.1, .1) + 3 * (np.nan_to_num(at["speed_x"]) >= 1.5)
        hour = at["hour"]
        out["SESSION"] = np.where(at["weekday"] >= 5, 4, np.searchsorted((8, 13, 21), hour, side="right")).astype("i8")
        out["DERIV"] = 2 * cut(at["funding"], -5e-5, 5e-5) + (np.nan_to_num(at["oi_1d"]) > 0)
    out["REGIME"] = 3 * out["VOL"] + out["TREND"]
    out["REGIME_PLACE"] = 6 * out["REGIME"] + out["PLACE"]
    out["NEWS"] = news_cells(news, when, side)
    out["NEWS_REGIME"] = 9 * out["NEWS"] + out["REGIME"]
    out["ECON"] = economy_cells(eco, when, side)
    return out


def economy_cells(eco, when, side):
    if eco is None:
        return np.zeros(len(when), "i8")
    z = eco.lines["MACRO"].at("month", when) * side
    return np.where(np.isfinite(z), 1 + np.searchsorted((-MONTH, MONTH), np.nan_to_num(z), side="right"), 0).astype("i8")


def news_cells(table, when, side):
    if table is None:
        return np.zeros(len(when), "i8")
    burst, tone, _ = table.at("CRYPTO", when, 4)
    world = np.nanmax(np.nan_to_num(np.stack([table.at(k, when, 4)[0] for k in ("FED", "INFLATION", "MARKETS", "TRADE", "WAR", "CONFLICT")]), nan=-9), 0)
    with np.errstate(invalid="ignore"):
        out = np.where(world >= nm.BURST, 5, 1)
        out = np.where(burst >= nm.BURST, np.where(tone * side >= 1, 2, np.where(tone * side <= -1, 3, 4)), out)
    return np.where(np.isfinite(burst), out, 0).astype("i8")


@njit(cache=True)
def crowd_of(minute, unit, side, units, window):
    """Methods that fired in the direction of each offer within ``window`` minutes before its minute, less those against it."""
    last = np.full((units, 2), -(1 << 40))
    live = np.zeros(2, np.int64)
    queue_u, queue_s, queue_t = np.zeros(len(minute), np.int64), np.zeros(len(minute), np.int64), np.zeros(len(minute), np.int64)
    head = tail = 0
    out, i = np.zeros(len(minute), np.int64), 0
    while i < len(minute):
        now = minute[i]
        while head < tail and queue_t[head] < now - window:
            if last[queue_u[head], queue_s[head]] == queue_t[head]:
                live[queue_s[head]] -= 1
                last[queue_u[head], queue_s[head]] = -(1 << 40)
            head += 1
        j = i
        while j < len(minute) and minute[j] == now:
            s = 1 if side[j] > 0 else 0
            out[j] = live[s] - live[1 - s]
            j += 1
        for q in range(i, j):
            s = 1 if side[q] > 0 else 0
            if last[unit[q], s] < 0:
                live[s] += 1
            if last[unit[q], s] != now:
                last[unit[q], s] = now
                queue_u[tail], queue_s[tail], queue_t[tail] = unit[q], s, now
                tail += 1
        i = j
    return out


def allowed(names, unit, cells):
    """RULES: which offers the hand-written rule lets through."""
    member = {g: np.array([bool(re.search(p, n)) for n in names])[unit] for g, p in GROUPS.items()}
    place, regime, flow = cells["PLACE"], cells["REGIME"], cells["FLOW"]
    fast = flow >= 3
    first = np.select([place <= 1, place <= 4, fast, regime % 3 != 1, regime < 3], [0, 1, 2, 3, 4], 4)
    return np.select([first == k for k in range(5)], [member["LEVEL"], member["POC"], member["TAPE"], member["TREND"] & (regime % 3 == 2), member["RETURN"]])


def offers(directory):
    began, m = time.time(), data.load(directory)
    trades = {n: q for n, q in W.trades_of(directory, m, skip=lambda a, v: a == "grid_baskets" and v.endswith("_BEST")).items() if len(q["net"])}
    names = sorted(trades)
    keys = ("fill", "side", "enter", "leave", "net", "gross", "reason", "price", "tp", "sl", "variant", "id")
    q = {k: np.concatenate([trades[n][k] for n in names]) for k in keys}
    q["unit"] = np.concatenate([np.full(len(trades[n]["net"]), k) for k, n in enumerate(names)])
    longest = np.array([min(HORIZON, int((trades[n]["leave"] - trades[n]["enter"]).max()) + data.MIN) for n in names])
    q["over"] = np.maximum(q["enter"] + longest[q["unit"]], q["leave"])
    first = np.array([FOUND_IN.get(trades[n]["source"][0], 0) for n in names])
    keep = q["enter"] >= first[q["unit"]]
    order = np.flatnonzero(keep)[np.lexsort((q["unit"][keep], q["enter"][keep]))]
    q = {k: v[order] for k, v in q.items()}
    with np.load(Path(directory) / "winners-inputs.npz") as z:
        key, x, columns = z["key"], z["x"], z["names"].tolist()
    want = q["fill"] * 2 + (q["side"] > 0)
    at = np.minimum(np.searchsorted(key, want), len(key) - 1)
    there = key[at] == want
    print(len(want), "offers of", len(names), "methods;", int((~there).sum()), "without surroundings are left out", flush=True)
    q, at = {k: v[there] for k, v in q.items()}, at[there]
    side, when = np.where(key % 2 == 1, 1, -1), m["t"][key // 2]
    table = nm.use(directory) if (Path(directory) / "news.npz").exists() else None
    cells = {k: v[at].astype("i2") for k, v in surroundings(x, columns, side, when, table, economy.load(directory)).items()}
    cells["CROWD"] = cut(crowd_of(q["enter"] // data.MIN, q["unit"], q["side"], len(names), 30).astype("f8"), -10, -2.5, 2.5, 10).astype("i2")
    part = Path(directory) / "conductor-offers.part.npz"
    np.savez(part, names=np.array(names), sources=np.array(["|".join(trades[n]["source"]) for n in names]), at=at, allowed=allowed(names, q["unit"], cells),
             **{f"c_{k}": v for k, v in cells.items()}, **q)
    data.replace(part, Path(directory) / "conductor-offers.npz")
    print("offers", round(time.time() - began), "s", flush=True)


# ------------------------------------------------------------------ the past of a method in its surroundings

@njit(cache=True)
def past_of(enter, over, by_over, unit, cell, net, units, cells, half, k, asked):
    """At every offer: mean (drawn in), its standard error, number (aged) of the trades known before its minute; and the method's own mean.

    Trades are remembered under ``unit``; the past that is looked up is that of ``asked``, the same except for LUCK."""
    n = len(enter)
    us, un, uq = np.zeros(units), np.zeros(units), np.zeros(units)
    cs, cn, cq = np.zeros((units, cells)), np.zeros((units, cells)), np.zeros((units, cells))
    mean, error, many, own = np.zeros(n, np.float32), np.zeros(n, np.float32), np.zeros(n, np.float32), np.zeros(n, np.float32)
    p, t0 = 0, enter[0]
    for i in range(n):
        while p < n and over[by_over[p]] < enter[i]:
            j = by_over[p]
            w, y, u, c = 2.0 ** ((over[j] - t0) / half), min(max(net[j], -.05), .05), unit[j], cell[j]
            us[u] += w * y
            un[u] += w
            uq[u] += w * y * y
            cs[u, c] += w * y
            cn[u, c] += w
            cq[u, c] += w * y * y
            p += 1
        age, u, c = 2.0 ** (-(enter[i] - t0) / half), asked[i], cell[i]
        a, b, s = un[u] * age, cn[u, c] * age, us[u] * age
        mu = s / (a + k)
        m = (cs[u, c] * age + k * mu) / (b + k)
        spread = (cq[u, c] * age + k * (uq[u] * age / a if a > 0 else 0.0)) / (b + k) - m * m
        mean[i], error[i], many[i], own[i] = m, math.sqrt(max(spread, 0.0) / max(b, 1.0)), b, mu
    return mean, error, many, own


@njit(cache=True)
def best_of_minute(enter, score):
    """Row of the best offer of every moment (the first of equals)."""
    out, n, i = np.zeros(len(enter), np.int64), 0, 0
    while i < len(enter):
        j, best = i, i
        while j < len(enter) and enter[j] == enter[i]:
            if score[j] > score[best] or score[best] != score[best]:
                best = j
            j += 1
        out[n] = best
        n += 1
        i = j
    return out[:n]


@njit(cache=True)
def take(rows, score, enter, leave, unit, bound, slots):
    """Of the best offers those above the bound for which a place is free; no method twice at once."""
    free, who = np.full(slots, -1), np.full(slots, -1)
    out, n = np.zeros(len(rows), np.int64), 0
    for r in rows:
        if not score[r] > bound:
            continue
        place, busy = -1, False
        for s in range(slots):
            if free[s] < enter[r]:
                place = s
            elif who[s] == unit[r]:
                busy = True
        if place < 0 or busy:
            continue
        free[place], who[place] = leave[r], unit[r]
        out[n] = r
        n += 1
    return out[:n]


def settings():
    return [(h, k, z, b, s) for h in HALVES for k in KS for z in ZS for b in BOUNDS for s in SLOTS]


def title(policy, setting):
    h, k, z, b, s = setting
    return f"{policy}/{h}d/k{k}/z{z}/{b}bp/{s}"


class Offers:
    def __init__(self, directory):
        with np.load(Path(directory) / "conductor-offers.npz") as f:
            self.q = {k: f[k] for k in f.files}
        q = self.q
        self.names, self.enter, self.leave, self.over, self.unit, self.net = q["names"].tolist(), q["enter"], q["leave"], q["over"], q["unit"], q["net"]
        self.by_over = np.argsort(self.over, kind="stable")
        self.cells = {k: q[f"c_{k}"].astype("i8") for k in CONTEXTS}

    def scores(self, half, k, unit=None, only=None):
        """Yields (policy, mean, error) for all surroundings; ``unit``: whose past is looked at, the method's own by default."""
        unit = self.unit if unit is None else unit
        total = first = None
        for c, count in CONTEXTS.items():
            if only and only not in (c, "ALL") and not (only == "RULES" and c == "NONE"):
                continue
            mean, error, _, own = past_of(self.enter, self.over, self.by_over, self.unit, self.cells[c], self.net, len(self.names), count, half * data.DAY, k, unit)
            if c == "NONE":
                first, total = (mean, error), mean.copy()
            elif first and c in ("VOL", "TREND", "PLACE", "FLOW", "SESSION", "CROWD", "DERIV", "NEWS", "ECON"):
                total = total + (mean - own)
            yield c, mean, error
        if first and only in (None, "ALL"):
            yield "ALL", total, first[1]
        if first and only in (None, "RULES"):
            yield "RULES", np.where(self.q["allowed"], first[0], -np.inf).astype("f4"), first[1]

    def taken(self, policy, setting, unit=None):
        h, k, z, b, s = setting
        mean, error = next((m, e) for p, m, e in self.scores(h, k, unit, policy) if p == policy)
        score = mean - z * error
        return take(best_of_minute(self.enter, score), score, self.enter, self.leave, self.unit, b / 1e4, s)


# ------------------------------------------------------------------ judging and choosing

def strength(o, rows, slots, lo, hi):
    """t of the weekly results of the trades entered from ``lo`` on and over before ``hi``; none with too few."""
    e = o.enter[rows]
    rows = rows[(e >= lo) & (np.maximum(o.leave[rows], e) < hi)]
    if len(rows) < LEAST:
        return -np.inf
    x = np.bincount((o.enter[rows] - lo) // WEEK, o.net[rows] / slots, int((hi - lo) // WEEK) + 1)
    return float(x.mean() / x.std(ddof=1) * math.sqrt(len(x))) if x.std() > 0 else -np.inf


def walk(o, table, care=None):
    """``table``: {title: (setting, rows)}. For every half year the setting that was the best before it; the trades that follow."""
    parts, periods, start = [], [], int(o.enter[0])
    ends = [*FOLDS[1:], 2 ** 62]
    for a, b in zip(FOLDS, ends):
        value = {n: strength(o, r, s[-1], start, a - WEEK) for n, (s, r) in table.items()}
        name = max(value, key=value.get)
        if not math.isfinite(value[name]):
            continue
        aside = care is not None and value[name] < care
        periods.append({"from": str(np.datetime64(a, "ms"))[:10], "variant": "ASIDE" if aside else name, "past_t": round(value[name], 2)})
        if not aside:
            s, r = table[name]
            r = r[(o.enter[r] >= a) & (o.enter[r] < b)]
            parts.append((r, np.full(len(r), s[-1])))
    if not parts:
        return np.zeros(0, "i8"), np.zeros(0, "i8"), periods
    rows, slots = (np.concatenate(v) for v in zip(*parts))
    return *once_free(o, rows, slots), periods


def once_free(o, rows, slots):
    """Where two half years meet, positions of the first still occupy their places."""
    keep, live = np.ones(len(rows), bool), []
    for n, (r, s) in enumerate(zip(rows.tolist(), slots.tolist())):
        live = [(q, w) for q, w in live if q >= o.enter[r]]
        if sum(w for _, w in live) + 1 / s > 1 + 1e-9:
            keep[n] = False
        else:
            live.append((o.leave[r], 1 / s))
    return rows[keep], slots[keep]


def account(net, slots, leave):
    """What an account without leverage did: growth in per cent and the deepest fall from a top."""
    if not len(net):
        return {}
    w = np.cumprod(1 + (net / slots)[np.argsort(leave, kind="stable")])
    top = np.maximum.accumulate(np.r_[1.0, w])
    return {"growth_pct": round(float(w[-1] - 1) * 100, 2), "drawdown_pct": round(float((1 - np.r_[1.0, w] / top).max()) * 100, 2)}


def record(o, name, rows, slots, periods, trials, extra=None):
    e, lv, y = o.enter[rows], o.leave[rows], o.net[rows]
    done, new = lv < SEALED, e >= SEALED
    rec = {"strategy": name, "default": "the best setting of the past", **(extra or {}), "folds": periods}
    rec["whole_history"] = rec["walk_forward"] = L.describe(y[done], e[done], lv[done]) | account(y[done], slots[done], lv[done])
    rec["holdout"] = L.describe(y[new], e[new], lv[new]) | account(y[new], slots[new], lv[new])
    if done.sum() >= 10:
        d = stats.daily(lv[done], y[done] / slots[done], FOLDS[0], SEALED)
        rec["walk_forward"] = rec["walk_forward"] | {"dsr": round(float(stats.deflated_sharpe(d, trials)), 4)}
        rec["spa_p"] = round(float(stats.spa(d[None])), 4)
    count = np.bincount(o.unit[rows], minlength=len(o.names))
    rec["methods"] = {o.names[k]: int(count[k]) for k in np.argsort(-count)[:12] if count[k]}
    rec["methods_used"] = int((count > 0).sum())
    rec["verdict"] = evaluate.judge(rec)
    return rec


def config(o, name, rows, slots):
    old = o.leave[rows] < SEALED
    new, y = o.enter[rows] >= SEALED, o.net[rows]
    won = y[old] > 0
    return {"config": name, "trades": int(old.sum()), "net_bps": bp(y[old].mean()) if old.any() else None, "win_rate": round(float(won.mean()), 4) if old.any() else None,
            "sealed_trades": int(new.sum()), "sealed_bps": bp(y[new].mean()) if new.any() else None, **account(y[old], np.full(old.sum(), slots), o.leave[rows][old])}


def every_setting(o, unit=None, log=print):
    """{policy: {title: (setting, taken rows)}}"""
    out, began = {p: {} for p in POLICIES}, time.time()
    for h in HALVES:
        for k in KS:
            for policy, mean, error in o.scores(h, k, unit):
                for z in ZS:
                    score = mean - z * error
                    rows = best_of_minute(o.enter, score)
                    for b in BOUNDS:
                        for s in SLOTS:
                            one = (h, k, z, b, s)
                            out[policy][title(policy, one)] = one, take(rows, score, o.enter, o.leave, o.unit, b / 1e4, s)
            log("half", h, "k", k, round(time.time() - began), "s", flush=True)
    return out


def strangers(names, seed=20270102):
    """For LUCK: every method gets the past of another one."""
    p = np.random.default_rng(seed).permutation(len(names))
    fixed = np.flatnonzero(p == np.arange(len(p)))
    for k in fixed:
        q = (k + 1) % len(p)
        p[k], p[q] = p[q], p[k]
    return p


def honest(o, policy, setting, rows, cuts=3, seed=5):
    """The choice again from offers alone that lie before a moment: the same trades must come out. Returns the number that differ."""
    bad = 0
    for at in np.random.default_rng(seed).choice(o.enter[len(o.enter) // 3:], cuts):
        c = object.__new__(Offers)
        n = int(np.searchsorted(o.enter, at))
        c.q = {k: v[:n] if len(v) == len(o.enter) else v for k, v in o.q.items()}
        c.names, c.enter, c.leave, c.over, c.unit = o.names, o.enter[:n], o.leave[:n], o.over[:n], o.unit[:n]
        c.net = np.where(c.over < at, o.net[:n], np.nan)                                   # a result not known yet would poison everything it touches
        c.by_over, c.cells = np.argsort(c.over, kind="stable"), {k: v[:n] for k, v in o.cells.items()}
        mine = c.taken(policy, setting)
        bad += len(np.setxor1d(mine, rows[rows < n]))
    return bad


def choose(directory):
    sys.stdout.reconfigure(encoding="utf-8")
    o, m = Offers(directory), data.load(directory)
    all_ = every_setting(o)
    trials = evaluate.TRIALS + sum(map(len, all_.values()))
    records, configs, save = [], {}, {}

    def keep(name, rows, slots, periods, **extra):
        records.append(record(o, name, rows, slots, periods, trials, extra))
        save[name] = np.column_stack([rows, slots])
        r = records[-1]
        print(name, {k: r["walk_forward"].get(k) for k in ("trades", "win_rate", "net_bps", "net_ci", "growth_pct", "drawdown_pct", "dsr")}, "| 2026", {k: r["holdout"].get(k) for k in ("trades", "net_bps", "growth_pct")}, r["verdict"], flush=True)
    checked = {}
    for p in POLICIES:
        keep(f"COND_{p}", *walk(o, all_[p]))
        configs[f"COND_{p}"] = [config(o, n, r, s[-1]) for n, (s, r) in all_[p].items()]
        last = records[-1]["folds"][-1]["variant"]
        checked[last] = honest(o, p, all_[p][last][0], all_[p][last][1], cuts=1)
    together = {n: v for p in POLICIES for n, v in all_[p].items()}
    keep("COND_BEST", *walk(o, together))
    keep("COND_CAREFUL", *walk(o, together, care=CARE))
    luck = every_setting(o, strangers(o.names)[o.unit])
    keep("COND_LUCK", *walk(o, {n: v for p in POLICIES for n, v in luck[p].items()}), control=True)
    chance = np.random.default_rng(20270102).random(len(o.enter)).astype("f4")
    rows = take(best_of_minute(o.enter, chance), chance, o.enter, o.leave, o.unit, -1.0, 1)
    keep("COND_RANDOM", rows[o.enter[rows] >= FOLDS[0]], np.ones(int((o.enter[rows] >= FOLDS[0]).sum()), "i8"), [], control=True)
    old = (o.enter >= FOLDS[0]) & (o.leave < SEALED)
    held = evaluate.buy_and_hold(m, FOLDS[0], SEALED)
    out = {"records": records, "configs": configs, "names": o.names, "offers": len(o.enter), "every_offer_bps": bp(o.net[old].mean()), "every_offer_2026_bps": bp(o.net[o.enter >= SEALED].mean()),
           "settings": len(together), "changed_by_the_future": {k: v for k, v in checked.items() if v}, "checked": list(checked), "buy_and_hold": held, "minutes_until": int(m["t"][-1]), "made_ms": int(time.time() * 1000)}
    np.savez_compressed(Path(directory) / "conductor-choice.npz", **save)
    (Path(directory) / "audit-conductor.json").write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print("settings", len(together), "every offer", out["every_offer_bps"], "bp; choices changed by cutting the future away:", out["changed_by_the_future"] or "none", flush=True)


# ------------------------------------------------------------------ learning

NEWS_LINES = ("CRYPTO", "RULES", "CRIME", "MONEY", "FED", "INFLATION", "MARKETS", "TRADE", "WAR", "WORLD", "CONFLICT")
MEMORY = ("NONE", "REGIME", "PLACE", "FLOW", "CROWD", "NEWS", "ECON")


def teach(directory):
    sys.stdout.reconfigure(encoding="utf-8")
    began, o = time.time(), Offers(directory)
    with np.load(Path(directory) / "winners-inputs.npz") as z:
        key, x, columns = z["key"], z["x"], z["names"].tolist()
    with np.load(Path(directory) / "minutes.npz") as z:
        when = z["t"][key // 2]
    side, table = np.where(key % 2 == 1, 1, -1), nm.use(directory)
    news = []
    for line in NEWS_LINES:
        burst, tone, _ = table.at(line, when, 4)
        news += [burst, tone * side]
    news_names = [f"news_{line.lower()}_{w}" for line in NEWS_LINES for w in ("burst", "tone")]
    eco = economy.load(directory)
    told = [] if eco is None else [eco.lines[n].at(what, when) * (economy.GOOD.get(n, 1) * side if what == "month" else 1) for n in economy.LINES for what in ("month", "place")]
    columns = [*(f"econ_{n.lower()}_{w}" for n in economy.LINES for w in ("month", "place") if told), *columns]
    features = np.column_stack([*news, *told, x]).astype("f4")
    del x, news, told
    own = [o.unit, o.q["side"], o.q["tp"], o.q["sl"]]
    for c in MEMORY:
        mean, error, many, _ = past_of(o.enter, o.over, o.by_over, o.unit, o.cells[c], o.net, len(o.names), CONTEXTS[c], 90 * data.DAY, 50, o.unit)
        own += [mean * 1e4, mean / np.maximum(error, 1e-9), np.log1p(many)]
    own = np.column_stack(own).astype("f4")
    own_names = ["strategy", "side", "take_profit_bp", "stop_bp", *(f"past_{c.lower()}_{w}" for c in MEMORY for w in ("bp", "t", "trades"))]
    rng = np.random.default_rng(20270102)
    drawn = rng.random(len(o.enter)) < TAUGHT
    count = np.bincount(o.unit, minlength=len(o.names))
    weight = (1 / np.sqrt(np.maximum(count, 1000)))[o.unit]
    weight /= weight.mean()
    with_news = L.Table(features, o.q["at"], own)
    without = L.Table(features[:, len(news_names):], o.q["at"], own[:, [k for k, n in enumerate(own_names) if "_news_" not in n]])
    names = {"MODEL": [*news_names, *columns, *own_names], "NONEWS": [*columns, *(n for n in own_names if "_news_" not in n)]}
    out, report = {}, {}
    for kind, t, n in (("MODEL", with_news, names["MODEL"]), ("MODEL_NONEWS", without, names["NONEWS"]), ("MODEL_LUCK", with_news, names["MODEL"])):
        forecast, folds, gain, _ = L.teach(t, np.where(drawn, o.net, np.nan), o.enter, o.leave, weight, n,
                                            memory=Path(directory) / "conductor-memory", shuffle=kind == "MODEL_LUCK", balance=(1000, .5))
        out[kind] = forecast.astype("f4")
        # measured on trades that taught nothing
        quiet = np.flatnonzero(~drawn & np.isfinite(forecast) & (o.enter < SEALED) & (o.leave < SEALED))
        report[kind] = {"folds": folds, "rank_correlation": round(L.rank_correlation(forecast[quiet], o.net[quiet], weight[quiet]), 4),
                        "leans_on": {n[k]: round(float(gain[k] / gain.sum()), 4) for k in np.argsort(-gain)[:25]}}
        print(kind, report[kind]["rank_correlation"], list(report[kind]["leans_on"].items())[:10], round(time.time() - began), "s", flush=True)
    np.savez_compressed(Path(directory) / "conductor-model.npz", **out)
    judge_models(directory, o, out, report)


def judge_models(directory, o, forecasts, report):
    file = Path(directory) / "audit-conductor.json"
    found = json.loads(file.read_text(encoding="utf-8"))
    with np.load(Path(directory) / "conductor-choice.npz") as f:
        save = {k: f[k] for k in f.files}
    trials = evaluate.TRIALS + found["settings"] + len(BOUNDS) * len(SLOTS)
    found["records"] = [r for r in found["records"] if "MODEL" not in r["strategy"]]
    for kind, forecast in forecasts.items():
        score = np.where(np.isfinite(forecast), forecast, -np.inf).astype("f4")
        best, table = best_of_minute(o.enter, score), {}
        for b in BOUNDS:
            for s in SLOTS:
                table[f"{kind}/{b}bp/{s}"] = (b, s), take(best, score, o.enter, o.leave, o.unit, b / 1e4, s)
        # a forecast begins with the first fold: there is no past to choose a bound by, so the plain rule is the record
        (_, s), rows = table[f"{kind}/0bp/1"]
        r = record(o, f"COND_{kind}", rows, np.full(len(rows), s), [], trials, {"learning": report[kind], **({"control": True} if "LUCK" in kind else {})})
        found["records"].append(r)
        found["configs"][f"COND_{kind}"] = [config(o, n, q, t[-1]) for n, (t, q) in table.items()]
        save[f"COND_{kind}"] = np.column_stack([rows, np.full(len(rows), s)])
        print(r["strategy"], {k: r["walk_forward"].get(k) for k in ("trades", "win_rate", "net_bps", "net_ci", "growth_pct", "drawdown_pct")}, "| 2026", {k: r["holdout"].get(k) for k in ("trades", "net_bps", "growth_pct")}, r["verdict"], flush=True)
    np.savez_compressed(Path(directory) / "conductor-choice.npz", **save)
    file.write_text(json.dumps(found, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


# ------------------------------------------------------------------ journal

MOST = 20_000


def publish(directory, symbol="BTCUSDT"):
    from datetime import datetime, timezone

    from . import journal_export
    from .moving_report import signal
    from .publish_research import NOTIONAL, Store, number
    found, o, m = json.loads((Path(directory) / "audit-conductor.json").read_text(encoding="utf-8")), Offers(directory), data.load(directory)
    if found["changed_by_the_future"]:
        raise SystemExit("a choice knew the future: nothing stored")
    at = lambda ms: datetime.fromtimestamp(int(ms) / 1000, timezone.utc)              # noqa: E731
    journal = {k: j["variants"] for k, j in journal_export.load(directory).items()}
    source = [tuple(s.split("|")) for s in o.q["sources"].tolist()]
    with np.load(Path(directory) / "conductor-choice.npz") as f:
        chosen = {k: f[k] for k in f.files}
    with Store(STRATEGY, symbol, m, replace=True) as store:
        def rows(explain):
            for name, x in chosen.items():
                x = x[-MOST:]
                for r, slots in x.tolist():
                    q = {k: o.q[k][r] for k in ("unit", "variant", "id", "side", "enter", "leave", "net", "gross", "reason", "price", "tp", "sl")}
                    unit, side, px = int(q["unit"]), int(q["side"]), float(q["price"])
                    a, b = source[unit]
                    variant = str(journal[a, b][q["variant"]])
                    one = signal(name, f"{a}{b}{q['variant']}:{q['id']}", int(q["enter"]))
                    if explain:
                        cells = {c: WORDS[c][int(o.q[f"c_{c}"][r])] for c in WORDS}
                        yield one, {"signal_ms": int(q["enter"]), "side": side, "source": a, "source_version": b, "source_variant": variant, "source_id": str(int(q["id"])), "method": o.names[unit], "slots": int(slots),
                                    "surroundings": cells, "values": {}, "checks": ["past_only", "closed_before_taught"]}
                        continue
                    gross = float(q["gross"]) if math.isfinite(q["gross"]) else float(q["net"])
                    goal, stop = (px * (1 + side * q["tp"] / 1e4) if math.isfinite(q["tp"]) else None), (px * (1 - side * q["sl"] / 1e4) if math.isfinite(q["sl"]) else None)
                    yield (name, one, "1m", "CONDUCTOR", px, at(q["enter"]), "LONG" if side > 0 else "SHORT", at(q["enter"]), px, NOTIONAL, number(goal, 8) if goal else None, number(stop, 8) if stop else None, at(q["leave"]),
                           px * (1 + side * gross), journal_export.REASONS[int(q["reason"])], NOTIONAL * gross, NOTIONAL * (gross - float(q["net"])), NOTIONAL * float(q["net"]))
        store.write(rows(False))
        store.explain(rows(True))
        about = {"strategy": "ABOUT", "verdict": "контроль", **{k: found[k] for k in ("offers", "every_offer_bps", "every_offer_2026_bps", "settings", "buy_and_hold", "made_ms")}, "methods": len(o.names)}
        store.settings([about, *found["records"]], found["configs"])


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("offers", "choose", "teach", "publish"):
        raise SystemExit(__doc__)
    from .books import low_priority
    low_priority()
    globals()[sys.argv[1]](sys.argv[2])
