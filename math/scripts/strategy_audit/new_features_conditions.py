"""The condition search (``conditions.search``) of every strategy with the sphere, mirror, gravity and pi
features added to the usual ones. ``conditions.py`` is not changed: ``search`` takes any {feature: values}.

    python -m strategy_audit.new_features_conditions <directory> [--symbols A,B] [--out DIR] [--only TEXT] [--grid full]

Trades and the usual features come from ``run_conditions`` (every signal is a trade, overlap allowed);
the new features are read at the minute BEFORE the fill row:

* ``sphere_u`` (law of the radius), ``sphere_resultant``, ``sphere_kappa``, ``sphere_log_energy``,
  ``sphere_radial_velocity``, ``sphere_compressed`` (energy below its past 20 % quantile);
* ``sphere_explosion_with`` (+1 / -1: the last explosion of the last 240 minutes was on the trade's side /
  against it, 0 none), ``sphere_minutes_since_explosion``, ``sphere_mforecast_with`` (the M forecast of
  that explosion's next 240 minutes in sigma, turned to the trade);
* ``sphere_tr_local`` (Ramsey-Rothman TR(1) over the day before), ``sphere_leverage_local`` (gamma(1));
* ``gravity_level_r`` (distance to the nearest volume-profile level in sigma sqrt(240), + when the level
  is on the trade's way), ``gravity_level_mass``, ``gravity_liq_r`` (the same for the OI liquidation proxy);
* ``pi_phi_mod_pi``, ``pi_sinuosity``, ``pi_rayleigh`` (N = 60, unit lengths), ``pi_minutes_since_halfturn``.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parents[1]
for p in (HERE, HERE.parents[1] / "grid"):          # math_backtest: the installed SDK, as run_conditions
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from math_backtest.research import candle_pi as cp             # noqa: E402
from math_backtest.research import level_gravity as lg         # noqa: E402
from math_backtest.research import phase_sphere as ps          # noqa: E402

from strategy_audit import conditions as cs, levels as lv, run_conditions as rc   # noqa: E402
from strategy_audit import run_sphere                                             # noqa: E402

NEW = ("sphere_u", "sphere_resultant", "sphere_kappa", "sphere_log_energy", "sphere_radial_velocity", "sphere_compressed",
       "sphere_explosion_with", "sphere_minutes_since_explosion", "sphere_mforecast_with", "sphere_tr_local",
       "sphere_leverage_local", "gravity_level_r", "gravity_level_mass", "gravity_liq_r", "pi_phi_mod_pi", "pi_sinuosity",
       "pi_rayleigh", "pi_minutes_since_halfturn")
HORIZON = 240


class Minutewise:
    """Per-minute series of one symbol from which the features at any row are read."""

    def __init__(self, m, c, g):
        self.m, self.c = m, c
        t = m["t"]
        cl = c["cloud"]
        self.series = {"sphere_u": cl["u"], "sphere_resultant": cl["resultant"], "sphere_kappa": cl["kappa"],
                       "sphere_log_energy": np.log(cl["energy"]), "sphere_radial_velocity": cl["radial_velocity"]}
        lim = ps.past_quantile(t, cl["energy"], .2)
        with np.errstate(invalid="ignore"):
            self.series["sphere_compressed"] = np.where(np.isfinite(lim), (cl["energy"] < lim).astype("f8"), np.nan)
        z = ps.clip_z(c["z"])
        a, b = ps.gamma_series(z, 1)
        self.series["sphere_tr_local"] = np.r_[np.nan, ps.last_mean(np.nan_to_num(b - a), 1440)]
        self.series["sphere_leverage_local"] = np.r_[np.nan, ps.last_mean(np.nan_to_num(a), 1440)]
        rows, side, _ = c["explosions"]
        self.ex_rows, self.ex_side = rows, side
        P, Q = ps.paths(c["lp"], c["sig"], rows, HORIZON, g["forecast"]["main_gap"])
        f, _ = ps.predictors(rows, side, P, Q, HORIZON, g["forecast"]["least_events"])
        self.ex_forecast = f["m_mirror"][:, -1] if len(rows) else np.zeros(0)
        dx, dy, _ = cp.steps(t, m["o"], m["c"], m["v"], m["buy"], c["sig"], "unit")
        pr = cp.rolling(dx, dy, 60)
        self.series["pi_phi_mod_pi"], self.series["pi_sinuosity"], self.series["pi_rayleigh"] = pr["phi_mod_pi"], pr["sinuosity"], pr["rayleigh_2theta"]
        a = np.abs(pr["phi_over_pi"])
        with np.errstate(invalid="ignore"):
            self.halfturn = np.flatnonzero((a >= 1) & (np.r_[np.inf, a[:-1]] < 1))
        self.levels = c["levels"]

    def at(self, fill, side):
        """Features for trades filled at rows ``fill`` with ``side``: values of row fill - 1."""
        i = np.asarray(fill, "i8") - 1
        side = np.asarray(side, "f8")
        ok = i >= 0
        out = {}
        for k, v in self.series.items():
            out[k] = np.where(ok, v[np.maximum(i, 0)], np.nan)
        j = np.searchsorted(self.ex_rows, i, side="right") - 1
        has = (j >= 0)
        jj = np.maximum(j, 0)
        since = np.where(has, i - self.ex_rows[jj], np.nan) if len(self.ex_rows) else np.full(len(i), np.nan)
        recent = has & (since <= HORIZON) if len(self.ex_rows) else np.zeros(len(i), bool)
        out["sphere_minutes_since_explosion"] = since
        out["sphere_explosion_with"] = np.where(recent, self.ex_side[jj] * side, 0.0) if len(self.ex_rows) else np.zeros(len(i))
        out["sphere_mforecast_with"] = np.where(recent, self.ex_forecast[jj] * side, np.nan) if len(self.ex_rows) else np.full(len(i), np.nan)
        k = np.searchsorted(self.halfturn, i, side="right") - 1
        out["pi_minutes_since_halfturn"] = np.where(k >= 0, i - self.halfturn[np.maximum(k, 0)], np.nan) if len(self.halfturn) else np.full(len(i), np.nan)
        out.update(self._levels(i, side))
        return out

    def _levels(self, i, side):
        known, price, mass, kind = self.levels
        t, c, sig = self.m["t"], self.m["c"], self.c["sig"]
        res = {"gravity_level_r": np.full(len(i), np.nan), "gravity_level_mass": np.full(len(i), np.nan),
               "gravity_liq_r": np.full(len(i), np.nan)}
        if not len(known):
            return res
        order = np.argsort(known, kind="stable")
        known, price, mass, kind = known[order], price[order], mass[order], kind[order]
        for n, (row, s) in enumerate(zip(i, side)):
            if row < 0 or not np.isfinite(sig[row]):
                continue
            k = np.searchsorted(known, t[row], side="right")
            if not k:
                continue
            lo = np.searchsorted(known, known[k - 1])
            L, M_, Kd = price[lo:k], mass[lo:k], kind[lo:k]
            r = np.log(L / c[row]) / (sig[row] * math.sqrt(HORIZON))
            for kd, name in ((lg.HVN, "gravity_level_r"), (lg.LIQ, "gravity_liq_r")):
                q = Kd == kd
                if not q.any():
                    continue
                j = np.argmin(np.abs(r[q]))
                res[name][n] = abs(r[q][j]) * (1 if np.sign(r[q][j]) == s else -1)
                if kd == lg.HVN:
                    res["gravity_level_mass"][n] = M_[q][j]
        return res


def strategies(mk):
    out = []
    for gen in rc.GENERATORS:
        for tf in rc.SCALP_TF:
            out.append((f"{gen}/{tf}", lambda gen=gen, tf=tf: rc.scalp(mk, gen, tf)))
    for name in lv.FAMILIES:
        for kind, label in rc.KINDS.items():
            out.append((f"{label}/{name}", lambda name=name, kind=kind: rc.level(mk, name, kind)))
    return out


def main(argv):
    directory = argv[0]
    opts = dict(zip(argv[1::2], argv[2::2]))
    symbols = opts.get("--symbols", ",".join(run_sphere.SYMBOLS)).split(",")
    out = Path(opts.get("--out", Path(directory) / "sphere" / "conditions"))
    out.mkdir(parents=True, exist_ok=True)
    only = opts.get("--only")
    g, _ = run_sphere.grid(opts.get("--grid", ""))
    cfg = cs.Config(holdout_from_ms=run_sphere.evaluate.ms(g["split"]["holdout_from"]), runs=200)
    places = {s: run_sphere.place(directory, s, symbols) for s in symbols}
    markets = {s: rc.Market(p, s) for s, p in places.items() if (p / "minutes.npz").exists()}
    extra = {s: Minutewise(mk.m, run_sphere.prepare(mk.m, g), g) for s, mk in markets.items()}
    names = [n for n, _ in strategies(next(iter(markets.values())))]
    summary = []
    for name in names:
        if only and not any(x in name for x in only.split(",")):
            continue
        target = out / f"{rc.safe(name)}.json"
        if target.exists():
            summary.append(json.loads(target.read_text(encoding="utf-8"))["summary_line"])
            continue
        packs = []
        for s, mk in markets.items():
            fn = dict(strategies(mk))[name]
            p = fn()
            if not p:
                continue
            fill = np.searchsorted(mk.m["t"], p["entry"])
            p["X"].update(extra[s].at(fill, p["X"]["side"]))
            packs.append(p)
        if not packs:
            continue
        tr = cs.TradeSet(np.concatenate([p["entry"] for p in packs]), np.concatenate([p["exit"] for p in packs]),
                         np.concatenate([p["net"] for p in packs]))
        keys = set.intersection(*(set(p["X"]) for p in packs))
        X = {k: np.concatenate([np.asarray(p["X"][k], "f8") for p in packs]) for k in keys}
        rec = cs.search(tr, X, cfg, sources=next(iter(markets.values())).sources)
        uses = lambda key: any(n in key for n in NEW)
        pos = [r for r in rec.get("positive", []) if r.get("passes")]
        neg = [r for r in rec.get("negative", []) if r.get("passes")]
        line = {"strategy": name, "trades": len(tr), "verdict": rec.get("verdict"), "conditions_tested": rec.get("conditions_tested"),
                "positive_passing": len(pos), "positive_with_new": sum(uses(r["key"]) for r in pos),
                "negative_passing": len(neg), "negative_with_new": sum(uses(r["key"]) for r in neg),
                "best_positive": pos[0]["key"] if pos else None, "best_positive_net_bps": pos[0]["net_bps"] if pos else None,
                "worst_negative": neg[0]["key"] if neg else None, "worst_negative_net_bps": neg[0]["net_bps"] if neg else None,
                "chosen_with_new_share": _share_new(rec, uses), "holdout": (rec.get("holdout") or None) and "opened"}
        rec["summary_line"] = line
        target.write_text(json.dumps(run_sphere._f(rec), ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        summary.append(line)
        print(json.dumps(run_sphere._f(line), ensure_ascii=False), flush=True)
    (out / "summary.json").write_text(json.dumps(run_sphere._f(summary), ensure_ascii=False, indent=1), encoding="utf-8")


def _share_new(rec, uses):
    keys = [p["key"] for f in rec.get("folds", []) for side in ("chosen_up", "chosen_down") for p in f.get(side, [])]
    return round(sum(uses(k) for k in keys) / len(keys), 3) if keys else None


if __name__ == "__main__":
    main(sys.argv[1:])
