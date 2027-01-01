"""The sphere, the "black holes" and pi in the strategy journal, so that Terminan draws them and the automatic search takes their entries.

    python -m strategy_audit.sphere_journal publish <directory>      (POSTGRES_DSN; ``phase_sphere 1.0``)

Needs ``<directory>/sphere`` of ``run_sphere <directory> --symbols BTCUSDT --grid full``. Two variants per hypothesis:
``<ID>_BASE`` (the first variant of its grid, whole history) and ``<ID>_WF`` (every month the variant chosen on the
past; in the sealed span the choice made before it). With each trade what was seen at the minute of the signal.
Simulation only.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import data, engine

STRATEGY = ("phase_sphere", "1.0")
CHECKS = ("signal_before_fill", "fill_is_next_open", "exit_matches_prices", "target_nets_1pct")
COLUMNS = ("entry", "exit", "side", "reason", "gross", "net", "stop_dist", "tp_dist", "about", "variant")


def seen(m, c, name, variant, rows):
    """{what: values} at the closes of the minutes ``rows``, the last ones before the fills."""
    if name.startswith("SPHERE"):
        cl = c["cloud"]
        return {"u": cl["u"][rows], "kappa": cl["spark_kappa"][rows]}
    if name.startswith("PI"):
        from math_backtest.research import candle_pi as cp
        part = variant.split("/")
        N = int(part[0][1:])
        dx, dy, _ = cp.steps(m["t"], m["o"], m["c"], m["v"], m["buy"], c["sig"], part[1] if name == "PI_1" else "unit")
        f = cp.rolling(dx, dy, N)
        return {"candles": np.full(len(rows), float(N)), "turn": f["phi_over_pi"][rows], "sinuosity": f["sinuosity"][rows]}
    return {}


def check(m, x):
    """Every trade once more against the minutes, without the simulator."""
    i, j, side = x["entry"], x["exit"], x["side"]
    if not ((j >= i) & (i > 0)).all() or not (m["t"][i] - m["t"][i - 1] == data.MIN).all():
        raise AssertionError("a trade without a stored minute of its signal")
    out = m["o"][i] * (1 + side * x["gross"])
    slack = 1e-9                                                             # the gross result holds no slippage
    low, high = np.minimum(m["l"][j], m["o"][j]), np.maximum(m["h"][j], m["o"][j])
    if not ((out >= low * (1 - slack)) & (out <= high * (1 + slack))).all():
        raise AssertionError("an exit at a price that the minute did not have")
    tp = x["reason"] == engine.TP
    if (x["net"][tp] < engine.COSTS.min_net - 1e-9).any():
        raise AssertionError("a target that nets less than the minimum")


def save(out, m, c, kept):
    """``kept``: {hypothesis: {role: [(variant, trades)]}} of ``sphere_hypotheses.protocol``."""
    arrays = {}
    for name, roles in kept.items():
        for role, parts in roles.items():
            names, tables, told = sorted({v for v, _ in parts}), [], []
            for variant, x in parts:
                if not len(x["net"]):
                    continue
                check(m, x)
                tables.append(np.column_stack([*(x[f].astype("f8") for f in COLUMNS[:-1]), np.full(len(x["net"]), float(names.index(variant)))]))
                told.append(seen(m, c, name, variant, x["entry"] - 1))
            if tables:
                key = f"{name}_{role}"
                arrays[key] = np.concatenate(tables)
                arrays[key + "|variants"] = np.array(names)
                for what in told[0]:
                    arrays[f"{key}|{what}"] = np.concatenate([t[what] for t in told])
    np.savez(Path(out) / "sphere-trades.npz", **arrays)


def numbers(x):
    """A description of ``protocol`` under the names the page knows."""
    return {**{k: x.get(k) for k in ("net_bps", "gross_bps", "net_ci")}, "trades": x.get("trades", 0), "win_rate": x.get("hit_rate")}


def record(r):
    out = {"strategy": r["id"], "verdict": r["verdict"], "what": r["what"]}
    if r.get("refused"):
        return {**out, "refused": r["refused"]}
    w = r.get("walk_forward") or {}
    each = r["each_variant_before_sealed"]
    return {**out, "whole_history": numbers(each[next(iter(each))]), "walk_forward": {**numbers(w), "dsr": w.get("dsr"), "mde_bps": w.get("mde_bps")},
            "holdout": {**numbers(r.get("holdout") or {}), "variant": (r.get("holdout") or {}).get("variant")}, "random_bps": w.get("random_control_net_bps"),
            "spa_p": r.get("spa_p"), "pbo": r.get("pbo"), "variants": r["variants"]}


def publish(directory, symbol="BTCUSDT"):
    from .moving_report import signal
    from .publish_research import NOTIONAL, Store, WHY, number
    home, m = Path(directory) / "sphere", data.load(directory)
    found = json.loads((home / "sphere-hypotheses.json").read_text(encoding="utf-8"))
    if found["meta"]["symbols"] != [symbol]:
        raise SystemExit("these results are of other symbols")
    records = [record(r) for r in found["result"]]
    configs = {r["id"]: [{"config": k, **numbers(x)} for k, x in r["each_variant_before_sealed"].items()] for r in found["result"] if not r.get("refused")}
    at = lambda i: datetime.fromtimestamp(int(m["t"][int(i)]) / 1000, timezone.utc)              # noqa: E731
    told = {}

    def rows():
        with np.load(home / "sphere-trades.npz") as z:
            for run in (k for k in z.files if "|" not in k):
                names = z[run + "|variants"]
                what = {k.split("|")[1]: z[k] for k in z.files if k.startswith(run + "|") and not k.endswith("|variants")}
                for n, (i, j, side, reason, gross, net, stop, goal, about, variant) in enumerate(z[run].tolist()):
                    i, px = int(i), float(m["o"][int(i)])
                    key = signal(run, "", int(m["t"][i]))
                    told[key] = {"signal_ms": int(m["t"][i]), "side": int(side), "setting": str(names[int(variant)]), "level": number(about, 9),
                                 "values": {k: number(v[n]) for k, v in what.items()}, "checks": list(CHECKS)}
                    yield (run, key, "1m", "SPHERE", about if np.isfinite(about) else px, at(i), "LONG" if side > 0 else "SHORT", at(i), px, NOTIONAL,
                           px * (1 + side * goal), px * (1 - side * stop), at(j), px * (1 + side * gross), WHY[int(reason)], NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
    with Store(STRATEGY, symbol, m, replace=True) as store:
        store.write(rows())
        store.explain(told.items())
        store.settings(records, configs)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) != 3 or sys.argv[1] != "publish":
        raise SystemExit(__doc__)
    from .books import low_priority
    low_priority()
    publish(sys.argv[2])
