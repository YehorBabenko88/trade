"""What price does at levels, with which confirmations, and three strategies on it.

    python -m strategy_audit.run_levels <directory>

Statistics and every choice use data before the sealed period; the sealed
period is looked at only for what was selected before it.
"""
from __future__ import annotations

import itertools
import json
import math
import sys
from pathlib import Path

import numpy as np

from . import books, data, engine, evaluate, levels as lv, publish, stats
from .evaluate import _bps

HOLD_BARS, HOLD_MAX = 96, 30 * 1440
LEAST = 200                              # events per combination
BUFFERS = (.25, 1.0)
BREAK_WITH = ("", "delta_with", "volume_spike", "delta_with+volume_spike", "large_trades", "higher_tf", "book_with", "wall_eaten",
              "liquidity_left", "delta_with+book_with")
FALSE_WITH = ("", "delta_with", "delta_against", "absorption", "volume_spike", "higher_tf", "book_with", "wall_pulled",
              "support_pulled", "iceberg")
RETEST_WITH = ("", "delta_with", "volume_low", "absorption", "higher_tf", "book_with", "wall_behind", "delta_with+book_with")
STRATEGIES = {"LEVEL_BREAKOUT": (lv.BREAK, BREAK_WITH), "LEVEL_FALSE_BREAKOUT": (lv.FALSE, FALSE_WITH),
              "LEVEL_RETEST": (lv.RETEST, RETEST_WITH)}


def stops(e, buffer=.25):
    """Behind the level after a break, behind the extreme otherwise; at least half an ATR and 18 bp away."""
    base = np.where(e["kind"] == lv.BREAK, e["level"], np.where(e["dir"] > 0, np.minimum(e["extreme"], e["level"]),
                                                              np.maximum(e["extreme"], e["level"])))
    px = e["close"]
    far = np.maximum(np.maximum((px - base) * e["dir"] + buffer * e["atr"], .5 * e["atr"]), 18e-4 * px)
    return px - e["dir"] * far


def holding(name):
    return min(HOLD_BARS * lv.FAMILIES[name][1], HOLD_MAX)


def cluster_t(block, x):
    """Mean of ``x`` and its standard error when the events of a block are one observation."""
    total, count = stats.day_blocks(block, x)
    n, mean = count.sum(), total.sum() / count.sum()
    k = len(total)
    return mean, math.sqrt(((total - mean * count) ** 2).sum() * k / max(k - 1, 1)) / n, k


def p_above(mean, se):
    return .5 * math.erfc(mean / se / math.sqrt(2)) if se > 0 else 1.0


def summary(tr, block, held, base_tp=None):
    n = len(tr)
    mean, se, k = cluster_t(block, tr.net)
    gross, gse, _ = cluster_t(block, tr.gross)
    tp = (tr.reason == engine.TP).astype("f8")
    share, sse, _ = cluster_t(block, tp)
    won = tr.exit[tp > 0] - tr.entry[tp > 0] + 1
    out = {"events": n, "blocks": k, "net_bps": _bps(mean), "net_ci": [_bps(mean - 1.96 * se), _bps(mean + 1.96 * se)],
           "gross_bps": _bps(gross), "gross_ci": [_bps(gross - 1.96 * gse), _bps(gross + 1.96 * gse)],
           "plus1_before_stop": round(share, 4), "plus1_ci": [round(share - 1.96 * sse, 4), round(share + 1.96 * sse, 4)],
           "mfe_pct": [round(float(x) * 100, 3) for x in np.quantile(tr.mfe, (.25, .5, .75))],
           "mae_pct": [round(float(x) * 100, 3) for x in np.quantile(tr.mae, (.25, .5, .75))],
           "minutes_to_plus1": [int(x) for x in np.quantile(won, (.25, .5, .75))] if len(won) else None,
           "p_net_above_0": p_above(mean, se)}
    known = held >= 0
    if known.any():
        out["held"] = round(float((held[known] == 1).mean()), 4)
    if base_tp is not None:
        out["p_plus1_differs"] = min(1.0, 2 * p_above(abs(share - base_tp), sse))
    return out


