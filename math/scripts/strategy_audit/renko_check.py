"""Is the best of ``more_methods`` (Renko on four hours) a law or the luckiest of many? Asked after its result was seen, so this
can only weaken it; the questions were written down before they were answered.

    python -m strategy_audit.renko_check <directory>          (renko-check.json)

1. bricks    the same rule with bricks of 0.5 to 2 ATR: a law does not live in one number
2. widths    bars of 2, 3, 6, 8 and 12 hours
3. shifts    bars of four hours that begin 1, 2 or 3 hours later: nothing true depends on where a bar begins
4. sides     longs and shorts apart, and each year: a rule that only follows a rising market is the market
5. entries   the same number of trades per side, with the same stops and targets, at random moments of the same months

Every row is the choice by the past (``evaluate.walk_forward``) over the settings of ``run_known`` and the sealed 2026.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, known as kn, more_methods as mm, run_known as rk, stats

BRICKS, WIDTHS, SHIFTS = (.5, .75, 1.0, 1.25, 1.5, 2.0), (120, 180, 360, 480, 720), (60, 120, 180)
RUNS = 300


def signals(x, brick):
    way = mm._renko(x.c, x.atr * brick)
    was = np.r_[0, way[:-1]]
    return x.both((way == 1) & (was == -1), (way == -1) & (was == 1))


def later(m, minutes):
    """The same minutes under a clock that is ``minutes`` slow: bars begin that much later."""
    return {**m, "t": m["t"] - minutes * data.MIN}


def measure(m, x, brick):
    v = {k: t for k, (t, _) in rk.variants(x.m, x, signals(x, brick)).items()}
    real = {k: t for k, t in v.items()}
    wf = evaluate.walk_forward(m, real, int(m["t"][-1]) + 1)
    a, b = wf["oos"], wf["holdout"]
    lo, hi = stats.ratio_interval(m["t"][a.exit] // data.DAY, a.net)
    return wf, {"trades": len(a), "net_bps": round(float(a.net.mean()) * 1e4, 1), "interval": [round(lo * 1e4, 1), round(hi * 1e4, 1)],
                "in_2026": [len(b), round(float(b.net.mean()) * 1e4, 1) if len(b) else None]}


def by(m, tr):
    """{part: [trades, mean in bp]}"""
    year = m["t"][tr.entry].astype("datetime64[ms]").astype("datetime64[Y]").astype(int) + 1970
    parts = {"long": tr.side > 0, "short": tr.side < 0, **{str(y): year == y for y in np.unique(year)}}
    return {k: [int(w.sum()), round(float(tr.net[w].mean()) * 1e4, 1)] for k, w in parts.items() if w.any()}


def chance(m, tr, runs=RUNS, seed=0):
    """Share of ``runs`` sets of entries at random minutes of the same months, sides and exits kept, that did as well."""
    month = m["t"].astype("datetime64[ms]").astype("datetime64[M]").astype("i8")
    lo, hi = np.searchsorted(month, month[tr.entry]), np.searchsorted(month, month[tr.entry], side="right")
    rng, out = np.random.default_rng(seed), []
    for _ in range(runs):
        i = rng.integers(lo, hi)
        k = np.argsort(i, kind="stable")
        px, s = m["o"][i[k]], tr.side[k]
        got = engine.simulate(m, i[k], s, px * (1 - s * tr.stop_dist[k]), px * (1 + s * tr.tp_dist[k]), tr.hold[k], overlap=True, floor=False)
        out.append(got.net.mean())
    out = np.array(out)
    return {"random_bps": round(float(out.mean()) * 1e4, 1), "best_random_bps": round(float(out.max()) * 1e4, 1), "p": round(float((np.sum(out >= tr.net.mean()) + 1) / (runs + 1)), 4)}


def main(directory):
    m = data.load(directory)
    x = kn.Frame(m, 240)
    out = {"bricks": {}, "widths": {}, "shifts": {}}
    for b in BRICKS:
        wf, out["bricks"][str(b)] = measure(m, x, b)
        if b == 1:
            out["parts"], out["chance"] = {"before_2026": by(m, wf["oos"]), "in_2026": by(m, wf["holdout"])}, {"before_2026": chance(m, wf["oos"]), "in_2026": chance(m, wf["holdout"])}
            out["settings"] = [f["variant"] for f in wf["folds"]] + [wf["holdout_variant"]]
    for w in WIDTHS:
        out["widths"][f"{w // 60}h"] = measure(m, kn.Frame(m, w), 1.0)[1]
    for s in SHIFTS:
        out["shifts"][f"+{s // 60}h"] = measure(m, kn.Frame(later(m, s), 240), 1.0)[1]
    (Path(directory) / "renko-check.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    for k, v in out.items():
        print(k)
        for a, b in (v.items() if isinstance(v, dict) else enumerate(v)):
            print("  ", a, b)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(sys.argv[1])
