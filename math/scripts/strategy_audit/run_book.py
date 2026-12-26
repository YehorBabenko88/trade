"""The five order book and level templates (``research.book_strategies``) on every replayed day.

    python -m strategy_audit.run_book features <directory> [processes]
    python -m strategy_audit.run_book assess <directory>

Signal, target and stop come from the product's own chains on bars, tape, levels
and the minute rows of ``strategy_audit.books``; the trades are made on minutes
like those of every other strategy of the audit. An entry whose template finds
no level for the target or no place for the stop is skipped, as in the protocol.
"""
from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE), str(HERE.parent / "python")]

from strategy_audit import books, data, engine, evaluate, publish, stats  # noqa: E402

TIMEFRAMES = {"5m": 5, "15m": 15, "1h": 60}
HOLDING = {"5m": 144, "15m": 96, "1h": 72}
DAYS = 24
SYMBOL = "BTCUSDT"


def documents(tf):
    from math_backtest.research.book_strategies import TEMPLATES, strategy
    from math_backtest.research.strategy_spec import normalize_spec
    for name in TEMPLATES:
        for liquidity in ("wall", "band"):
            if name == "density_bounce_level" and liquidity == "band":
                continue
            for side in ("long", "short"):
                yield f"{name}/{liquidity}/{side}", normalize_spec(strategy(name, side, timeframe=tf, liquidity=liquidity,
                                                                           max_holding_bars=HOLDING[tf])).document()