def event_statistics(m, L, tape, book):
    sealed = evaluate.ms(evaluate.HOLDOUT)
    rows, kept = [], {}
    for name, e in L.events.items():
        hold = holding(name)
        x = lv.features(L, tape, book, name)
        with np.errstate(invalid="ignore"):
            flags = {c: np.asarray(f(x), bool) if c not in lv.NEEDS_BOOK or book is not None else np.zeros(len(e["t"]), bool)
                     for c, f in lv.CONFIRMATIONS.items()}
        all_tr = engine.simulate(m, e["fill"], e["dir"], stops(e), np.full(len(e["t"]), np.nan), np.full(len(e["t"]), hold), overlap=True,
                                 history=engine.history(lv.FAMILIES[name][1]))
        for kind, label in enumerate(lv.KINDS):
            mine = e["kind"][all_tr.signal] == kind
            for period, when in (("dev", m["t"][all_tr.entry] < sealed - hold * data.MIN), ("sealed", m["t"][all_tr.entry] >= sealed)):
                tr = all_tr.take(mine & when)
                if len(tr) < 50:
                    continue
                block = m["t"][tr.entry] // max(data.DAY, hold * data.MIN)
                some = tr.take(np.sort(np.random.default_rng(1).permutation(len(tr))[:20_000]))
                r = np.random.default_rng(2)
                idx = np.sort(r.integers(tr.entry[0], tr.entry[-1] + 1, len(some)))
                px = m["o"][idx]
                rnd = engine.simulate(m, idx, some.side, px * (1 - some.side * some.stop_dist), px * (1 + some.side * some.tp_dist),
                                      some.hold, overlap=True, floor=False)
                random_tp = float((rnd.reason == engine.TP).mean())
                held = e["held"][tr.signal]
                f = {c: v[tr.signal] for c, v in flags.items()}
                sets = [()] + [(c,) for c in f] + list(itertools.combinations(f, 2))
                for s in sets:
                    ok = np.ones(len(tr), bool)
                    for c in s:
                        ok &= f[c]
                    if ok.sum() < (LEAST if period == "dev" else 30):
                        continue
                    row = {"level": name, "event": label, "with": "+".join(s), "period": period, "hold_minutes": hold,
                           "random_plus1": round(random_tp, 4), "random_net_bps": _bps(rnd.net.mean()),
                           **summary(tr.take(ok), block[ok], held[ok], random_tp)}
                    if period == "dev":
                        rows.append(row)
                    else:
                        kept[name, label, row["with"]] = {k: row[k] for k in ("events", "net_bps", "net_ci", "gross_bps", "plus1_before_stop")}
        print(name, len(rows), flush=True)
    for key in ("p_net_above_0", "p_plus1_differs"):
        for row, q in zip(rows, stats.benjamini_hochberg([r[key] for r in rows])):
            row["q" + key[1:]] = float(q)
    for row in rows:
        row["sealed"] = kept.get((row["level"], row["event"], row["with"]))
    return rows


def strategy_variants(m, L, tape, book, kind, choices):
    out = {}
    for name, e in L.events.items():
        mine = np.flatnonzero(e["kind"] == kind)
        x = lv.features(L, tape, book, name)
        hold = holding(name)
        for buffer in BUFFERS:
            stop = stops(e, buffer)
            raw = m["o"][np.minimum(e["fill"], len(m["t"]) - 1)]
            floor = engine.min_target(e["dir"], raw * (1 + e["dir"] * engine.COSTS.slip_bps / 1e4), stop, hold)
            goal = L.target(name, floor)
            for c in choices:
                ok = np.ones(len(mine), bool)
                for part in filter(None, c.split("+")):
                    if part in lv.NEEDS_BOOK and book is None:
                        ok[:] = False
                    else:
                        with np.errstate(invalid="ignore"):
                            ok &= np.asarray(lv.CONFIRMATIONS[part](x), bool)[mine]
                k = mine[ok]
                k = k[np.argsort(e["fill"][k], kind="stable")]
                out[f"{name}/{c or 'none'}/{buffer}"] = engine.simulate(m, e["fill"][k], e["dir"][k], stop[k], goal[k], np.full(len(k), hold),
                                                                         history=engine.history(lv.FAMILIES[name][1]))
    return out


def main(directory, what="all"):
    m = data.load(directory)
    labels = stats.regimes(m)
    L, tape = lv.Levels(m), lv.Tape(m)
    book = lv.Book(m, books.load(directory)) if any((Path(directory) / "book-minutes").glob("*.npz")) else None
    if what in ("all", "events"):
        rows = event_statistics(m, L, tape, book)
        (Path(directory) / "level-events.json").write_text(json.dumps(rows), encoding="utf-8")
        good = [r for r in rows if r["q_net_above_0"] <= .1]
        differ = [r for r in rows if r["q_plus1_differs"] <= .05]
        print(len(rows), "combinations; net above 0 after FDR:", len(good), "; +1 % share differs from random:", len(differ))
        for r in sorted(rows, key=lambda r: -r["net_bps"])[:12]:
            print({k: r[k] for k in ("level", "event", "with", "events", "net_bps", "net_ci", "gross_bps", "plus1_before_stop", "random_plus1", "q_net_above_0", "sealed")})
    if what in ("all", "strategies"):
        records, kept = [], {}
        for name, (kind, choices) in STRATEGIES.items():
            v = strategy_variants(m, L, tape, book, kind, choices)
            v = {k: t for k, t in v.items() if len(t)}
            rec = evaluate.assess(m, name, v, "swing_1h/none/0.25", evaluate.TRIALS, labels, runs=40, keep=kept)
            rec["each_timeframe"] = {k: evaluate.describe(m, t) for k, t in v.items() if k.endswith("/none/0.25")}
            records.append(rec)
            print(evaluate.line(rec), flush=True)
            for k, d in rec["each_timeframe"].items():
                print("   ", k, d["trades"], d["gross_bps"], d["net_bps"], d["net_ci"], d["exits"])
        publish.save(directory, kept)
        (Path(directory) / "audit-levels.json").write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:])
