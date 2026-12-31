"""One strategy out of the entries of many traders, traded over the whole history; and why they earn where it does not.

    python -m strategy_audit.trader_rules why <directory>        (trader-why.json)
    python -m strategy_audit.trader_rules assess <directory>     (audit-trader-rules.json, trader-rules-trades.npz)
    python -m strategy_audit.trader_rules publish <directory>    (POSTGRES_DSN; ``trader_rules 1.0``)

Everything below was written before any result was seen.

LEARNING. Only positions opened since ``CUT`` (1 January 2026) teach; every trade before ``CUT`` is therefore one the rules have never seen, and
the results "2026" are those of the very months they were learned from: they show how a rule looks when it knows its time, not that it works.
Entries against control moments of the same trader (``run_traders.controls``), inputs of ``run_traders`` without the hour (controls share it).
Every trader weighs the same.
WHOM. ALL; LEAD (lead traders of OKX); EARN (his mean net result since ``CUT`` has t > 2: chosen by result, on purpose); SCALP, DAY, SWING by
median holding time.
MODELS. TREE: three questions, readable. BOOST: gradient boosting. Judged on traders they have not seen (five parts, AUC).
SIGNALS. Every half hour both sides are asked; a side enters when its score reaches the best 10 % (or 2 %) of the control moments, the higher score
wins. Market order at the next open, one position at a time.
EXITS, from the positions of the same people. MEDIAN: target at their median win, stop at their median loss. WIDE: upper quartiles of both. Both leave
after the time nine of ten positions were over. TIME: their median holding time, nothing else. PATIENT: target at the median win, no stop, a
week at most: losers are waited out.
JUDGEMENT as for all strategies (``evaluate.assess``): costs, funding, random entries, settings chosen on the past, all looks counted.

WHY. Per trader, then over traders: his own result; the same positions at the prices of our minutes; one minute later; with our costs; and what the
same sides and holding times brought at other days (the market of those months, no skill). LUCK: ``CAREERS`` careers of every trader with his
sides, holding times and costs at random moments of his own period: how many of them earn, and whether he beats 95 % of them
(Benjamini-Hochberg over traders). LASTING: does the first half of a trader's positions tell the second.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, run_traders as rt, stats, traders
from .books import low_priority
from .seconds import pace

STRATEGY = ("trader_rules", "1.0")
CUT = "2026-01-01"
WHOM, MODELS = ("ALL", "LEAD", "EARN", "SCALP", "DAY", "SWING"), ("TREE", "BOOST")
BEST, EXITS = {"10%": .9, "2%": .98}, ("median", "wide", "time", "patient")
DEFAULT, NOWHERE, WEEK = "10%/median", .95, 7 * 1440
CAREERS, FEWEST = 400, 30
CHECKS = ("learned_after_history", "fill_is_next_open", "exit_matches_prices", "result_adds_up")


def moves(p):
    """Price moves of the positions, to the trader's side."""
    return p[:, rt.SIDE] * (p[:, rt.OUT] / p[:, rt.PX] - 1)


def groups(who):
    """{name of WHOM: traders}."""
    out = {n: [] for n in WHOM}
    for key, (group, _, p) in who.items():
        hold, net = np.median(p[:, rt.LEAVE] - p[:, rt.ENTER]) / 3.6e6, p[:, rt.NET]
        out["ALL"].append(key)
        if group == "lead":
            out["LEAD"].append(key)
        if net.mean() / (net.std() / np.sqrt(len(net)) + 1e-12) > 2:
            out["EARN"].append(key)
        out["SCALP" if hold < 1 else "DAY" if hold < 24 else "SWING"].append(key)
    return out


def exits(positions):
    """{exit: (target, stop, minutes)} as fractions of the price; NaN: none. Every trader weighs the same: the median over traders."""
    def middle(f):
        v = [f(p) for p in positions]
        return float(np.nanmedian(v))

    def part(sign, q):
        def f(p):
            x = sign * moves(p)
            return np.quantile(x[x > 0], q) if (x > 0).any() else np.nan
        return middle(f)
    hold = lambda q: int(np.clip(middle(lambda p: np.quantile(p[:, rt.LEAVE] - p[:, rt.ENTER], q)) / data.MIN, 15, 2 * WEEK))          # noqa: E731
    return {"median": (part(1, .5), part(-1, .5), hold(.9)), "wide": (part(1, .75), part(-1, .75), hold(.9)),
            "time": (np.nan, np.nan, hold(.5)), "patient": (part(1, .5), np.nan, WEEK)}


