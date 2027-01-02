"""Replay fractal breakout and the countertrend inside bar across the chart timeframes."""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, known, price_action, run_known, stats
from .publish_research import NOTIONAL, WHY, Store
from .run_neural import settings_row


STRATEGY = ("pattern_timeframes", "1.0")
FRAMES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120,
          "4h": 240, "6h": 360, "12h": 720, "1d": 1440, "1w": data.WEEK_MIN}
METHODS = (
    ("FRACTAL", known.METHODS["FRACTAL_BREAK"], "confirm/own/1r"),
    ("INSIDE_AGAINST", price_action.METHODS["INSIDE_AGAINST"], "pullback/atr/flip"),
)
ROLES = ("BASE", "FIXED", "WF", "2026")


def keep_completed(m, tr, flip):
    """Keep exits backed by a stop, target, known reversal or complete holding horizon."""
    at_end = tr.exit == len(m["t"]) - 1
    partial = (tr.reason == engine.TIME) & at_end & (tr.exit != flip) & (tr.exit - tr.entry + 1 < tr.hold)
    return (tr.reason != engine.GAP) & ~partial


def expanded_metrics(m, tr):
    capital = np.r_[0, np.cumsum(tr.net * NOTIONAL)]
    return evaluate.describe(m, tr) | {
        "pnl_usdt_at_100_notional": float(capital[-1]),
        "realized_drawdown_usdt_at_100_notional": float(np.max(np.maximum.accumulate(capital) - capital)),
    }


def study(m):
    last = evaluate.ms(evaluate.HOLDOUT)
    probe = int(np.searchsorted(m["t"], last))
    prefix = {k: v[:probe] for k, v in m.items()}
    labels = stats.regimes(m)
    trials = evaluate.TRIALS + len(METHODS) * len(FRAMES) * len(run_known.ENTRIES) * len(run_known.STOPS) * len(run_known.TARGETS)
    for tf, width in FRAMES.items():
        frame, past = known.Frame(m, width), known.Frame(prefix, width)
        for key, detector, reference in METHODS:
            name = f"PT_{tf.upper()}_{key}"
            signal, early = detector(frame), detector(past)
            for field in ("i", "side", "stop", "goal", "points"):
                assert np.array_equal(signal[field][signal["i"] < past.n], early[field], equal_nan=True), (name, field)
            change = run_known.turning(frame, signal)
            variants, indices, unfinished = {}, {}, {}
            for setting, (tr, ids) in run_known.variants(m, frame, signal).items():
                flip = change[ids] + 1 if setting.endswith("/flip") else -1
                complete = keep_completed(m, tr, flip)
                tr, ids = tr.take(complete), ids[complete]
                mismatch = run_known.verify(m, frame, signal, tr, ids, setting, change)
                if mismatch:
                    raise ValueError(f"{name}/{setting}: {mismatch}")
                reversed_at_open = (tr.exit == change[ids] + 1) if setting.endswith("/flip") else np.zeros(len(tr), bool)
                assert (tr.exit[:-1] + (~reversed_at_open[:-1]) <= tr.entry[1:]).all(), (name, setting)
                variants[setting], indices[setting] = tr, dict(zip(tr.entry.tolist(), ids.tolist()))
                unfinished[setting] = int((~complete).sum())
            base = run_known.DEFAULT
            record = {"strategy": name, "timeframe": tf, "default": base, "reference": reference,
                      "bars": frame.n, "signals": len(signal["i"]), "variants": len(variants),
                      "cutoff_ms": int(m["t"][-1]), "verdict": stats.VERDICTS[2]}
            kept = {}
            if base in variants:
                record |= evaluate.assess(m, name, variants, base, trials, labels, runs=20, keep=kept)
                kept = kept[name]
                record["whole_history"] |= expanded_metrics(m, variants[base])
                if "2026" in kept:
                    record["holdout"] |= expanded_metrics(m, kept["2026"])
            if reference in variants:
                kept["FIXED"] = variants[reference]
                record["fixed_history"] = expanded_metrics(m, variants[reference])
                record["fixed_2026"] = expanded_metrics(m, variants[reference].take(m["t"][variants[reference].entry] >= last))
            record["unfinished"] = unfinished
            configs = [settings_row(m, setting, tr, last) if len(tr) else
                       {"config": setting, "trades": 0, "net_bps": None, "sealed_trades": 0, "sealed_bps": None}
                       for setting, tr in variants.items()]
            print(name, record["signals"], record.get("whole_history", {}).get("trades", 0), record["verdict"], flush=True)
            yield record, configs, kept, indices, signal, frame


