"""What the contexts add to the triggers of ``price_action``, and whether its best strategies survive among their neighbours.
Written before any result of the suite was looked at.

    python -m strategy_audit.price_check adds <directory>     (price-adds.json)
    python -m strategy_audit.price_check best <directory>     (price-best.json; after ``run_price report``)
    python -m strategy_audit.price_check table <directory>    (the default setting by trigger, context and bars; only shows, chooses nothing)

ADDS. Per bars and context: the move in the direction of the signal 4, 16 and 64 bars after all triggers together, with the
context less without it (one trigger and side count once per bar), before 2026 and in it; and per trigger the same move alone.
The errors come from resampled days; corrected for all rows together (Benjamini-Hochberg). Costs are not in it: a taker's way
in and out costs about 15 bp.

BEST. The ``BEST`` strategies whose walk-forward has the highest lower bound of its interval, each asked:
    sizes     all distances in ATR times 0.8, 0.9, 1.1 and 1.25: a law does not live in one number
    shifts    bars that begin a quarter, a half and three quarters of a bar later: nothing true depends on where a bar begins
    parts     longs and shorts apart, and each year
    chance    the same trades per side, stops and targets at random moments of the same months
``holds`` is true only when every neighbour stays above zero before 2026, both sides and 2026 do too, and chance is under 5 %.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np

from . import data, evaluate, known as kn, price_action as pa, run_known as rk, stats
from .renko_check import by, chance, later

BEST, SIZES, SHIFTS, RUNS = 8, (.8, .9, 1.1, 1.25), (.25, .5, .75), 300


def adds(directory):
    m = data.load(directory)
    sealed, rows = evaluate.ms(evaluate.HOLDOUT), []
    for frame, width in rk.FRAMES.items():
        x = kn.Frame(m, width)
        found = {(t, c): pa.signals(x, t, c) for t in pa.TRIGGERS for c in pa.CONTEXTS}
        code = {t: k for k, t in enumerate(pa.TRIGGERS)}
        whole = {t: found[t, "ANY"] for t in pa.TRIGGERS}
        i, s = (np.concatenate([z[k] for z in whole.values()]) for k in ("i", "side"))
        which = np.concatenate([np.full(len(z["i"]), code[t]) for t, z in whole.items()])
        for k in rk.HORIZONS:
            y = rk.moves(x, k)[i] * s
            t = x.t[i]
            old, new = np.isfinite(y) & (t + k * width * data.MIN < sealed), np.isfinite(y) & (t >= sealed)
            for name in pa.TRIGGERS:
                w = which == code[name]
                one = rk.mean_and_p(t[old & w] // data.DAY, y[old & w])
                if one:
                    rows.append({"frame": frame, "trigger": name, "bars": k, "signals": int((old & w).sum()), "bps": round(one[0] * 1e4, 1), "error": round(one[1] * 1e4, 1), "p": one[2],
                                 "in_2026": round(float(y[new & w].mean()) * 1e4, 1) if (new & w).any() else None})
            for c in pa.CONTEXTS:
                if c == "ANY":
                    continue
                inside = np.concatenate([np.isin(z["i"], found[name, c]["i"]) for name, z in whole.items()])
                a, b = (rk.mean_and_p(t[old & w] // data.DAY, y[old & w]) for w in (inside, ~inside))
                if a and b:
                    gap, se = a[0] - b[0], math.hypot(a[1], b[1])
                    rows.append({"frame": frame, "context": c, "bars": k, "signals": int((old & inside).sum()), "with": round(a[0] * 1e4, 1), "without": round(b[0] * 1e4, 1), "difference": round(gap * 1e4, 1),
                                 "error": round(se * 1e4, 1), "p": math.erfc(abs(gap / se) / math.sqrt(2)) if se > 0 else 1.0,
                                 "in_2026": round(float(y[new & inside].mean() - y[new & ~inside].mean()) * 1e4, 1) if (new & inside).any() and (new & ~inside).any() else None})
        print(frame, "read", flush=True)
    for r, q in zip(rows, stats.benjamini_hochberg([r["p"] for r in rows])):
        r["q"], r["p"] = round(float(q), 4), round(r["p"], 5)
    (Path(directory) / "price-adds.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")
    print(len(rows), "questions;", sum(r["q"] <= .05 for r in rows), "at q 0.05")
    for r in sorted(rows, key=lambda r: r["p"])[:30]:
        print(r)


def measure(m, x, trigger, context, size=1.0):
    v = {k: t for k, (t, _) in rk.variants(x.m, x, pa.signals(x, trigger, context, size)).items()}
    wf = evaluate.walk_forward(m, v, int(m["t"][-1]) + 1) if v else None
    if wf is None:                                          # too few trades to choose by the past: a neighbour that does not hold
        return None, {"trades": 0, "net_bps": None, "in_2026": [0, None]}
    a, b = wf["oos"], wf["holdout"]
    return wf, {"trades": len(a), "net_bps": round(float(a.net.mean()) * 1e4, 1) if len(a) else None, "in_2026": [len(b), round(float(b.net.mean()) * 1e4, 1) if len(b) else None]}


def holds(row):
    near = [q["net_bps"] for k in ("sizes", "shifts") for q in row[k].values()] + [row["itself"]["net_bps"], row["itself"]["in_2026"][1]] + [row["parts"].get(s, [0, None])[1] for s in ("long", "short")]
    return all(v is not None and v > 0 for v in near) and row["chance"]["p"] < .05


def best(directory):
    m = data.load(directory)
    found = json.loads((Path(directory) / "audit-price.json").read_text(encoding="utf-8"))["records"]
    found = [r for r in found if (r.get("walk_forward") or {}).get("net_ci") and r["walk_forward"]["net_ci"][0] is not None]
    out, frames = {}, {}
    for r in sorted(found, key=lambda r: -r["walk_forward"]["net_ci"][0])[:BEST]:
        _, frame, trigger, context = r["strategy"].split("_")
        width = rk.FRAMES[frame]
        if frame not in frames:
            frames[frame] = kn.Frame(m, width), {s: kn.Frame(later(m, int(s * width)), width) for s in SHIFTS}
        x, late = frames[frame]
        wf, itself = measure(m, x, trigger, context)
        row = {"itself": itself, "interval": r["walk_forward"]["net_ci"], "sizes": {str(k): measure(m, x, trigger, context, k)[1] for k in SIZES}, "shifts": {f"+{k}": measure(m, y, trigger, context)[1] for k, y in late.items()},
               "parts": by(m, wf["oos"]), "chance": chance(m, wf["oos"], runs=RUNS)}
        row["holds"] = holds(row)
        out[r["strategy"]] = row
        print(r["strategy"], json.dumps(row), flush=True)
    (Path(directory) / "price-best.json").write_text(json.dumps(out, indent=1), encoding="utf-8")


def table(directory):
    records = json.loads((Path(directory) / "audit-price.json").read_text(encoding="utf-8"))["records"]
    for part in (2, 3, 1):
        groups = {}
        for r in records:
            groups.setdefault(r["strategy"].split("_")[part], []).append(r)
        print("name, trades, net bp, gross bp, positive by the past, chosen by the past")
        for name, rows in sorted(groups.items(), key=lambda g: -np.average([r["whole_history"]["net_bps"] for r in g[1]], weights=[r["whole_history"]["trades"] for r in g[1]])):
            w = [r["whole_history"]["trades"] for r in rows]
            past = [r["walk_forward"]["net_bps"] for r in rows if r.get("walk_forward")]
            print(name, sum(w), *(round(float(np.average([r["whole_history"][k] for r in rows], weights=w)), 1) for k in ("net_bps", "gross_bps")), sum(v > 0 for v in past), len(past))


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("adds", "best", "table"):
        raise SystemExit(__doc__)
    {"adds": adds, "best": best, "table": table}[sys.argv[1]](sys.argv[2])