def _book_rows(directory, lo, hi):
    from math_research_methods import typesys as T
    out = []
    for day in range(lo // data.DAY, (hi - 1) // data.DAY + 1):
        f = Path(directory) / "book-minutes" / f"{np.datetime64(day, 'D')}.npz"
        if f.exists():
            with np.load(f) as z:
                columns, rows = [str(c) for c in z["columns"]], z["rows"]
            keep = [k for k, c in enumerate(columns) if c == "t" or c in T.BOOK_FEATURE_FIELDS]
            out += [{columns[k]: (int(r[k]) if columns[k] == "t" else None if r[k] != r[k] else float(r[k])) for k in keep} for r in rows]
    return out


def chunk(directory, tf, first_day):
    import psutil
    from math_backtest.market_store import Candle
    from math_backtest.research import experiment_protocol as ep, full_history
    while psutil.cpu_percent(1) > books.CPU_LIMIT:
        time.sleep(4)
    out = Path(directory) / "book-templates" / f"{tf}-{first_day}.npz"
    lo, hi = first_day * data.DAY, (first_day + DAYS) * data.DAY
    rows = _book_rows(directory, lo, hi)
    if out.exists() or not rows:
        return out.name, 0
    docs = list(documents(tf))
    with np.load(Path(directory) / f"book-bars-{tf}.npz") as z:
        b = {k: z[k] for k in z.files}
    step = TIMEFRAMES[tf] * data.MIN
    first, last = np.searchsorted(b["t"], (lo, hi))
    a = max(0, first - max(full_history.warmup_bars(d) for _, d in docs))
    d = ep.SymbolData(SYMBOL, [Candle(SYMBOL, tf, int(b["t"][i]), *(float(b[k][i]) for k in "ohlcv")) for i in range(a, last)], step)
    d.tape = {int(b["t"][i]): (float(b["buy"][i]), float(b["sell"][i]), int(b["n"][i])) for i in range(a, last) if np.isfinite(b["n"][i])}
    d.book_features = rows
    found = []
    for k, (name, doc) in enumerate(docs):
        series = {f["id"]: ep.compute_features(d, None, [f])[ep.feature_key(f)] for f in doc["features"]}
        if "sig" in series:
            on = [v is not None and v > .5 for v in series["sig"]]
        else:                        # the plain level touch; its imbalance is kept as a value
            on = [v is not None and v > .5 for v in series["touch"]]
        for i in range(first - a, last - a):
            if on[i]:
                found.append([k, d.t[i], *(np.nan if series[f][i] is None else series[f][i] for f in ("tp", "sl")),
                              np.nan if series.get("imb", [None] * len(d))[i] is None else series["imb"][i]])
    seen = sum(1 for r in ep.chain_sources(d, None)["BookFeatures"][1][first - a:] if r is not None)
    np.savez(f"{out}.{os.getpid()}.npz", rows=np.array(found, "f8").reshape(-1, 5), names=np.array([n for n, _ in docs]), bars=seen)
    os.replace(f"{out}.{os.getpid()}.npz", out)
    return out.name, len(found)


def features(directory, processes=4):
    books.low_priority()
    m = data.load(directory)
    (Path(directory) / "book-templates").mkdir(exist_ok=True)
    for tf, n in TIMEFRAMES.items():
        np.savez(Path(directory) / f"book-bars-{tf}.npz", **data.resample(m, n))
    end = int(m["t"][-1]) // data.DAY + 1
    del m
    start = evaluate.ms("2023-01-18") // data.DAY
    with ProcessPoolExecutor(processes, initializer=books.low_priority) as pool:
        for f in as_completed([pool.submit(chunk, str(directory), tf, d) for d in range(start, end, DAYS) for tf in TIMEFRAMES]):
            print(*f.result(), flush=True)


def found_signals(directory):
    """({template: {"timeframe/liquidity": [(side, rows)]}}, {timeframe: bars with a book, (timeframe, "b"): bars})."""
    found, bars = {}, {}
    for tf in TIMEFRAMES:
        with np.load(Path(directory) / f"book-bars-{tf}.npz") as z:
            b = {k: z[k] for k in z.files}
        for f in sorted((Path(directory) / "book-templates").glob(f"{tf}-*.npz")):
            with np.load(f) as z:
                bars[tf] = bars.get(tf, 0) + int(z["bars"])
                for k, name in enumerate(z["names"]):
                    found.setdefault(str(name), {}).setdefault(tf, []).append(z["rows"][z["rows"][:, 0] == k])
        found = {k: {t: (np.concatenate(v) if isinstance(v, list) else v) for t, v in x.items()} for k, x in found.items()}
        bars[tf, "b"] = b
    merged = {}
    for name, by_tf in found.items():
        template, liquidity, side = name.split("/")
        for tf, x in by_tf.items():
            merged.setdefault(template, {}).setdefault(f"{tf}/{liquidity}", []).append((1 if side == "long" else -1, x))
    return merged, bars


def trades(m, template, key, both, bars):
    """(signals found, trades, signal bars) of one template on one timeframe and liquidity."""
    tf = key.split("/")[0]
    b = bars[tf, "b"]
    rows = np.concatenate([np.c_[np.full(len(x), s), x] for s, x in both])
    if template == "level_imbalance_filter":
        # The protocol fits the 0.6 / 0.4 quantiles per fold; here: the imbalance leans to the trade.
        rows = rows[np.isfinite(rows[:, 5]) & (rows[:, 5] * rows[:, 0] > 0)]
    found = len(rows)
    rows = rows[np.argsort(rows[:, 2], kind="stable")]
    rows = rows[np.isfinite(rows[:, 3]) & np.isfinite(rows[:, 4])]
    i = np.searchsorted(b["t"], rows[:, 2])
    side, px = rows[:, 0].astype("i8"), b["c"][i]
    tr = engine.simulate(m, b["i1"][i], side, px * (1 - side * rows[:, 4] / 1e4), px * (1 + side * rows[:, 3] / 1e4),
                         np.full(len(i), HOLDING[tf] * TIMEFRAMES[tf]), history=engine.history(TIMEFRAMES[tf]))
    return found, tr, i


def assess(directory):
    m = data.load(directory)
    labels = stats.regimes(m)
    merged, bars = found_signals(directory)
    records, kept = [], {}
    for template, sets in merged.items():
        v, signals = {}, {}
        for key, both in sets.items():
            signals[key], v[key], _ = trades(m, template, key, both, bars)
        v = {k: t for k, t in v.items() if len(t)}
        if not v:
            records.append({"strategy": template, "whole_history": {"trades": 0}, "signals": signals, "verdict": stats.VERDICTS[2]})
            continue
        rec = evaluate.assess(m, template, v, "5m/wall" if "5m/wall" in v else next(iter(v)), evaluate.TRIALS, labels, runs=40, keep=kept)
        rec.update(signals=signals, bars_with_book={k: n for k, n in bars.items() if isinstance(k, str)},
                   each_variant={k: evaluate.describe(m, t) for k, t in v.items()})
        records.append(rec)
        print(evaluate.line(rec), flush=True)
        for k, d in rec["each_variant"].items():
            print("   ", k, signals[k], d["trades"], d["gross_bps"], d["net_bps"], d["net_ci"], d["exits"])
    publish.save(directory, kept)
    (Path(directory) / "audit-book.json").write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    if sys.argv[1] == "features":
        features(sys.argv[2], *(int(x) for x in sys.argv[3:4]))
    else:
        assess(sys.argv[2])
