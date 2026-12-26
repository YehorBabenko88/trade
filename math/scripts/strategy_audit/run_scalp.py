"""The four scalp generators on every minute since 2020: ``python -m strategy_audit.run_scalp <directory>``."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, publish, signals, stats

TIMEFRAMES = {"5m": 5, "15m": 15, "1h": 60, "4h": 240}
HOLDS = (24, 48, 96)             # bars
BUFFERS = (.25, 1.0)             # stop behind the structure, ATR
GENERATORS = {"SWEEP_RECLAIM": lambda b, step: signals.sweep_reclaim(b), "BREAKOUT_RETEST_VOLUME": signals.breakout_retest,
              "VOL_EXPANSION_CONTINUATION": lambda b, step: signals.expansion(b), "POC_RECLAIM": signals.poc_reclaim}


def variants(m, bars, name):
    out, counts = {}, {}
    for tf, minutes in TIMEFRAMES.items():
        b = bars[tf]
        s = GENERATORS[name](b, minutes * data.MIN)
        counts[tf] = {"signals": len(s), "share_of_bars": round(len(s) / len(b["t"]), 4)}
        for hold in HOLDS:
            for buffer in BUFFERS:
                stop, target, reach = signals.policy_exits(b, s, hold, buffer)
                out[f"{tf}/{hold}/{buffer}"] = engine.simulate(m, b["i1"][s.bar], s.side, stop, target,
                                                               np.full(len(s), hold * minutes), max_reach=reach)
    return out, counts


def main(directory, trials):
    m = data.load(directory)
    labels = stats.regimes(m)
    bars = {tf: data.resample(m, n) for tf, n in TIMEFRAMES.items()}
    records, kept = [], {}
    for name in GENERATORS:
        v, counts = variants(m, bars, name)
        for tf in TIMEFRAMES:                    # as implemented, one record per timeframe
            rec = {"strategy": f"{name}/{tf}", "default": f"{tf}/48/0.25", "whole_history": evaluate.describe(m, v[f"{tf}/48/0.25"], labels),
                   "random_control": evaluate.control(m, v[f"{tf}/48/0.25"], 40), "signals": counts[tf]}
            rec["verdict"] = evaluate.judge(rec)
            records.append(rec)
            print(evaluate.line(rec), flush=True)
        rec = evaluate.assess(m, name, v, "15m/48/0.25", trials, labels, runs=40, keep=kept)
        records.append(rec)
        print(evaluate.line(rec), flush=True)
    publish.save(directory, kept)
    out = Path(directory) / "audit-scalp.json"
    out.write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else evaluate.TRIALS)