def model_of(kind):
    if kind == "TREE":
        from sklearn.tree import DecisionTreeClassifier
        return DecisionTreeClassifier(max_depth=3, min_weight_fraction_leaf=.05, random_state=0)
    from sklearn.ensemble import HistGradientBoostingClassifier
    return HistGradientBoostingClassifier(max_iter=100, max_leaf_nodes=8, learning_rate=.05, l2_regularization=1., min_samples_leaf=50, random_state=0)


def weights(owner, real):
    """Every trader one, half of it on his entries, half on his controls."""
    w = np.zeros(len(owner))
    for k in np.unique(owner):
        for side in (True, False):
            q = (owner == k) & (real == side)
            w[q] = .5 / max(q.sum(), 1)
    return w * len(owner) / w.sum()


def strangers(kind, x, real, owner):
    """AUC on traders the model has not seen."""
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import GroupKFold
    w, score = weights(owner, real), np.zeros(len(real))
    folds = min(5, len(np.unique(owner)))
    for a, b in GroupKFold(folds).split(x, real, owner):
        score[b] = model_of(kind).fit(x[a], real[a], sample_weight=w[a]).predict_proba(x[b])[:, 1]
    return float(roc_auc_score(real, score, sample_weight=w))


def signals(grid, scores, bound):
    """(rows, sides) from {side: scores on the grid}: the higher score where one reaches the bound; no signal when both are equal."""
    a, b = scores[1], scores[-1]
    side = np.where(a > b, 1, np.where(b > a, -1, 0))
    yes = (side != 0) & (np.maximum(a, b) >= bound)
    return grid[yes], side[yes]


def traded(m, rows, side, way):
    goal, stop, hold = way
    px = m["o"][rows]
    return engine.simulate(m, rows, side, px * (1 - side * (stop if stop == stop else NOWHERE)), px * (1 + side * goal), np.full(len(rows), hold), floor=False, history=240)


def verify(m, tr, grid):
    """Every trade read again from the raw minutes with other code: {check: failures}."""
    from .run_known import _reread
    i, j, s = tr.entry, tr.exit, tr.side
    px, c = m["o"][i], engine.COSTS
    paid = np.cumsum(np.nan_to_num(m["funding"]) * m["o"])
    slip = c.slip_bps / 1e4
    fee = c.taker + slip + np.where(tr.reason == engine.TP, c.maker, c.taker + slip) * (1 + s * tr.gross) + s * (paid[j] - paid[i]) / px
    bad = {"fill_is_next_open": int((~np.isin(i, grid)).sum()), "result_adds_up": int((np.abs(tr.gross - fee - tr.net) > 1e-9).sum()),
           "exit_matches_prices": int(_reread(m["o"], m["h"], m["l"], m["c"], i, j, s, tr.reason, tr.gross, px * (1 - s * tr.stop_dist), px * (1 + s * tr.tp_dist), tr.hold)),
           "one_at_a_time": int((i[1:] <= j[:-1]).sum())}
    return {a: b for a, b in bad.items() if b}


def since(who, cut):
    """The traders with enough positions opened from ``cut`` on, only those positions."""
    out = {}
    for key, (group, seen, p) in who.items():
        p = p[p[:, rt.ENTER] >= cut]
        if len(p) >= rt.ENOUGH:
            out[key] = group, seen, p
    return out


