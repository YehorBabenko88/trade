"""One-bar forecast templates of the protocol and the orchestrator, and the bar micro agents, on all history.

    python -m strategy_audit.run_templates features <directory> [processes]
    python -m strategy_audit.run_templates assess <directory>

The features are computed by the product's own code (``experiment_protocol.
compute_features``) in chunks with the warm-up of ``full_history``. A template
is a linear regression of the next bar's return on its feature: fitted again
every half year on everything before (less an embargo of two bars), traded when
the forecast exceeds ``min_edge_bps``, held for one bar. The micro agents
(``grid.micro_agents``) are fed bar by bar; their tokens are entries.

These are statistics of what the price does after an event, NOT strategies: a
position is held for a fixed number of bars, without a take-profit and with a stop
that only guards against ruin, so ``exit_policy`` does not apply. Every record
says so (``kind``), and none of it is published as trades of a strategy.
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
for p in (HERE, HERE.parent / "python", HERE.parents[1] / "grid"):
    sys.path.insert(0, str(p))

from strategy_audit import books, data, engine, evaluate, stats  # noqa: E402

TIMEFRAMES = {"15m": 15, "1h": 60, "4h": 240}
EDGES = (0.0, 2.0, 5.0, 10.0)
HOLDS = (1, 4, 16)
CHUNK = 6000
TOKENS = {"MICRO_UP": 1, "MICRO_DOWN": -1, "VOLUME_UP": 1, "VOLUME_DOWN": -1, "DELTA_UP": 1, "DELTA_DOWN": -1}
SYMBOL = "BTCUSDT"
KIND = "event_statistics"
RUIN_STOP = .9                   # not a strategy's stop: see above


def specs(tf):
    import run_strategy_survey as survey
    from math_backtest.research.strategy_spec import normalize_spec
    return [(name, normalize_spec(raw).document()) for name, raw in survey.series_specs(SYMBOL, tf) + survey.orchestrator_specs(SYMBOL, tf)]


def _bars(directory, tf):
    f = Path(directory) / f"bars-{tf}.npz"
    with np.load(f) as z:
        return {k: z[k] for k in z.files}


def chunk(directory, tf, first):
    import psutil
    from math_backtest.market_store import Candle
    from math_backtest.research import experiment_protocol as ep, full_history
    while psutil.cpu_percent(1) > books.CPU_LIMIT:
        time.sleep(4)
    out = Path(directory) / "templates" / f"{tf}-{first:07d}.npz"
    got = {}
    if out.exists():                      # an earlier run may lack a method that was refused then
        with np.load(out) as z:
            got = {k: z[k] for k in z.files}
    todo = [(name, doc) for name, doc in specs(tf) if name not in got]
    if not todo:
        return str(out.name)
    b = _bars(directory, tf)
    step = TIMEFRAMES[tf] * data.MIN
    last = min(first + CHUNK, len(b["t"]))
    data_for = {}
    for name, doc in todo:
        warm = full_history.warmup_bars(doc)
        a = max(0, first - warm)
        if a not in data_for:
            d = ep.SymbolData(SYMBOL, [Candle(SYMBOL, tf, int(b["t"][i]), *(float(b[k][i]) for k in "ohlcv")) for i in range(a, last)], step)
            d.tape = {int(b["t"][i]): (float(b["buy"][i]), float(b["sell"][i]), int(b["n"][i])) for i in range(a, last) if np.isfinite(b["n"][i])}
            data_for[a] = d
        values = next(iter(ep.compute_features(data_for[a], None, doc["features"]).values()))
        got[name] = np.array([np.nan if v is None else v for v in values[first - a:]], "f8")
    np.savez(f"{out}.{os.getpid()}.npz", **got)
    os.replace(f"{out}.{os.getpid()}.npz", out)
    return str(out.name)


def features(directory, processes=4):
    books.low_priority()
    m = data.load(directory)
    (Path(directory) / "templates").mkdir(exist_ok=True)
    jobs = []
    for tf, n in TIMEFRAMES.items():
        f = Path(directory) / f"bars-{tf}.npz"
        if not f.exists():                          # the chunks belong to these bars: written once
            np.savez(f, **data.resample(m, n))
        jobs += [(tf, k) for k in range(0, len(_bars(directory, tf)["t"]), CHUNK)]
    del m
    with ProcessPoolExecutor(processes, initializer=books.low_priority) as pool:
        for f in as_completed([pool.submit(chunk, str(directory), *j) for j in jobs]):
            print(f.result(), flush=True)


def forecast_side(x, r, t, edge):
    """Side per bar from regressions fitted only on earlier half years. ``r[i]``: return of the
    bar AFTER ``i`` in bp. NaN features and gaps do not trade."""
    side = np.zeros(len(x), "i8")
    ok = np.isfinite(x) & np.isfinite(r)
    marks = [evaluate.ms(f"{y}-{mo}-01") for y in range(2020, 2100) for mo in ("01", "07")]
    marks = [k for k in marks if t[0] + 270 * data.DAY <= k <= t[-1]] + [int(t[-1]) + 1]
    for lo, hi in zip(marks[:-1], marks[1:]):
        train = ok & (t < lo - 2 * (t[1] - t[0]))
        if train.sum() < 200:
            continue
        a, b = x[train], r[train]
        v = a.var()
        if not v > 0:
            continue
        slope = ((a - a.mean()) * (b - b.mean())).mean() / v
        now = np.isfinite(x) & (t >= lo) & (t < hi)
        f = b.mean() + slope * (x[now] - a.mean())
        side[now] = np.where(np.abs(f) > edge, np.sign(f), 0)
    return side


def bar_trades(m, b, side, minutes):
    k = np.flatnonzero(side)
    s = side[k]
    px = b["c"][k]
    return engine.simulate(m, b["i1"][k], s, px * (1 - RUIN_STOP * s), np.full(len(k), np.nan), np.full(len(k), minutes), floor=False,
                           history=engine.history(int(b["t"][1] - b["t"][0]) // data.MIN))


def agent_events(b):
    from grid.micro_agents import DeltaAgent, MicrostructureConsensus, VolumeAgent
    step = int(b["t"][1] - b["t"][0])
    delta, volume, consensus = DeltaAgent(), VolumeAgent(), MicrostructureConsensus(max_age_ms=step, min_agents=2)
    out = {k: [] for k in TOKENS}
    for i, (t, buy, sell) in enumerate(zip(b["t"].tolist(), b["buy"].tolist(), b["sell"].tolist())):
        if buy != buy:
            continue
        d = delta.update(SYMBOL, t + step, buy - sell, buy + sell)
        v = volume.update(SYMBOL, t + step, buy + sell, buy - sell)
        consensus.update(d)
        c = consensus.update(v)
        for sig, name in ((d, "DELTA"), (v, "VOLUME")):
            if sig.state == "EXCITED" and sig.direction:
                out[f"{name}_{'UP' if sig.direction > 0 else 'DOWN'}"].append(i)
        if c["candidate"] and c["direction"]:
            out["MICRO_UP" if c["direction"] > 0 else "MICRO_DOWN"].append(i)
    return {k: np.array(v, "i8") for k, v in out.items()}


def assess(directory):
    m = data.load(directory)
    labels = stats.regimes(m)
    records, forecast, agents = [], {}, {}
    for tf, n in TIMEFRAMES.items():
        b = _bars(directory, tf)
        parts = [np.load(f) for f in sorted((Path(directory) / "templates").glob(f"{tf}-*.npz"))]
        r = np.r_[np.log(b["c"][1:] / b["c"][:-1]) * 1e4, np.nan]
        r[:-1][np.diff(b["t"]) != n * data.MIN] = np.nan
        if len({frozenset(p.files) for p in parts}) != 1:
            raise SystemExit(f"{tf}: chunks with different methods; run features again")
        for name in parts[0].files:
            x = np.concatenate([p[name] for p in parts])
            for edge in EDGES:
                tr = bar_trades(m, b, forecast_side(x, r, b["t"], edge), n)
                if len(tr):
                    forecast.setdefault(name, {})[f"{tf}/{edge:g}"] = tr
        for token, at in agent_events(b).items():
            for hold in HOLDS:
                side = np.zeros(len(b["t"]), "i8")
                side[at] = TOKENS[token]
                tr = bar_trades(m, b, side, n * hold)
                if len(tr):
                    agents.setdefault(f"micro:{token}", {})[f"{tf}/{hold}"] = tr
    for name, v in {**forecast, **agents}.items():
        default = next((k for k in ("1h/0", "1h/1") if k in v), next(iter(v)))
        rec = dict(evaluate.assess(m, name, v, default, evaluate.TRIALS, labels, runs=20), kind=KIND)
        rec["each_variant"] = {k: {f: evaluate.describe(m, t).get(f) for f in ("trades", "gross_bps", "net_bps", "net_ci")} for k, t in v.items()}
        records.append(rec)
        print(evaluate.line(rec), flush=True)
    (Path(directory) / "audit-templates.json").write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    if sys.argv[1] == "features":
        features(sys.argv[2], *(int(x) for x in sys.argv[3:4]))
    else:
        assess(sys.argv[2])
