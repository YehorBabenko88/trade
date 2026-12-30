"""What other traders do: their style, what they look at when they enter, which of our strategies enter with them, and whether copying pays.

    python -m strategy_audit.run_traders assess <directory>      (audit-traders.json; needs ``traders`` and the exported journals)

Everything below was written before any position was compared with the market.

WHO. Traders of ``traders.collect`` with at least ``ENOUGH`` closed BTC positions inside the history of the minutes; of each the newest ``MOST``.
A trader is the unit everywhere: ten thousand trades of one person are one opinion.
STYLE. By the median time a position is held: scalper under an hour, day trader under a day, swing. AVERAGING: at least three more orders after
the first in half of the positions.
CONTROL. For every entry ``CONTROLS`` moments of the same trader and side, 1 to 14 days before or after, at the same hour of the day: the same market
regime and habits of the clock, only another moment.
INPUTS. ``run_untouched.Known`` at the entry, signed to the trade; only minutes before the entry.
PREFERENCES. Per input the chance that a real entry has the higher value than its own control (.5: does not care), per trader; over the traders of a group
the mean, and the sign test (Wilcoxon) with Holm's correction over all inputs.
OUR STRATEGIES. A strategy "enters with him" when it had a signal of the same side within ``NEAR`` minutes before the entry: share among real entries
against controls, one number per trader; the same test over the traders, Holm over all strategies.
THE RULE OF ONE TRADER. A tree of two questions learns his entries against controls on the first 70 % of the time and is examined on the rest:
RECOGNISED when it tells them apart there (AUC, one-sided Mann-Whitney) after Benjamini-Hochberg at 5 % over all traders.
The control moments of the examined time are drawn from the examined time only.
THE RULE AS A STRATEGY. The rule of every recognised trader is traded on OUR history before his first position: every half hour in which the tree says at least
as strongly as on the best tenth of his learning time, his more frequent side, held for his median time (15 minutes to 7 days), one position at a time, market orders,
all costs. Proven when the lower bound (Bonferroni over the recognised) is above zero.
COPYING. Enter ``DELAY`` minutes after him at our price, leave as long after his exit, all costs and funding. Traders whose first half
earned (t > 2) are followed through their second half: all others are ignored. The ranking of today knows who won, so this is an upper bound for
``top`` and ``lead``; the days after ``first_seen`` are reported apart and are the only honest ones.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import numpy as np

from . import data, engine, journal_export, stats, traders
from .books import low_priority
from .seconds import pace

ENOUGH, MOST, CONTROLS, NEAR, DELAY = 20, 300, 3, 15, (1, 5)
LEFT, STEP, SEED = .7, 30, 20261230
COST = engine.COSTS.taker + engine.COSTS.slip_bps / 1e4
SIDE, ENTER, LEAVE, PX, OUT, USD, ADDS, MAKER, NET, LEVER = range(10)


def chosen(state, first, last):
    """{trader: (group, first_seen, positions)}: enough positions inside the history, the newest ``MOST`` in order of time."""
    out = {}
    for key, t in sorted(state["traders"].items()):
        p = np.array([[np.nan if v is None else v for v in q] for q in t["positions"]], "f8").reshape(-1, 10)
        p = p[(p[:, ENTER] > first + 15 * data.DAY) & (p[:, LEAVE] < last - data.DAY) & (p[:, LEAVE] >= p[:, ENTER])]
        if len(p) >= ENOUGH and not t.get("machine"):
            out[key] = t["group"], t["first_seen"] * 1000, p[np.argsort(p[:, ENTER], kind="stable")][-MOST:]
    return out


def style(p):
    hold = (p[:, LEAVE] - p[:, ENTER]) / 3.6e6
    middle = float(np.median(hold))
    return {"positions": len(p), "from": str(np.datetime64(int(p[0, ENTER]), "ms"))[:10], "hold_h": round(middle, 2), "style": "scalper" if middle < 1 else "day" if middle < 24 else "swing",
            "averaging": bool(np.median(p[:, ADDS]) >= 3), "adds": round(float(np.median(p[:, ADDS])), 1), "maker": None if np.isnan(p[:, MAKER]).all() else round(float(np.nanmean(p[:, MAKER])), 2),
            "leverage": None if np.isnan(p[:, LEVER]).all() else round(float(np.nanmedian(p[:, LEVER])), 1), "long": round(float((p[:, SIDE] > 0).mean()), 2), "won": round(float((p[:, NET] > 0).mean()), 3),
            "net_bps": round(float(p[:, NET].mean()), 1), "median_bps": round(float(np.median(p[:, NET])), 1), "worst_bps": round(float(p[:, NET].min())), "size_usd": round(float(np.median(p[:, USD])))}


def controls(enter, rng, low, high, taken=60 * data.MIN):
    """(moment, entry it belongs to): the same hour of another day within two weeks, inside [low, high), not within an hour of an entry of his."""
    at, of = [], []
    every = np.sort(enter)
    for i, t in enumerate(enter):
        days = rng.permutation(np.r_[np.arange(-14, 0), np.arange(1, 15)])
        x = t + days * data.DAY + rng.integers(-30, 31, len(days)) * data.MIN
        k = np.searchsorted(every, x)
        near = np.minimum(np.abs(x - every[np.maximum(k - 1, 0)]), np.abs(x - every[np.minimum(k, len(every) - 1)]))
        x = x[(x >= low) & (x < high) & (near > taken)][:CONTROLS]
        at += x.tolist()
        of += [i] * len(x)
    return np.array(at, "i8"), np.array(of, "i8")


def preference(real, other, of):
    """Chance that an entry has the higher value than a control of its own; NaN with too few pairs."""
    a, b = real[of], other
    ok = np.isfinite(a) & np.isfinite(b)
    return float(((a > b) + .5 * (a == b))[ok].mean()) if ok.sum() >= ENOUGH else np.nan


def holm(p):
    p = np.asarray(p, "f8")
    order, out = np.argsort(p), np.empty(len(p))
    out[order] = np.minimum(1, np.maximum.accumulate(p[order] * np.arange(len(p), 0, -1)))
    return out


def together(names, table, middle=.5):
    """Over traders (rows): mean, traders, p after Holm, for every column; the clearest first."""
    from scipy.stats import wilcoxon
    rows, p = [], []
    for name, x in zip(names, np.asarray(table).T):
        x = x[np.isfinite(x)]
        if len(x) >= 10 and (x != middle).any():
            rows.append((name, float(x.mean()), len(x)))
            p.append(float(wilcoxon(x - middle).pvalue))
    return [{"name": n, "mean": round(m, 4), "traders": k, "p": round(float(q), 5)} for (n, m, k), q in sorted(zip(rows, holm(p)), key=lambda v: (v[1], -abs(v[0][1] - middle)))]


def recognised(p, level=.05):
    """Benjamini-Hochberg: which of the p-values are findings."""
    p = np.asarray(p, "f8")
    order = np.argsort(p)
    good = np.flatnonzero(p[order] <= level * np.arange(1, len(p) + 1) / max(len(p), 1))
    out = np.zeros(len(p), "?")
    out[order[:good[-1] + 1 if len(good) else 0]] = True
    return out


def says(tree, names):
    """The branch of the tree that holds the clearest entries, in words: [(input, '>' or '<=', bound)], and its share of entries."""
    t = tree.tree_

    def walk(k, path):
        if t.children_left[k] < 0:
            yield float(t.value[k][0][1] / t.value[k][0].sum()), path
        else:
            q = names[t.feature[k]], round(float(t.threshold[k]), 5)
            yield from walk(t.children_left[k], [*path, (q[0], "<=", q[1])])
            yield from walk(t.children_right[k], [*path, (q[0], ">", q[1])])
    return max(walk(0, []), key=lambda v: v[0])


def examine(real, other, enter, at, cut):
    """The tree of one trader and how well it tells his later entries from later controls: (tree, medians, AUC, p, entries examined)."""
    from scipy.stats import mannwhitneyu
    from sklearn.tree import DecisionTreeClassifier
    a, b, c, d = real[enter < cut], other[at < cut], real[enter >= cut], other[at >= cut]
    if min(len(a), len(c)) < 10 or min(len(b), len(d)) < 10:
        return None
    fill = np.nan_to_num(np.nanmedian(np.concatenate([a, b]), axis=0))
    clean = lambda x: np.where(np.isfinite(x), x, fill)                          # noqa: E731
    tree = DecisionTreeClassifier(max_depth=2, min_samples_leaf=max(5, len(a) // 10), class_weight="balanced", random_state=0)
    tree.fit(clean(np.concatenate([a, b])), np.r_[np.ones(len(a)), np.zeros(len(b))])
    u, v = tree.predict_proba(clean(c))[:, 1], tree.predict_proba(clean(d))[:, 1]
    r = mannwhitneyu(u, v, alternative="greater")
    return tree, fill, float(r.statistic / len(u) / len(v)), float(r.pvalue), len(c), float(np.quantile(tree.predict_proba(clean(b))[:, 1], .9))


def held(m, enter_row, side, leave_row):
    """Net results of market orders at the open of ``enter_row`` and the close of ``leave_row``, with funding."""
    settled = np.cumsum(np.nan_to_num(m["funding"]) * m["o"])
    px, out = m["o"][enter_row], m["c"][leave_row]
    return side * (out / px - 1) - COST * (1 + out / px) - side * (settled[leave_row] - settled[enter_row]) / px


def one_at_a_time(rows, hold):
    keep, free = [], -1
    for r in rows:
        if r > free:
            keep.append(r)
            free = r + hold
    return np.array(keep, "i8")


def copied(m, p, delay):
    rows = lambda ms: np.searchsorted(m["t"], ms // data.MIN * data.MIN) + delay                     # noqa: E731
    i, j = rows(p[:, ENTER]), rows(p[:, LEAVE])
    ok = j < len(m["t"])
    return np.where(ok, held(m, np.minimum(i, len(m["t"]) - 1), p[:, SIDE], np.minimum(np.maximum(i, j - 1), len(m["t"]) - 1)), np.nan)


def of_strategies(directory):
    """{(strategy, variant, side): times of its entries in order}; default settings only, at least 200 entries."""
    out = {}
    for (a, b), j in journal_export.load(directory).items():
        if a in ("legacy_grid", "volatility_harvest", "grid_baskets"):           # orders waiting all the time: they enter with everybody
            continue
        for k, name in enumerate(j["variants"].tolist()):
            if name.endswith(("_WF", "_BEST")):
                continue
            q = j["variant"] == k
            if q.sum() >= 200:
                for side in (1, -1):
                    out[f"{a}-{b}", name, side] = np.unique(j["entry_ms"][q & (j["side"] == side)])
    return out


def share(times, moments):
    """Which moments have an entry of ``times`` in the ``NEAR`` minutes before them."""
    k = np.searchsorted(times, moments, side="right")
    return (k > 0) & (moments - times[np.maximum(k - 1, 0)] <= NEAR * data.MIN) if len(times) else np.zeros(len(moments), "?")


def assess(directory):
    from .run_learning import known
    began, m, rng = time.time(), data.load(directory), np.random.default_rng(SEED)
    who = chosen(traders.load(directory), int(m["t"][0]), int(m["t"][-1]))
    first, last = int(m["t"][0]) + 15 * data.DAY, int(m["t"][-1])
    out = {"made_ms": int(began * 1000), "traders": len(who), "positions": int(sum(len(v[2]) for v in who.values())), "groups": {}, "people": []}
    moments, sides, back = [], [], {}
    for key, (_, _, p) in who.items():
        enter = p[:, ENTER].astype("i8")
        cut = int(enter[0] + LEFT * (enter[-1] - enter[0]))
        parts = [controls(enter[q], rng, lo, hi) for q, lo, hi in ((enter < cut, first, cut), (enter >= cut, cut, last))]
        at = np.concatenate([x[0] for x in parts])
        of = np.concatenate([np.flatnonzero(q)[x[1]] for q, x in zip((enter < cut, enter >= cut), parts)])
        a = sum(map(len, moments))
        moments += [enter, at]
        sides += [p[:, SIDE], p[of, SIDE]]
        back[key] = a, a + len(enter), a + len(enter) + len(at), of, cut
    moments, sides = np.concatenate(moments), np.concatenate(sides).astype("i8")
    names, x = known(directory, m, np.searchsorted(m["t"], moments // data.MIN * data.MIN), sides)
    print(len(who), "traders,", len(moments), "moments,", round(time.time() - began), "s", flush=True)
    journals = of_strategies(directory)
    kinds = sorted({k[:2] for k in journals})
    likes, lifts, exams = {}, {}, {}
    for key, (a, b, c, of, cut) in back.items():
        pace()
        real, other = x[a:b], x[b:c]
        likes[key] = [preference(real[:, k], other[:, k], of) for k in range(len(names))]
        lift = []
        for kind in kinds:
            got = [np.zeros(b - a, "?"), np.zeros(c - b, "?")]
            for side in (1, -1):
                for g, (lo, hi) in zip(got, ((a, b), (b, c))):
                    g |= share(journals[*kind, side], moments[lo:hi]) & (sides[lo:hi] == side)
            lift.append(float(got[0].mean() - got[1].mean()) if got[0].any() or got[1].any() else np.nan)
        lifts[key] = lift
        exams[key] = examine(real, other, moments[a:b], moments[b:c], cut)
    seen = [k for k in who if exams[k]]
    good = dict(zip(seen, recognised([exams[k][3] for k in seen])))
    for group in ("all", *sorted({v[0] for v in who.values()})):
        keys = [k for k, v in who.items() if group in ("all", v[0])]
        s = [style(who[k][2]) for k in keys]
        copy = {}
        for delay in DELAY:
            halves = {k: np.array_split(copied(m, who[k][2], delay), 2) for k in keys}
            t = {k: np.nanmean(h[0]) / (np.nanstd(h[0]) / np.sqrt(np.isfinite(h[0]).sum()) + 1e-12) for k, h in halves.items()}
            picked = np.array([np.nanmean(h[1]) for k, h in halves.items() if t[k] > 2])
            every = np.array([np.nanmean(h[1]) for h in halves.values()])
            later = [v[np.isfinite(v)] for v in (copied(m, who[k][2][who[k][2][:, ENTER] >= who[k][1]], delay) for k in keys)]
            later = np.array([v.mean() for v in later if len(v)])
            copy[f"{delay}m"] = {n: {"traders": len(v), "net_bps": round(float(v.mean()) * 1e4, 1), "ci": [round(float(q) * 1e4, 1) for q in np.quantile(rng.choice(v, (4000, len(v))).mean(1), (.025, .975))]} if len(v) > 1 else {"traders": len(v)}
                                 for n, v in (("proven_before", picked), ("everybody", every), ("since_seen", later))}
        out["groups"][group] = {"traders": len(keys), "styles": {n: sum(q["style"] == n for q in s) for n in ("scalper", "day", "swing")}, "averaging": sum(q["averaging"] for q in s),
                                **{n: round(float(np.median([q[n] for q in s if q[n] is not None] or [np.nan])), 3) for n in ("hold_h", "maker", "leverage", "long", "won", "net_bps", "worst_bps", "adds")},
                                "earning": sum(q["net_bps"] > 0 for q in s), "inputs": together(names, [likes[k] for k in keys]), "strategies": together([" ".join(k) for k in kinds], [lifts[k] for k in keys], 0)[:40],
                                "recognised": int(sum(good.get(k, False) for k in keys)), "examined": sum(k in good for k in keys), "copy": copy}
    chosen_ones = [k for k in seen if good[k]]
    if chosen_ones:                                                              # the grid is the same for all: every half hour of the history
        grid = np.arange(int(np.searchsorted(m["t"], first)), len(m["t"]), STEP)
        table = {s: known(directory, m, grid, np.full(len(grid), s))[1] for s in {1 if np.mean(who[k][2][:, SIDE] > 0) >= .5 else -1 for k in chosen_ones}}
    for key in who:
        row = {"who": key, "group": who[key][0], **style(who[key][2])}
        if exams[key]:
            tree, fill, auc, p, n, bound = exams[key]
            row |= {"auc": round(auc, 3), "p": round(p, 5), "examined": n, "recognised": bool(good[key]), "rule": says(tree, names)[1]}
            if good[key]:
                s, hold = 1 if row["long"] >= .5 else -1, int(np.clip(row["hold_h"] * 60, 15, 7 * 1440))
                v = np.where(np.isfinite(table[s]), table[s], fill)
                yes = tree.predict_proba(v)[:, 1] >= max(bound, .5 + 1e-9)
                r = one_at_a_time(grid[yes & (m["t"][grid] < who[key][2][0, ENTER] - 8 * data.DAY)], hold)
                net = held(m, r, s, np.minimum(r + hold - 1, len(m["t"]) - 1)) if len(r) else np.empty(0)
                if len(net) >= 30:
                    low, high = stats.ratio_interval(m["t"][r] // data.DAY, net, 1 - .1 / len(chosen_ones), 4000)
                    row["as_strategy"] = {"trades": len(net), "net_bps": round(float(net.mean()) * 1e4, 2), "ci": [round(float(low) * 1e4, 2), round(float(high) * 1e4, 2)], "won": round(float((net > 0).mean()), 3)}
        out["people"].append(row)
    out["seconds"] = round(time.time() - began)
    part = Path(directory) / "audit-traders.part.json"
    part.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(part, part.with_name("audit-traders.json"))
    for group, g in out["groups"].items():
        print(group, {k: v for k, v in g.items() if k not in ("inputs", "strategies")}, "\n  inputs", [q for q in g["inputs"] if q["p"] < .05][:14], "\n  strategies", [q for q in g["strategies"] if q["p"] < .05][:14], flush=True)
    return out


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "assess":
        raise SystemExit(__doc__)
    sys.stdout.reconfigure(encoding="utf-8")
    low_priority()
    assess(sys.argv[2])