def assess(directory):
    from .run_learning import known
    from .run_neural import settings_row
    m, rng, cut = data.load(directory), np.random.default_rng(rt.SEED), evaluate.ms(CUT)
    who = since(rt.chosen(traders.load(directory), int(m["t"][0]), int(m["t"][-1])), cut + 8 * data.DAY)
    keys, moments, sides, real, owner = list(who), [], [], [], []
    for k, key in enumerate(keys):
        p = who[key][2]
        enter = p[:, rt.ENTER].astype("i8")
        at, of = rt.controls(enter, rng, cut + 8 * data.DAY, int(m["t"][-1]))    # eight days: no input looks back before the cut
        moments += [enter, at]
        sides += [p[:, rt.SIDE], p[of, rt.SIDE]]
        real += [np.ones(len(enter), "?"), np.zeros(len(at), "?")]
        owner += [np.full(len(enter) + len(at), k)]
    moments, sides, real, owner = np.concatenate(moments), np.concatenate(sides).astype("i8"), np.concatenate(real), np.concatenate(owner)
    names, x = known(directory, m, np.searchsorted(m["t"], moments // data.MIN * data.MIN), sides)
    grid = np.arange(int(np.searchsorted(m["t"], m["t"][0] + 15 * data.DAY)), len(m["t"]) - 1, rt.STEP)
    table = {s: known(directory, m, grid, np.full(len(grid), s))[1] for s in (1, -1)}
    use = [k for k, n in enumerate(names) if n != "hour"]
    names, x, table = [names[k] for k in use], x[:, use], {s: v[:, use] for s, v in table.items()}
    fill = np.nan_to_num(np.nanmedian(x, axis=0))
    clean = lambda v: np.where(np.isfinite(v), v, fill)                          # noqa: E731
    x, table = clean(x), {s: clean(v) for s, v in table.items()}
    print(len(who), "traders,", int(real.sum()), "entries since", CUT, "|", len(grid), "half hours", flush=True)
    labels, most = stats.regimes(m), len(WHOM) * len(MODELS) * len(BEST) * len(EXITS)
    records, configs, save, failed, checked, learned = [], {}, {}, {}, 0, {}
    for whom, members in groups(who).items():
        q = np.isin(owner, [keys.index(k) for k in members])
        ways = exits([who[k][2] for k in members])
        for kind in MODELS:
            pace()
            name = f"TR_{whom}_{kind}"
            model = model_of(kind).fit(x[q], real[q], sample_weight=weights(owner[q], real[q]))
            control = model.predict_proba(x[q & ~real])[:, 1]
            scores = {s: model.predict_proba(table[s])[:, 1] for s in (1, -1)}
            learned[name] = {"traders": len(members), "entries": int(real[q].sum()), "auc_strangers": round(strangers(kind, x[q], real[q], owner[q]), 3),
                             "exits": {k: [None if a != a else round(float(a), 5) for a in v] for k, v in ways.items()}, "bounds": {}}
            if kind == "TREE":
                learned[name]["rule"] = rt.says(model, names)[1]
            v = {}
            for best, share in BEST.items():
                bound = float(np.quantile(control, share))
                learned[name]["bounds"][best] = round(bound, 4)
                rows, side = signals(grid, scores, bound)
                for way in EXITS:
                    tr = traded(m, rows, side, ways[way])
                    if len(tr):
                        v[f"{best}/{way}"] = tr
                        checked += len(tr)
                        for c, n in verify(m, tr, grid).items():
                            failed[f"{name}|{best}/{way}|{c}"] = n
            if DEFAULT not in v:
                records.append({"strategy": name, "verdict": None, "learned": learned[name]})
                continue
            kept = {}
            rec = evaluate.assess(m, name, v, DEFAULT, evaluate.TRIALS + most, labels, runs=20, keep=kept)
            rec["learned"] = learned[name]
            records.append(rec)
            configs[name] = [settings_row(m, k, t, evaluate.ms(evaluate.HOLDOUT)) for k, t in v.items()]
            periods = [(evaluate.ms(f["from"]), f["variant"]) for f in (rec.get("walk_forward") or {}).get("folds", [])]
            settings = list(v)
            for role, tr in kept.get(name, {}).items():
                when = m["t"][tr.entry]
                used = [DEFAULT] * len(tr) if role == "BASE" else [rec["holdout"]["variant"]] * len(tr) if role == "2026" else [next(k for lo, k in reversed(periods) if t >= lo) for t in when.tolist()]
                at = np.searchsorted(grid, tr.entry)
                score = np.where(tr.side > 0, scores[1][at], scores[-1][at])
                shown = np.where((tr.side > 0)[:, None], table[1][at], table[-1][at])
                save[f"{name}|{role}"] = np.column_stack([tr.entry, tr.exit, tr.side, tr.reason, tr.gross, tr.net, tr.stop_dist, tr.tp_dist, [settings.index(u) for u in used], score, shown]).astype("f8")
            save[f"{name}|settings"] = np.array(settings)
            save[f"{name}|years"] = np.array([[y, len(g), g.mean() * 1e4, n.mean() * 1e4] for tr in (v[DEFAULT],) for y in range(2020, 2027)
                                              for w in ((m["t"][tr.entry] >= evaluate.ms(f"{y}-01-01")) & (m["t"][tr.entry] < evaluate.ms(f"{y + 1}-01-01")),) if w.any() for g, n in ((tr.gross[w], tr.net[w]),)])
            print(evaluate.line(rec), "| AUC", learned[name]["auc_strangers"], flush=True)
    np.savez_compressed(Path(directory) / "trader-rules-trades.npz", names=np.array(names), **save)
    write(directory, "audit-trader-rules.json", {"records": records, "configs": configs, "checked": checked, "failed_checks": failed, "minutes_until": int(m["t"][-1]), "learned_since": CUT})
    print(checked, "trades read again; failed:", failed or "none", flush=True)


def write(directory, name, what):
    part = Path(directory) / (name + ".part")
    part.write_text(json.dumps(what, ensure_ascii=False, indent=1, default=lambda v: v.item()), encoding="utf-8")
    os.replace(part, Path(directory) / name)


# ------------------------------------------------------------------ why

def careers(m, p, rng, runs=CAREERS):
    """Mean net results of ``runs`` careers with the sides, holding times and costs of ``p`` at random moments of its period."""
    t, c = m["t"], m["c"]
    hold = np.maximum((p[:, rt.LEAVE] - p[:, rt.ENTER]) // data.MIN, 1).astype("i8")
    lo, hi = np.searchsorted(t, p[:, rt.ENTER].min()), np.searchsorted(t, p[:, rt.LEAVE].max())
    cost = np.clip(moves(p) - p[:, rt.NET] / 1e4, 0, .003)
    i = lo + (rng.random((runs, len(p))) * np.maximum(hi - lo - hold, 1)).astype("i8")
    return (p[:, rt.SIDE] * (c[np.minimum(i + hold, len(c) - 1)] / c[i] - 1) - cost).mean(1)


def spread(v, rng):
    v = np.asarray(v, "f8")
    v = v[np.isfinite(v)]
    if len(v) < 2:
        return {"traders": len(v)}
    low, high = np.quantile(np.median(rng.choice(v, (4000, len(v))), 1), (.025, .975))
    return {"traders": len(v), "median_bps": round(float(np.median(v)) * 1e4, 1), "ci": [round(float(low) * 1e4, 1), round(float(high) * 1e4, 1)], "mean_bps": round(float(v.mean()) * 1e4, 1)}


def why(directory):
    from scipy.stats import spearmanr
    m, rng = data.load(directory), np.random.default_rng(rt.SEED)
    who = rt.chosen(traders.load(directory), int(m["t"][0]), int(m["t"][-1]))
    row = lambda ms: np.searchsorted(m["t"], ms // data.MIN * data.MIN)                                # noqa: E731
    people = []
    for key, (group, _, p) in who.items():
        pace()
        enter, leave, s, net = p[:, rt.ENTER].astype("i8"), p[:, rt.LEAVE].astype("i8"), p[:, rt.SIDE], p[:, rt.NET] / 1e4
        c = m["c"]
        ours = s * (c[row(leave)] / c[row(enter)] - 1)
        late = s * (c[np.minimum(row(leave) + 1, len(c) - 1)] / c[row(enter) + 1] - 1)
        at, of = rt.controls(enter, rng, int(m["t"][0]), int(m["t"][-1]))
        end = np.minimum(row(at + leave[of] - enter[of]), len(c) - 1)
        other = s[of] * (c[end] / c[row(at)] - 1)
        chance = careers(m, p, rng)
        half = np.array_split(net, 2)
        won, lost = net[net > 0], net[net <= 0]
        people.append({"who": key, "group": group, "positions": len(p), "own_net": net.mean(), "own_gross": moves(p).mean(), "our_prices": ours.mean(), "minute_later": late.mean(),
                       "copy_net": np.nanmean(rt.copied(m, p, 1)), "other_days": other.mean() if len(other) else np.nan, "chance_earns": float((chance > 0).mean()),
                       "beaten": float((1 + (chance >= net.mean()).sum()) / (1 + len(chance))), "first": half[0].mean(), "second": half[1].mean(),
                       "won": float((net > 0).mean()), "win": np.median(won) if len(won) else np.nan, "loss": -np.median(lost) if len(lost) else np.nan, "worst": -net.min(), "usd": float((net * p[:, rt.USD]).sum())})
    steps = ("own_gross", "own_net", "our_prices", "minute_later", "copy_net", "other_days")
    good = rt.recognised([q["beaten"] for q in people])
    out = {"steps": {}, "careers": CAREERS}
    for name, test in (("all", lambda q: True), ("earning", lambda q: q["own_net"] > 0), ("losing", lambda q: q["own_net"] <= 0), ("lead", lambda q: q["group"] == "lead"), ("top", lambda q: q["group"] == "top"), ("other", lambda q: q["group"] == "other")):
        g = [q for q in people if test(q)]
        a, b = np.array([q["first"] for q in g]), np.array([q["second"] for q in g])
        r = spearmanr(a, b)
        out["steps"][name] = {k: spread([q[k] for q in g], rng) for k in steps} | {
            "traders": len(g), "earning": sum(q["own_net"] > 0 for q in g), "earning_by_chance": round(sum(q["chance_earns"] for q in g), 1),
            "better_than_chance": int(sum(x for x, q in zip(good, people) if test(q))), "below_5pct": sum(q["beaten"] <= .05 for q in g),
            "halves_rank_correlation": [round(float(r.statistic), 3), round(float(r.pvalue), 4)], "second_half_earns_after_good_first": [int(((a > 0) & (b > 0)).sum()), int((a > 0).sum())],
            "second_half_earns_after_bad_first": [int(((a <= 0) & (b > 0)).sum()), int((a <= 0).sum())],
            "won": round(float(np.median([q["won"] for q in g])), 3), "win_bps": round(float(np.nanmedian([q["win"] for q in g])) * 1e4, 1), "loss_bps": round(float(np.nanmedian([q["loss"] for q in g])) * 1e4, 1),
            "worst_in_wins": round(float(np.nanmedian([q["worst"] / q["win"] for q in g])), 1)}
    out["better"] = [{k: round(v, 5) if isinstance(v, float) else v for k, v in q.items() if k != "usd"} for x, q in zip(good, people) if x]
    write(directory, "trader-why.json", out)
    print(json.dumps(out, ensure_ascii=False, indent=1, default=lambda v: v.item()))


# ------------------------------------------------------------------ journal

def publish(directory, symbol="BTCUSDT"):
    from .publish_research import NOTIONAL, SHOWN, WHY, Store, number
    m = data.load(directory)
    found = json.loads((Path(directory) / "audit-trader-rules.json").read_text(encoding="utf-8"))
    if found["failed_checks"] or found["minutes_until"] != int(m["t"][-1]):
        raise SystemExit("failed checks or other minutes: nothing stored")
    with np.load(Path(directory) / "trader-rules-trades.npz") as f, Store(STRATEGY, symbol, m, replace=True) as store:
        names, told = f["names"].tolist(), {}
        shown = [(n, names.index(n)) for n in SHOWN if n in names]

        def rows():
            for number_, r in enumerate(found["records"]):
                name = r["strategy"]
                for role in ("BASE", "WF", "2026"):
                    if f"{name}|{role}" not in f.files:
                        continue
                    settings = f[f"{name}|settings"].tolist()
                    for i, j, s, reason, gross, net, sl, tp, used, score, *x in f[f"{name}|{role}"].tolist():
                        i, j, s, setting = int(i), int(j), int(s), settings[int(used)]
                        px, one = float(m["o"][i]), (number_ + 1) * 10_000_000 + i
                        told[one] = {"signal_ms": int(m["t"][i]), "side": s, "score": number(score, 3), "checks": list(CHECKS), "values": {n: number(x[k], 4) for n, k in shown}}
                        yield (f"{name}_{'BASE' if role == 'BASE' else 'WF'}", one, "30m", name.split("_")[1], px, store.at(i), "LONG" if s > 0 else "SHORT", store.at(i), px, NOTIONAL,
                               px * (1 + s * tp) if tp == tp else None, px * (1 - s * sl) if sl < NOWHERE - .01 else None, store.at(j), px * (1 + s * gross), WHY[int(reason)],
                               NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
        store.write(rows())
        store.explain(told.items())
        store.settings(found["records"], found["configs"])


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("why", "assess", "publish"):
        raise SystemExit(__doc__)
    sys.stdout.reconfigure(encoding="utf-8")
    low_priority()
    globals()[sys.argv[1]](sys.argv[2])