def rows_for(store, record, kept, indices, signal, frame, number, explain=False):
    folds = [(evaluate.ms(f["from"]), f["variant"]) for f in (record.get("walk_forward") or {}).get("folds", [])]
    for role, tr in kept.items():
        for i, j, side, why, gross, net, sl, tp in zip(tr.entry, tr.exit, tr.side, tr.reason, tr.gross, tr.net, tr.stop_dist, tr.tp_dist):
            stamp = int(store.m["t"][i])
            setting = (record["default"] if role == "BASE" else record["reference"] if role == "FIXED" else
                       record["holdout"]["variant"] if role == "2026" else next(k for at, k in reversed(folds) if stamp >= at))
            one = (number * len(ROLES) + ROLES.index(role) + 1) * 10**13 + stamp
            if explain:
                sig = indices[setting][int(i)]
                bar = int(signal["i"][sig])
                yield one, {"signal_ms": int(store.m["t"][frame.close_row[bar]]) + data.MIN,
                            "setting": setting, "setup": record["strategy"], "side": int(side),
                            "checks": ["signal_before_fill", "fill_is_next_open", "exit_matches_prices", "result_adds_up"]}
            else:
                px = float(store.m["o"][i])
                yield (f"{record['strategy']}_{role}", one, record["timeframe"], "PATTERN", px, store.at(i),
                       "LONG" if side > 0 else "SHORT", store.at(i), px, NOTIONAL,
                       px * (1 + side * float(tp)) if np.isfinite(tp) else None, px * (1 - side * float(sl)),
                       store.at(j), px * (1 + side * float(gross)), WHY[why], NOTIONAL * float(gross),
                       NOTIONAL * float(gross - net), NOTIONAL * float(net))


def main(directory, path):
    m = data.load(directory)
    if not (np.diff(m["t"]) == data.MIN).all():
        raise ValueError("the archive contains a missing minute")
    path = Path(path)
    records, configs = [], {}
    with Store(STRATEGY, "BTCUSDT", m, replace=True) as outer:
        outer.cur.execute("SELECT pg_advisory_xact_lock(%s)", (0x5054544653,))
        for number, (record, settings, kept, indices, signal, frame) in enumerate(study(m)):
            records.append(record)
            configs[record["strategy"]] = settings
            # PostgreSQL COPY appends to each transaction's temporary staging table.
            outer.write(rows_for(outer, record, kept, indices, signal, frame, number))
            outer.explain(rows_for(outer, record, kept, indices, signal, frame, number, explain=True))
        outer.settings(records, configs)
    path.write_text(json.dumps({"first_ms": int(m["t"][0]), "last_ms": int(m["t"][-1]), "minutes": len(m["t"]),
                                "records": records, "configs": configs}, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    with path.with_suffix(".csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(["strategy", "timeframe", "role", "setting", "trades", "net_bps", "win_rate", "ci_low_bps", "ci_high_bps", "pnl_usdt_at_100_notional", "drawdown_usdt_at_100_notional"])
        for record in records:
            for part, setting in (("whole_history", record["default"]), ("fixed_history", record["reference"]), ("fixed_2026", record["reference"]),
                                  ("walk_forward", "walk_forward"), ("holdout", (record.get("holdout") or {}).get("variant"))):
                row = record.get(part) or {}
                low, high = row.get("net_ci", (None, None))
                writer.writerow([record["strategy"], record["timeframe"], part, setting, row.get("trades", 0), row.get("net_bps"),
                                 row.get("hit_rate"), low, high, row.get("pnl_usdt_at_100_notional"), row.get("realized_drawdown_usdt_at_100_notional")])


if __name__ == "__main__":
    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument("directory")
    arguments.add_argument("output_json")
    parsed = arguments.parse_args()
    main(parsed.directory, parsed.output_json)
