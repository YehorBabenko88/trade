"""Winners and losers of every strategy laid over each other: what differs, what repeats, and whether knowing it helps.

    python -m strategy_audit.winners_losers inputs <directory>            (winners-inputs.npz: what was known before each entry)
    python -m strategy_audit.winners_losers assess <directory> [TEXT]     (audit-winners.json, winners-trades.npz; TEXT: only these strategies)
    python -m strategy_audit.winners_losers publish <directory>           (POSTGRES_DSN; ``winners_losers 1.0``)

Everything below was written before any result was looked at.

STRATEGIES. The newest version of every journal of ``journal_export``, taken apart into its methods (``unit``): the settings of
one method (exits, timeframes, "BASE" and "WF") are together. Settings that enter in the same moment and direction count as one
entry, and which of their trades stands for it is drawn by lot. (Corrected after the first run, which was stopped and never
published: it removed trades with the same entry AND result. Losers of different settings share the stop and vanished, winners
with different targets stayed, and every strategy looked better than it was.)
RESULT. Net of all costs, at the latest 30 days after the entry at the market price (``run_learning.at_horizon``): a strategy
without a stop closes its winners and keeps its losers. A winner is a trade with a net result above zero.
PARAMETERS. Only minutes before the minute of the entry, signed to the trade ("+" = in its direction): delta, speed of the tape,
volume, size of trades, order book, clusters, candles, open interest, funding, volatility, trend, distance to untouched levels
in front and behind, session. The distances to take-profit and stop are no pattern: they decide the share of winners by themselves.
PATTERN. A parameter is cut into fifths on the past. A fifth is a pattern when its trades differ from the other trades of the
strategy by ``SURE`` standard errors (weeks are the independent pieces) in the net result, the share of winners differs in the
same direction, and both halves of the past show the same sign with at least ``AGAIN`` standard errors. Better: a pattern of
the winners; worse: of the losers. Everything else is common to both and is not used. A missing value is never a pattern.
SECOND RUN. The history is walked again by half years. Each half year uses the patterns of trades whose 30 days were over a week
before. The sum of the differences of a trade's patterns is its score. ``TOP`` (the rule that is judged): the score is above
the bound that kept the best third of the past. ``NO_BAD``: the score is not below zero. ``TREE``: the best third by gradient boosting
of the strategy's own trades, which can combine parameters. Without a pattern every trade is taken.
JUDGEMENT. Against all trades of the same half years: difference of the mean net result, interval from resampled weeks, and
Benjamini-Hochberg over all strategies. "Better" = q <= 0.05 and also better in 2026. Better is not profitable: that is judged by
``evaluate.judge`` with the number of everything tried. 2026 is sealed: it is reported once and chooses nothing.
(Corrected after the second run, never published either: ``TREE`` saw the distance to the stop of positions built by several resting
orders, measured from the mean price of the orders filled later, and "earned" 14 bp by it. ``run_learning.distances`` hides it.)
``LUCK``: the same procedure taught on the strategy's results moved along its time, judged by the real ones: what it "finds" in nothing.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import numpy as np

from . import data, evaluate, journal_export, run_learning as L, stats
from .engine import njit
from .moving_report import SHORT, bp
from .seconds import pace

STRATEGY = ("winners_losers", "1.0")
SEALED, FOLDS, WEEK, HORIZON = L.SEALED, L.FOLDS, L.WEEK, L.HORIZON
FIFTHS, SURE, AGAIN, SHARE = 5, 3.0, 1.5, 2 / 3
LEAST_TRADES, LEAST_WEEKS = 300, 26
RULES = ("TOP", "NO_BAD", "TREE", "LUCK")
STORED = 1_000
SAMPLE = 200_000
TREES, TREE = 100, {"objective": "regression", "num_leaves": 31, "learning_rate": .05, "feature_fraction": .5, "bagging_fraction": .5, "bagging_freq": 1, "lambda_l2": 10.0,
                    "max_bin": 63, "num_threads": 4, "verbosity": -1, "seed": 20261231, "deterministic": True, "force_row_wise": True}
FIXED = {"hour": (8, 13, 21), "weekday": (5,), "volatility_rank": (.5, 1.5), "wall_front": (.5,), "wall_back": (.5,)}
ROLE = re.compile(r"_(BASE|WF|BEST|2026)$")


# ------------------------------------------------------------------ strategies

def unit(strategy, variant):
    """The method a setting belongs to."""
    v = ROLE.sub("", variant)
    p = v.split("_")
    if strategy in ("known_methods", "more_methods"):
        return "_".join(p[2:])
    if strategy == "price_action":                          # the trigger: the contexts are conditions, and those are learned here
        return p[2]
    if strategy in ("news_trading", "economy_trading"):
        return "_".join(p[2:])
    if strategy == "smart_money":
        return "_".join([p[0], *p[2:]])
    if strategy == "footprint_scalp":
        return p[2]
    if strategy in ("flow_scalp", "neural_walk"):
        return p[1]
    if strategy == "tape_patterns":
        return "_".join(p[1:3])
    if strategy == "second_scalper":
        return "_".join(p[:2])
    if strategy == "level_situations":
        return "_".join(p[-2:])
    if strategy == "grid_baskets":
        return "_".join(p[:3])
    if strategy == "untouched_levels":
        found = re.match(r"UT_(?:POC|LVL)_[0-9A-Z]+|UR_(?:POC|LVL)_[0-9A-Z]+_(?:BOUNCE|BREAK)", v)
        return found[0] if found else v
    return v


def newest(names):
    best = {}
    for a, b in names:
        if a not in best or tuple(map(int, b.split("."))) > tuple(map(int, best[a].split("."))):
            best[a] = b
    return sorted(best.items())


def by_lot(enter, side, seed=20261231):
    """One row of every (moment, direction), chosen without a look at anything else, in order of time."""
    lot = np.random.default_rng(seed).permutation(len(enter))
    k = lot[np.unique(np.column_stack([enter[lot], side[lot]]), axis=0, return_index=True)[1]] if len(lot) else lot
    return k[np.argsort(enter[k], kind="stable")]


def trades_of(directory, m, cuts=(), skip=None):
    """{name: columns}, every entry once per method, in order of time. ``cuts``: lots are drawn apart in the periods between these times,
    so that later entries do not change which trades stand for the earlier ones. ``skip(strategy, variant)``: settings left out."""
    journal, out = journal_export.load(directory), {}
    for key in newest(journal):
        a, j = key[0], journal[key]
        fill = np.searchsorted(m["t"], j["entry_ms"] // data.MIN * data.MIN)
        ok = (fill < len(m["t"])) & (fill > 1440) & np.isfinite(j["net"]) & (j["exit_ms"] >= j["entry_ms"])
        fill = np.minimum(fill, len(m["t"]) - 1)
        ok &= m["t"][fill] == j["entry_ms"] // data.MIN * data.MIN
        leave, gross, net, reason = L.at_horizon(m, j, a not in L.WITHOUT_FUNDING)
        names = [unit(a, v) for v in j["variants"].tolist()]
        which = np.array([sorted(set(names)).index(n) for n in names])[j["variant"]]
        if skip:
            ok &= ~np.array([bool(skip(a, v)) for v in j["variants"].tolist()])[j["variant"]]
        tp, sl = L.distances(a, j)
        for k, name in enumerate(sorted(set(names))):
            q = np.flatnonzero(ok & (which == k))
            if cuts:
                q = q[np.lexsort((j["id"][q], j["variant"][q], j["side"][q], j["entry_ms"][q]))]
            parts = np.split(q, np.searchsorted(j["entry_ms"][q], cuts)) if cuts else [q]
            q = np.concatenate([p[by_lot(j["entry_ms"][p], j["side"][p])] for p in parts])
            out[name if a == "untouched_levels" else f"{SHORT.get(a, a[:4].upper())}_{name}"] = {
                "source": key, "variants": j["variants"], "variant": j["variant"][q], "id": j["id"][q], "fill": fill[q], "side": j["side"][q], "enter": j["entry_ms"][q],
                "leave": leave[q], "net": net[q], "gross": gross[q], "reason": reason[q], "price": j["price"][q], "tp_px": j["tp"][q], "sl_px": j["sl"][q], "tp": tp[q], "sl": sl[q],
                "dropped": int((~ok & (which == k)).sum())}
    return out


# ------------------------------------------------------------------ parameters

def inputs(directory, key=None, target=None):
    """Everything known before the minute of each distinct (minute, side) of the journals, or of ``key`` (2 minute rows + 1 for a long)."""
    from . import run_neural as rn, run_untouched as ut
    began, m = time.time(), data.load(directory)
    if key is None:
        key = np.unique(np.concatenate([x["fill"] * 2 + (x["side"] > 0) for x in trades_of(directory, m).values()]))
    target = Path(target or Path(directory) / "winners-inputs.npz")
    fill, side = key // 2, np.where(key % 2 == 1, 1, -1)
    print(len(fill), "moments", flush=True)
    all_, bars = rn.known_of(m, directory)
    parts = []
    for a in range(0, len(fill), L.CHUNK):
        pace()
        f, s = fill[a:a + L.CHUNK], side[a:a + L.CHUNK]
        x = {k: v for k, v in all_.at(f, s, m["c"][f - 1], f, np.zeros(len(f)), np.zeros(len(f))).items() if k not in rn.NOT_USED}
        with np.errstate(invalid="ignore", divide="ignore"):
            t = all_.tape
            x["speed_x"] = np.where(t.known[f], t.count[f] * 96 / t.day_count[f], np.nan)
            last = m["n"][f - 1]
            x["speed_1m_x"] = np.where(t.known[f], last * 1440 / t.day_count[f], np.nan)
        parts.append(np.column_stack(list(x.values())).astype("f4"))
        names = list(x)
    print("tape, book, clusters", round(time.time() - began), "s", flush=True)
    one, back = np.unique(fill, return_inverse=True)
    pace()
    # the open of the minute of the entry is its price: the only value of that minute, known when the order is sent
    far = rn.distances(m, ut.targets(m, bars), one)
    up = side > 0
    for level in rn.NEAREST:
        above, below = far[f"{level}_above"][back], far[f"{level}_below"][back]
        parts_ = {"front": np.where(up, above, below), "back": np.where(up, below, above)}
        for word, v in parts_.items():
            names.append(f"{level}_{word}")
            far[names[-1]] = v.astype("f4")
    x = np.column_stack([np.concatenate(parts), *(far[n] for n in names[parts[0].shape[1]:])])
    part = target.with_name(target.stem + ".part.npz")
    np.savez(part, key=key, x=x, names=np.array(names), last=m["t"][-1])
    os.replace(part, target)
    print(x.shape, names, round(time.time() - began), "s", flush=True)


# ------------------------------------------------------------------ patterns

def edges_of(x, names):
    """(F, FIFTHS-1) inner edges from the past; unused ones are infinite."""
    out = np.full((x.shape[1], FIFTHS - 1), np.inf)
    s = x[np.linspace(0, len(x) - 1, min(len(x), SAMPLE)).astype("i8")]
    for k, name in enumerate(names):
        if name in FIXED:
            e = np.array(FIXED[name], "f8")
        else:
            v = s[np.isfinite(s[:, k]), k]
            e = np.unique(np.quantile(v, np.arange(1, FIFTHS) / FIFTHS)) if len(v) else np.empty(0)
        out[k, :len(e)] = e
    return out


@njit(cache=True)
def codes_of(x, edges):
    """0: not known; 1..: the piece (a value equal to an edge belongs to the piece above it)."""
    out = np.zeros(x.shape, "u1")
    for i in range(x.shape[0]):
        for k in range(x.shape[1]):
            v = x[i, k]
            if np.isfinite(v):
                c = 1
                for e in edges[k]:
                    if v >= e:
                        c += 1
                out[i, k] = c
    return out


@njit(cache=True)
def cube(codes, y, week, weeks):
    """(3, F, pieces, weeks): number, sum of results, winners."""
    out = np.zeros((3, codes.shape[1], FIFTHS + 1, weeks))
    for i in range(codes.shape[0]):
        for k in range(codes.shape[1]):
            c, w = codes[i, k], week[i]
            out[0, k, c, w] += 1
            out[1, k, c, w] += y[i]
            out[2, k, c, w] += y[i] > 0
    return out


def compared(c):
    """Of every piece against the rest of the trades whose value is known: number, difference of the mean and its t, difference of the share of winners."""
    n, s, w = c
    known = [np.concatenate([np.zeros_like(v[:, :1]), v[:, 1:]], 1) for v in (n, s, w)]
    rest = [v.sum(1, keepdims=True) - v for v in known]
    N, R = known[0].sum(2), rest[0].sum(2)
    with np.errstate(invalid="ignore", divide="ignore"):
        a, b = known[1].sum(2) / N, rest[1].sum(2) / R
        u = (known[1] - a[..., None] * known[0]) / N[..., None] - (rest[1] - b[..., None] * rest[0]) / R[..., None]
        t = (a - b) / np.sqrt((u ** 2).sum(2))
        share = known[2].sum(2) / N - rest[2].sum(2) / R
    active = (known[0] > 0).sum(2)
    ok = (N >= 50) & (R >= 50) & (active >= 10) & np.isfinite(t)
    return N, np.where(ok, a - b, 0.0), np.where(ok, t, 0.0), np.where(ok, share, 0.0)


def patterns(c):
    """(F, pieces) difference of the net result of the pieces that repeat, 0 for everything common to winners and losers."""
    total = np.cumsum(c[0, 0].sum(0))
    half = int(np.searchsorted(total, total[-1] / 2)) + 1
    _, d, t, share = compared(c)
    t1, t2 = compared(c[..., :half])[2], compared(c[..., half:])[2]
    keep = (np.abs(t) >= SURE) & (np.sign(share) == np.sign(d)) & (np.sign(t1) == np.sign(t)) & (np.sign(t2) == np.sign(t)) & (np.abs(t1) >= AGAIN) & (np.abs(t2) >= AGAIN)
    return np.where(keep, d, 0.0)


@njit(cache=True)
def score_of(codes, weight):
    out = np.zeros(len(codes))
    for i in range(len(codes)):
        for k in range(codes.shape[1]):
            out[i] += weight[k, codes[i, k]]
    return out


def above(score, past):
    """The bound that kept the best ``1 - SHARE`` of the past."""
    q = np.quantile(past, SHARE)
    return score > q if (past > q).any() else score >= q


def taught(x, y, names):
    """(edges, patterns, scores of the past)."""
    e = edges_of(x, names)
    return e, codes_of(x, e)


# ------------------------------------------------------------------ the second run

def tree(x, y, now):
    """Which of ``now`` belong to the best third; the bound comes from the last fifth of the past, which the trees did not see."""
    import lightgbm as lgb
    cut = int(len(y) * .8)
    k = np.linspace(0, cut - 1, min(cut, SAMPLE)).astype("i8")
    lo, hi = np.quantile(y[:cut], (.005, .995))
    model = lgb.train(TREE | {"min_data_in_leaf": max(50, len(k) // 200)}, lgb.Dataset(x[k], label=np.clip(y[k], lo, hi) * 100), TREES)
    return above(model.predict(now, num_threads=4), model.predict(x[cut:][-SAMPLE:], num_threads=4))


def again(x, own, names, y, enter, folds=FOLDS, seed=7, with_tree=True):
    """Which trades each rule takes: {rule: 1 taken, 0 left, -1 not asked}, the patterns of every fold, and the reasons."""
    over = enter + HORIZON
    luck = np.roll(y, int(np.random.default_rng(seed).integers(len(y) // 4, max(len(y) // 4 + 1, 3 * len(y) // 4))))
    out = {r: np.full(len(y), -1, "i1") for r in RULES}
    why, book = np.zeros((len(y), 3), "i2"), []
    for a, b in zip(folds, [*folds[1:], 2 ** 62]):
        past, now = np.flatnonzero(over < a - WEEK), np.flatnonzero((enter >= a) & (enter < b))
        week = (enter[past] - enter[0]) // WEEK if len(past) else past
        if len(past) < LEAST_TRADES or len(np.unique(week)) < LEAST_WEEKS or not len(now):
            continue
        e, codes = taught(x[past], y[past], names)
        fresh = codes_of(x[now], e)
        weeks = int(week.max()) + 1
        for rule, result in (("TOP", y), ("LUCK", luck)):
            w = patterns(cube(codes, result[past], week, weeks))
            old, score = score_of(codes, w), score_of(fresh, w)
            out[rule][now] = above(score, old) if w.any() else 1
            if rule == "TOP":
                out["NO_BAD"][now] = score >= 0
                each = np.stack([w[k][fresh[:, k]] for k in range(len(names))], 1)
                best = np.argsort(-np.abs(each), 1)[:, :3]
                weight = np.take_along_axis(each, best, 1)                       # the heaviest three may speak for the entry or against it
                why[now] = np.where(weight != 0, best * 20 + np.take_along_axis(fresh, best, 1) + 10 * (weight < 0), -1)
                book.append({"from": a, "good": int((w > 0).sum()), "bad": int((w < 0).sum()), "w": w, "edges": e})
            else:
                book[-1]["luck"] = int((w != 0).sum())
        if with_tree:
            pace()
            out["TREE"][now] = tree(np.column_stack([x[past], own[past]]), y[past], np.column_stack([x[now], own[now]]))
    return out, why, book


def difference(week, y, taken, runs=1000, seed=0):
    """Mean of the taken minus the mean of all: value, interval and one-sided p from resampled weeks (blocks of four)."""
    if not taken.any() or taken.all():
        return 0.0, [0.0, 0.0], 1.0
    w = np.unique(week, return_inverse=True)[1]
    s = np.stack([np.bincount(w, v, w.max() + 1) for v in (y * taken, taken, y, np.ones(len(y)))])
    n, rng = s.shape[1], np.random.default_rng(seed)
    if n < 8:
        return float(y[taken].mean() - y.mean()), [float("nan")] * 2, 1.0
    p = np.concatenate([np.zeros((4, 1)), np.cumsum(np.concatenate([s, s[:, :4]], 1), 1)], 1)
    at = rng.integers(0, n, (runs, -(-n // 4)))
    z = (p[:, at + 4] - p[:, at]).sum(2)
    with np.errstate(invalid="ignore", divide="ignore"):
        d = z[0] / z[1] - z[2] / z[3]
    d = d[np.isfinite(d)]
    value = float(y[taken].mean() - y.mean())
    return value, [float(v) for v in np.quantile(d, (.025, .975))], float((1 + (d - value >= value).sum()) / (1 + len(d)))


def figures(y, enter, leave):
    """Trades, share of winners, mean, sum and deepest fall (per cent of one position) of equal positions."""
    if not len(y):
        return {"trades": 0}
    d = L.describe(y, enter, leave)
    line = np.r_[0.0, np.cumsum(y[np.argsort(leave, kind="stable")])]
    return d | {"total_pct": round(float(y.sum()) * 100, 1), "fall_pct": round(float((np.maximum.accumulate(line) - line).max()) * 100, 1)}


def overlay(x, y, week, names):
    """The whole past laid over each other: every parameter, its pieces, the share of the winners and of the losers in them."""
    e, codes = taught(x, y, names)
    c = cube(codes, y, week, int(week.max()) + 1)
    n, d, t, share = compared(c)
    w = patterns(c)
    won, all_ = c[2].sum(2), c[0].sum(2)
    lost = all_ - won
    rows, common = [], {}
    for k, name in enumerate(names):
        good, bad = won[k, 1:].sum(), lost[k, 1:].sum()
        if min(good, bad) < 30:
            continue
        a, b = won[k, 1:] / good, lost[k, 1:] / bad
        common[name] = round(float(np.minimum(a, b).sum()), 4)
        for p in np.flatnonzero(w[k]):
            rows.append({"feature": name, "piece": int(p), "lo": bound(e[k], p - 2), "hi": bound(e[k], p - 1), "kind": "good" if w[k, p] > 0 else "bad", "trades": int(all_[k, p]),
                         "of_winners": round(float(a[p - 1]), 4), "of_losers": round(float(b[p - 1]), 4), "win_rate": round(float(won[k, p] / all_[k, p]), 4),
                         "net_bps": bp(c[1, k, p].sum() / all_[k, p]), "better_by_bps": bp(d[k, p]), "t": round(float(t[k, p]), 2)})
    return sorted(rows, key=lambda r: -abs(r["t"])), common, e


def bound(edges, k):
    return None if k < 0 or k >= len(edges) or not np.isfinite(edges[k]) else float(f"{edges[k]:.4g}")


def one(name, q, x, names, end, trials, with_tree=True):
    """The whole record of one strategy, and the trades that ``TOP`` took."""
    y, enter, leave = q["net"], q["enter"], q["leave"]
    ready = enter < end - HORIZON                                                # the month of a trade must be over for the losers to be there
    old = enter + HORIZON < SEALED
    rec = {"strategy": name, "default": "TOP", "source": q["source"][0], "source_version": q["source"][1], "settings": int(len(np.unique(q["variant"]))), "dropped": q["dropped"],
           "covered": {"first": day(enter.min()), "last": day(enter.max()), "days": int(len(np.unique(enter // data.DAY)))},
           "winners": int((y[old] > 0).sum()), "losers": int((y[old] <= 0).sum())}
    if old.sum() < LEAST_TRADES or min(rec["winners"], rec["losers"]) < 30:
        return rec | {"whole_history": figures(y[old], enter[old], leave[old]), "verdict": stats.VERDICTS[2], "patterns": [], "rules": {}}, None
    week = (enter - enter[0]) // WEEK
    rows, common, _ = overlay(x[old], y[old], week[old], names)
    own = np.column_stack([q["side"], q["tp"], q["sl"]]).astype("f4")
    taken, why, book = again(x, own, names, y, enter, with_tree=with_tree)
    asked = ready & (taken["TOP"] >= 0)
    was, new = asked & old, asked & (enter >= SEALED)
    rec |= {"patterns": rows[:40], "pattern_count": {k: sum(r["kind"] == k for r in rows) for k in ("good", "bad")}, "common": common,
            "same_share": round(float(np.mean(list(common.values()))), 4) if common else None,
            "folds": [{"from": day(b["from"]), "good": b["good"], "bad": b["bad"], "luck": b["luck"]} for b in book], "rules": {}}
    if not was.any():
        return rec | {"whole_history": figures(y[old], enter[old], leave[old]), "verdict": stats.VERDICTS[2]}, None
    for part, at in (("before", was), ("sealed_before", new)):
        rec[part] = figures(y[at], enter[at], leave[at])
    for rule in RULES:
        if rule == "TREE" and not with_tree:
            continue
        r = {}
        for part, at in (("walk", was), ("sealed", new)):
            t = taken[rule][at] == 1
            d, ci, p = difference(week[at], y[at], t) if at.any() else (0.0, [0.0, 0.0], 1.0)
            r[part] = figures(y[at][t], enter[at][t], leave[at][t]) | {"better_by_bps": bp(d), "better_ci": [bp(v) for v in ci], "p": round(p, 5), "kept": round(float(t.mean()), 4) if len(t) else None}
        rec["rules"][rule] = r
    for rule, r in rec["rules"].items():
        k = np.flatnonzero(was & (taken[rule] == 1))
        said = {"whole_history": r["walk"], "walk_forward": r["walk"], "holdout": r["sealed"]}
        if len(k):
            d = stats.daily(leave[k], y[k], FOLDS[0], SEALED)
            said |= {"walk_forward": r["walk"] | {"dsr": round(float(stats.deflated_sharpe(d, trials)), 4)}, "spa_p": round(float(stats.spa(d[None])), 4)}
        r["verdict"] = evaluate.judge(said)
        if rule == "TOP":
            rec |= said | {"verdict": r["verdict"]}
    k = np.flatnonzero(asked & (taken["TOP"] == 1))
    k = k[np.linspace(0, len(k) - 1, STORED).astype("i8")] if len(k) > STORED else k
    return rec, np.column_stack([q["variant"][k], q["side"][k], enter[k], leave[k], q["id"][k], q["price"][k], q["gross"][k], q["reason"][k], y[k], q["tp_px"][k], q["sl_px"][k], why[k]])


def day(ms):
    return str(np.datetime64(int(ms), "ms"))[:10]


def finish(records):
    """Corrects for the number of strategies: ``better`` only with q <= 0.05 and the same sign in 2026."""
    for rule in RULES:
        there = [r["rules"][rule] for r in records if rule in r["rules"]]
        for r, q in zip(there, stats.benjamini_hochberg([r["walk"]["p"] for r in there]) if there else ()):
            r["q"] = round(float(q), 5)
            r["better"] = bool(q <= .05 and (r["walk"]["better_by_bps"] or 0) > 0 and r["sealed"].get("trades", 0) >= 30 and (r["sealed"]["better_by_bps"] or 0) > 0)
    return records


def assess(directory, only=""):
    began, m = time.time(), data.load(directory)
    with np.load(Path(directory) / "winners-inputs.npz") as f:
        key, x, names = f["key"], f["x"], f["names"].tolist()
        assert int(f["last"]) == int(m["t"][-1]), "the inputs belong to other minutes: run inputs again"
    units = trades_of(directory, m)
    trials = evaluate.TRIALS + len(units) * 3
    print(len(units), "strategies,", sum(len(q["net"]) for q in units.values()), "trades", flush=True)
    records, stored = [], {}
    for name, q in units.items():
        if only not in name or not len(q["net"]):
            continue
        pace()
        rec, kept = one(name, q, x[np.searchsorted(key, q["fill"] * 2 + (q["side"] > 0))], names, int(m["t"][-1]), trials)
        records.append(rec)
        if kept is not None:
            stored[name] = kept
        r, b = rec["rules"].get("TOP"), rec.get("before", {})
        print(f"{name:<34} {rec['winners']}+ {rec['losers']}- same {rec.get('same_share')} patterns {rec.get('pattern_count')} | " + (
            f"{b['net_bps']} -> {r['walk'].get('net_bps')} p{r['walk']['p']} | 26 {rec['sealed_before'].get('net_bps')} -> {r['sealed'].get('net_bps')}" if r else "few") + f" | {rec['verdict']}", round(time.time() - began), "s", flush=True)
    finish(records)
    if only:
        return records
    part = Path(directory) / "winners.part.npz"
    np.savez_compressed(part, **stored)
    os.replace(part, part.with_name("winners-trades.npz"))
    out = {"records": records, "inputs": names, "variants": {f"{a}-{b}": v for (a, b), v in {q["source"]: q["variants"].tolist() for q in units.values()}.items()}, "marks": L.marks(directory),
           "made_ms": int(time.time() * 1000), "seconds": round(time.time() - began)}
    part = Path(directory) / "audit-winners.part.json"
    part.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(part, part.with_name("audit-winners.json"))
    return records


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("inputs", "assess", "publish"):
        raise SystemExit(__doc__)
    from .books import low_priority
    low_priority()
    if sys.argv[1] == "publish":
        from .winners_publish import publish
        publish(sys.argv[2])
    else:
        globals()[sys.argv[1]](*sys.argv[2:4])
