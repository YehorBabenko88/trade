"""The phase sphere, the mirror M, the symmetry catalogue, level gravity and the candle projection.

    python -m strategy_audit.run_sphere <directory> [--symbols A,B] [--parts a,b] [--out DIR] [--grid full|full2021] [--records DIR]

``<directory>/<SYMBOL>/minutes.npz`` as written by ``strategy_audit.bybit_cache`` (or ``data export``); for a
single symbol also ``<directory>/minutes.npz``. ``--grid full``: the split of the whole history (sphere_grid_full.json);
``full2021``: walk-forward from 2021, 2025 and 2026 sealed, and the order book (sphere_grid_full2021.json). ``--records``: where
``book-minutes`` and ``outside`` of BTCUSDT lie (default: the directory of its minutes).
Parts (default: all): ``symmetry`` (catalogue and attacks), ``forecast`` (H-M out of sample),
``reverse`` (the audit's strategies on the forward, T and M series), ``gravity`` (levels as masses),
``pi`` (the candle projection), ``book`` (accretion, evaporation, forced closings; needs a grid with ``book_checks``),
``hypotheses`` (B1-B3, G1-G3, PI_1, PI_2 through the protocol).
Each part writes ``<out>/sphere-<part>.json``; ``sphere_report`` turns them into docs/PHASE-SPHERE.md.
Research only: no order is ever sent (trading_authorized = false).
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

# math_backtest comes from the installed SDK (reinstall the math package after pulling), never from
# math/python: an audit command must not shadow the SDK (tests/test_audit_import_boundary.py).
HERE = Path(__file__).resolve().parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from math_backtest.research import candle_pi as cp            # noqa: E402
from math_backtest.research import level_gravity as lg        # noqa: E402
from math_backtest.research import phase_sphere as ps         # noqa: E402

from strategy_audit import data, engine, evaluate, levels as lv, signals, stats   # noqa: E402

GRID_FILE = Path(__file__).with_name("sphere_grid.json")
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "DOGEUSDT", "XRPUSDT")
PARTS = ("symmetry", "forecast", "reverse", "gravity", "pi", "book", "hypotheses")
AUTHORITY = {"trading_authorized": False, "execution_authority": False}


def grid(name=""):
    raw = (GRID_FILE.with_name(f"sphere_grid_{name}.json") if name else GRID_FILE).read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()[:16]


def _f(x, nd=4):
    if isinstance(x, dict):
        return {k: _f(v, nd) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_f(v, nd) for v in x]
    if isinstance(x, (np.floating, float)):
        return None if not math.isfinite(float(x)) else round(float(x), nd)
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, np.bool_):
        return bool(x)
    if isinstance(x, np.ndarray):
        return _f(x.tolist(), nd)
    return x


# ------------------------------------------------------------------ the state of a symbol

def prepare(m, g):
    t = m["t"]
    r = ps.returns(t, m["c"])
    X, z, sig = ps.state(t, m["c"], m["buy"], m["sell"], m["v"])
    sp = ps.sphere(t, X)
    cl = ps.cloud(sp, X)
    f = g["forecast"]
    ex = ps.explosions(t, cl, f["q_lo"], f["q_hi"], g["sphere"]["hold_compression"], g["sphere"]["declust"])
    from strategy_audit import sphere_symmetry as sy
    flow = sy.flow_events(m, X, z, sig)
    levels = lg.profile_levels(t, m["poc"], m["v"], m["c"], m.get("oi"), m["buy"] - m["sell"])
    gravity = {K: lg.samples(t, m["o"], m["h"], m["l"], m["c"], sig, levels, K=K) for K in (60, 240)}
    return {"r": r, "X": X, "z": z, "sig": sig, "sphere": sp, "cloud": cl, "explosions": ex, "flow": flow,
            "levels": levels, "gravity": gravity, "lp": np.log(np.asarray(m["c"], "f8"))}


# ------------------------------------------------------------------ forecast (H-M)

def part_forecast(markets, cache, g):
    f = g["forecast"]
    out = {"horizons": {}, "events": {}}
    for sym in markets:
        rows, side, kap = cache[sym]["explosions"]
        out["events"][sym] = {"explosions": int(len(rows)), "up": int((side > 0).sum()), "down": int((side < 0).sum()),
                              "n_eff_240": ps.effective_count(rows, 240)}
    for gap in f["m_gap"]:
        for K in f["horizons"]:
            pool = {k: [] for k in ("P", "naive", "p_mirror", "m_mirror", "zero", "an_plain", "an_aug", "side", "t")}
            for sym, m in markets.items():
                c = cache[sym]
                rows, side, _ = c["explosions"]
                if len(rows) < 30:
                    continue
                P, Q = ps.paths(c["lp"], c["sig"], rows, K, gap)
                fc, _ = ps.predictors(rows, side, P, Q, K, f["least_events"])
                Y = c["sphere"]["e"][rows] * c["sphere"]["rho"][rows, None]
                fc["an_plain"] = ps.analogue(rows, side, Y, P, Q, K, f["analogue_bandwidth"], False, f["least_events"])
                fc["an_aug"] = ps.analogue(rows, side, Y, P, Q, K, f["analogue_bandwidth"], True, f["least_events"])
                pool["P"].append(P)
                for k in ("naive", "p_mirror", "m_mirror", "zero", "an_plain", "an_aug"):
                    pool[k].append(fc[k])
                pool["side"].append(side)
                pool["t"].append(m["t"][rows])
            if not pool["P"]:
                continue
            o = np.argsort(np.concatenate(pool["t"]), kind="stable")
            P = np.concatenate(pool["P"])[o]
            side = np.concatenate(pool["side"])[o]
            F = {k: np.concatenate(pool[k])[o] for k in ("naive", "p_mirror", "m_mirror", "zero", "an_plain", "an_aug")}
            ok = np.isfinite(P).all(1)
            for k in F:
                ok &= np.isfinite(F[k]).all(1)
            L = {k: ps.losses(P[ok], F[k][ok]) for k in F}
            res = {"events": int(ok.sum()), "up": int((side[ok] > 0).sum()), "down": int((side[ok] < 0).sum())}
            res["mse"] = {k: float(np.mean(v[0])) for k, v in L.items()}
            res["sign_hit"] = {k: float(np.nanmean(v[1])) for k, v in L.items() if k != "zero"}
            dm = {}
            for a, b in (("naive", "m_mirror"), ("zero", "m_mirror"), ("p_mirror", "m_mirror"), ("zero", "naive"),
                         ("an_plain", "an_aug"), ("zero", "an_aug"), ("naive", "an_aug")):
                s, p, n = ps.diebold_mariano(L[a][0], L[b][0])
                dm[f"{b}_vs_{a}"] = {"dm": s, "p": p, "n": n}
            res["diebold_mariano"] = dm
            for sd, name in ((1, "up"), (-1, "down")):
                k = side[ok] == sd
                res[f"mse_{name}"] = {kk: float(np.mean(v[0][k])) for kk, v in L.items()}
                s, p, n = ps.diebold_mariano(L["naive"][0][k], L["m_mirror"][0][k])
                res[f"dm_m_vs_naive_{name}"] = {"dm": s, "p": p, "n": n}
            out["horizons"][f"gap{gap}/K{K}"] = res
    # the picture: mean path after explosions up against the M-reading of the paths before explosions down
    K = max(f["horizons"])
    for gap in f["m_gap"]:
        Ps, Qs, sides = [], [], []
        for sym in markets:
            c = cache[sym]
            rows, side, _ = c["explosions"]
            P, Q = ps.paths(c["lp"], c["sig"], rows, K, gap)
            Ps.append(P)
            Qs.append(Q)
            sides.append(side)
        P, Q, side = np.concatenate(Ps), np.concatenate(Qs), np.concatenate(sides)
        pic = {}
        for name, A in (("after_up", P[side > 0]), ("m_of_before_down", Q[side < 0]), ("after_down", P[side < 0]),
                        ("m_of_before_up", Q[side > 0])):
            A = A[np.isfinite(A).all(1)]
            se = A.std(0) / math.sqrt(max(len(A), 1))
            pic[name] = {"n": int(len(A)), "mean": A.mean(0) if len(A) else [], "lo": A.mean(0) - 1.96 * se if len(A) else [],
                         "hi": A.mean(0) + 1.96 * se if len(A) else []}
        out[f"picture_gap{gap}"] = pic
    return out


# ------------------------------------------------------------------ strategies on the forward, T and M series

class _Mk:
    def __init__(self, m, name):
        self.m, self.name = m, name
        self._bars, self._days, self._L = {}, None, None

    def bars(self, minutes):
        if minutes not in self._bars:
            self._bars[minutes] = data.resample(self.m, minutes)
        return self._bars[minutes]

    @property
    def days(self):
        if self._days is None:
            self._days = signals.day_profiles(self.m)
        return self._days

    @property
    def L(self):
        if self._L is None:
            self._L = lv.Levels(self.m)
        return self._L


REVERSE_SCALP = ("15m", "1h")
REVERSE_LEVELS = ("swing_1h", "swing_4h", "period_4h", "period_1d")


def audit_strategies(mk):
    """{name: Trades} of the audit's scalp generators and level strategies with their default settings
    (``run_conditions``: hold 48 bars, buffer .25 ATR), one position at a time."""
    from strategy_audit import run_levels
    from strategy_audit.run_scalp import GENERATORS
    out = {}
    tfm = {"5m": 5, "15m": 15, "1h": 60, "4h": 240}
    for gen in GENERATORS:
        for tf in REVERSE_SCALP:
            minutes = tfm[tf]
            b = mk.bars(minutes)
            s = GENERATORS[gen](b, minutes * data.MIN, mk.days)
            if not len(s):
                continue
            stop, target, reach = signals.policy_exits(b, s, 48, .25)
            out[f"{gen}/{tf}"] = engine.simulate(mk.m, b["i1"][s.bar], s.side, stop, target, np.full(len(s), 48 * minutes),
                                                 max_reach=reach, history=engine.history(minutes))
    m, L = mk.m, mk.L
    names = {lv.BREAK: "LEVEL_BREAKOUT", lv.FALSE: "LEVEL_FALSE_BREAKOUT", lv.RETEST: "LEVEL_RETEST", lv.BOUNCE: "LEVEL_BOUNCE"}
    for fam in REVERSE_LEVELS:
        e = L.events[fam]
        hold = run_levels.holding(fam)
        stop = run_levels.stops(e, .25)
        raw = m["o"][np.minimum(e["fill"], len(m["t"]) - 1)]
        floor = engine.min_target(e["dir"], raw * (1 + e["dir"] * engine.COSTS.slip_bps / 1e4), stop, hold)
        goal = L.target(fam, floor)
        for kind, nm in names.items():
            mine = np.flatnonzero((e["kind"] == kind) & (e["fill"] < len(m["t"])))
            if not len(mine):
                continue
            mine = mine[np.argsort(e["fill"][mine], kind="stable")]
            out[f"{nm}/{fam}"] = engine.simulate(m, e["fill"][mine], e["dir"][mine], stop[mine], goal[mine], np.full(len(mine), hold),
                                                 history=engine.history(lv.FAMILIES[fam][1]))
    return out


def part_reverse(markets):
    series = {"вперёд": lambda m: m, "T (время назад, знак тот же)": ps.time_market, "M (график назад)": ps.mirror_market}
    pooled = {}
    for sym, m in markets.items():
        for label, f in series.items():
            mm = f(m)
            mk = _Mk(mm, sym)
            for name, tr in audit_strategies(mk).items():
                d = pooled.setdefault(name, {}).setdefault(label, {"net": [], "gross": [], "day": []})
                d["net"].append(tr.net)
                d["gross"].append(tr.gross)
                d["day"].append(mm["t"][tr.exit] // data.DAY + 100_000 * list(markets).index(sym))
            print("reverse", sym, label, flush=True)
    out = {}
    for name, by in pooled.items():
        out[name] = {}
        for label, d in by.items():
            net, gross, day = (np.concatenate(d[k]) for k in ("net", "gross", "day"))
            lo, hi = stats.ratio_interval(day, net) if len(net) else (math.nan, math.nan)
            out[name][label] = {"trades": int(len(net)), "net_bps": float(net.mean() * 1e4) if len(net) else None,
                                "gross_bps": float(gross.mean() * 1e4) if len(net) else None, "net_ci": [lo * 1e4, hi * 1e4]}
    return out


# ------------------------------------------------------------------ gravity

def _logit(Xm, y, iters=30, ridge=1e-6):
    w = np.zeros(Xm.shape[1])
    for _ in range(iters):
        p = 1 / (1 + np.exp(-Xm @ w))
        W = p * (1 - p)
        H = Xm.T @ (Xm * W[:, None]) + ridge * np.eye(len(w))
        w = w + np.linalg.solve(H, Xm.T @ (y - p))
    return w


def _design(r, lm):
    return np.column_stack([np.ones(len(r)), r, r * r, np.sqrt(r), lm, lm * r])


R_BINS = ((0, .5), (.5, 1), (1, 1.5), (1.5, 2), (2, 3), (3, 4))


def gravity_analysis(markets, cache, K, runs=100, seed=0):
    out = {}
    for kind, kname in ((lg.HVN, "HVN"), (lg.LIQ, "LIQ (прокси по OI)")):
        S = {}
        for j, sym in enumerate(markets):
            s = cache[sym]["gravity"][K]
            k = s["kind"] == kind
            for col, v in s.items():
                S.setdefault(col, []).append(v[k])
            S.setdefault("day", []).append(markets[sym]["t"][s["row"][k].astype("i8")] // data.DAY + 100_000 * j)
            rr = s["row"][k].astype("i8")
            lp = cache[sym]["lp"]
            S.setdefault("day_move", []).append(np.where(rr >= 1440, (lp[rr] - lp[np.maximum(rr - 1440, 0)]) * s["side"][k], np.nan))
        S = {k: np.concatenate(v) for k, v in S.items()}
        if len(S["r"]) < 500:
            out[kname] = {"note": "мало наблюдений"}
            continue
        lm = np.log(np.maximum(S["mass"], 1e-6))
        tert = np.quantile(lm, (1 / 3, 2 / 3))
        mt = np.digitize(lm, tert)
        rec = {"samples": int(len(S["r"])), "bins": []}
        hit, hm = S["hit"].astype("f8"), S["hit_mirror"].astype("f8")
        for lo, hi in R_BINS:
            for t3 in (0, 1, 2):
                k = (S["r"] > lo) & (S["r"] <= hi) & (mt == t3)
                if k.sum() < 50:
                    continue
                d = hit[k] - hm[k]
                lo_, hi_ = stats.ratio_interval(S["day"][k], d, runs=500)
                rec["bins"].append({"r": [lo, hi], "mass_tercile": t3, "n": int(k.sum()), "hit": hit[k].mean(), "hit_placebo": hm[k].mean(),
                                    "hit_random_walk": float(lg.random_walk_hit(np.array([(lo + hi) / 2]))[0]),
                                    "excess": d.mean(), "excess_ci": [lo_, hi_],
                                    "mean_mass": float(np.exp(lm[k].mean())), "mean_r": float(S["r"][k].mean())})
        # the placebo sits on the other side: when the real level lies behind the move of the last day the
        # mirror lies ahead of it, and trends carry on. The same comparison within the sign of that move:
        matched = []
        for lo, hi in R_BINS:
            k = (S["r"] > lo) & (S["r"] <= hi) & np.isfinite(S["day_move"])
            cells = []
            for sg in (-1, 1):
                q = k & (np.sign(S["day_move"]) == sg)
                if q.sum() >= 50:
                    cells.append((q.sum(), hit[q].mean() - hm[q].mean(), sg))
            if cells:
                w = np.array([c[0] for c in cells], "f8")
                matched.append({"r": [lo, hi], "excess_matched": float((w * np.array([c[1] for c in cells])).sum() / w.sum()),
                                "by_day_move": {("к уровню" if c[2] > 0 else "от уровня"): {"n": int(c[0]), "excess": c[1]} for c in cells}})
        rec["matched_by_day_move"] = matched
        rec["share_levels_behind_day_move"] = float(np.nanmean(S["day_move"] < 0))
        # logit with the mass term on the real levels, and the same on the placebo (no mass there: beta ~ 0)
        r = S["r"]
        lmz = (lm - lm.mean()) / lm.std()
        Xd = _design(r, lmz)
        w = _logit(Xd, hit)
        rng = np.random.default_rng(seed)
        days, which = np.unique(S["day"], return_inverse=True)
        rows_of_day = dict(zip(days, np.split(np.argsort(which, kind="stable"), np.cumsum(np.bincount(which))[:-1])))
        boot = []
        for _ in range(runs):
            pick = rng.choice(days, len(days))
            idx = np.concatenate([rows_of_day[d] for d in pick])
            boot.append(_logit(Xd[idx], hit[idx])[4])
        boot = np.array(boot)
        wd = _logit(Xd, hm)
        rec["logit"] = {"beta_ln_m": w[4], "beta_ci": [float(np.quantile(boot, .025)), float(np.quantile(boot, .975))],
                        "gamma_ln_m_r": w[5], "beta_ln_m_placebo": wd[4],
                        "note": "ln m стандартизован; положительное beta — тяжёлые уровни достигаются чаще при том же r"}
        # A = excess ~ m^a r^-b on the bins with a positive excess
        pts = [(b["mean_mass"], b["mean_r"], b["excess"]) for b in rec["bins"] if b["excess"] and b["excess"] > 0]
        if len(pts) >= 4:
            P_ = np.array(pts)
            Al = np.column_stack([np.ones(len(P_)), np.log(P_[:, 0]), np.log(P_[:, 1])])
            coef, *_ = np.linalg.lstsq(Al, np.log(P_[:, 2]), rcond=None)
            rec["power_law"] = {"a_mass": coef[1], "b_distance": -coef[2], "points": len(P_)}
        else:
            rec["power_law"] = {"note": "меньше четырёх ячеек с положительным избытком: закон не подгоняется"}
        # horizon: the largest r bin where the hit probability is >= .9 and the odds against the placebo > 1
        hz = {}
        for t3 in (0, 1, 2):
            best = None
            for b in rec["bins"]:
                if b["mass_tercile"] == t3 and b["hit"] >= .9 and b["excess_ci"][0] > 0:
                    best = max(best or 0, b["r"][1])
            hz[str(t3)] = best
        rec["horizon_r_by_mass_tercile"] = hz
        # escape velocity: P(no touch | momentum away v) for r < 1.5, logistic per (mass tercile, r bin)
        esc = []
        v = -S["toward"]
        for lo, hi in ((0, .5), (.5, 1), (1, 1.5)):
            for t3 in (0, 1, 2):
                k = (r > lo) & (r <= hi) & (mt == t3) & np.isfinite(v)
                if k.sum() < 200:
                    continue
                y = 1 - hit[k]
                w2 = _logit(np.column_stack([np.ones(k.sum()), v[k]]), y)
                ym = 1 - hm[k]
                w3 = _logit(np.column_stack([np.ones(k.sum()), -v[k]]), ym)
                vesc = -w2[0] / w2[1] if w2[1] > 0 else math.nan
                vesc_p = -w3[0] / w3[1] if w3[1] > 0 else math.nan
                esc.append({"r": [lo, hi], "mass_tercile": t3, "n": int(k.sum()), "v_esc": vesc, "v_esc_placebo": vesc_p,
                            "slope": w2[1], "mean_mass": float(np.exp(lm[k].mean())), "mean_r": float(r[k].mean())})
        rec["escape"] = esc
        pts = [(e["mean_mass"], e["mean_r"], e["v_esc"]) for e in esc if e["v_esc"] and math.isfinite(e["v_esc"]) and e["v_esc"] > 0]
        if len(pts) >= 4:
            P_ = np.array(pts)
            Al = np.column_stack([np.ones(len(P_)), np.log(P_[:, 0]), np.log(P_[:, 1])])
            coef, *_ = np.linalg.lstsq(Al, np.log(P_[:, 2]), rcond=None)
            rec["escape_law"] = {"exp_mass": coef[1], "exp_r": coef[2], "newton": "+0.5 и −0.5", "points": len(P_)}
        # lensing: time to the touch when touched, real against placebo
        both = (S["when"] <= K) & (S["when_mirror"] <= K)
        a, b = S["when"][S["when"] <= K], S["when_mirror"][S["when_mirror"] <= K]
        rec["lensing"] = {"median_minutes_real": float(np.median(a)) if len(a) else None,
                          "median_minutes_placebo": float(np.median(b)) if len(b) else None,
                          "mean_real": float(a.mean()) if len(a) else None, "mean_placebo": float(b.mean()) if len(b) else None}
        # collapse: move on after the crossing, and the branching ratio of burst minutes after it
        cont, contm = S["cont"][np.isfinite(S["cont"])], S["cont_mirror"][np.isfinite(S["cont_mirror"])]
        rec["after_crossing"] = {"cont_real": ps.mean_test(cont, runs=200), "cont_placebo": ps.mean_test(contm, runs=200)}
        out[kname] = rec
    # branching ratio after crossings of each kind
    br = {}
    for kind, kname in ((lg.HVN, "HVN"), (lg.LIQ, "LIQ (прокси по OI)")):
        counts, countsm = [], []
        for sym in markets:
            c = cache[sym]
            s = c["gravity"][K]
            z = np.abs(c["z"])
            k = (s["kind"] == kind) & (s["when"] <= K)
            for col, store in (("when", counts), ("when_mirror", countsm)):
                kk = (s["kind"] == kind) & (s[col] <= K)
                at = s["row"][kk].astype("i8") + s[col][kk].astype("i8")
                for a in at:
                    seg = z[a:a + 60]
                    if len(seg) == 60 and np.isfinite(seg).all():
                        store.append((seg.reshape(6, 10) > 2).sum(1))
        br[kname] = {"n_crossings": len(counts), "branching_real": lg.branching_ratio(np.array(counts)) if counts else None,
                     "branching_placebo": lg.branching_ratio(np.array(countsm)) if countsm else None}
    out["branching"] = br
    # Kyle lambda near heavy levels (r < .25 within the last 15 minutes) against minutes far from any level (r > 2)
    lam = {}
    for sym, m in markets.items():
        c = cache[sym]
        s = c["gravity"][60]
        sv = (np.asarray(m["buy"], "f8") - np.asarray(m["sell"], "f8"))
        med = np.nanmedian(np.asarray(m["v"], "f8"))
        near = np.zeros(len(m["t"]), bool)
        far = np.zeros(len(m["t"]), bool)
        rows = s["row"].astype("i8")
        rmin = {}
        for i, rr in zip(rows, s["r"]):
            rmin[i] = min(rmin.get(i, 9.0), rr)
        for i, rr in rmin.items():
            if rr < .25:
                near[max(0, i - 15):i + 1] = True
            elif rr > 2:
                far[max(0, i - 15):i + 1] = True
        lam[sym] = {"near_bp": 1e4 * lg.kyle_lambda(c["r"], sv / med, near), "far_bp": 1e4 * lg.kyle_lambda(c["r"], sv / med, far),
                    "minutes_near": int(near.sum()), "minutes_far": int(far.sum())}
    out["kyle_lambda"] = lam
    out["refused"] = {"book": "аккреция, испарение и принудительные закрытия — в части book; масса LIQ здесь — прокси по OI",
                      "liquidations (Bybit)": "NO_LIQUIDATION_HISTORY"}
    return out


# ------------------------------------------------------------------ pi

def part_pi(markets, cache, reps=20, seed=0, periods=None):
    rows = []
    for sym, m in markets.items():
        sig = cache[sym]["sig"]
        for var in cp.VARIANTS:
            dx, dy, colour = cp.steps(m["t"], m["o"], m["c"], m["v"], m["buy"], sig, var)
            rng = np.random.default_rng(seed)
            nulls = {k: [cp.null_steps(dx, dy, colour, k, rng) for _ in range(reps)] for k in ("N1", "N2", "N3", "N4")}
            for N in cp.WINDOWS:
                real = cp.window_stats(dx, dy, N)
                rs = cp.summary(real)
                for nk, sims in nulls.items():
                    if nk == "N2" and N <= cp.BLOCK:          # whole windows change places: the same numbers, not a null
                        continue
                    vals = [cp.summary(cp.window_stats(x, y, N)) for x, y in sims]
                    for st in cp.STATS:
                        nv = np.array([v[st] for v in vals], "f8")
                        nv = nv[np.isfinite(nv)]
                        if len(nv) < 5 or not math.isfinite(rs[st]):
                            continue
                        sd = nv.std(ddof=1)
                        x = real[st][np.isfinite(real[st])]
                        se_real = x.std(ddof=1) / math.sqrt(len(x)) if len(x) > 1 and st != "phase_mod_pi" else 0.0
                        tot = math.sqrt(sd * sd + se_real * se_real)
                        diff = rs[st] - nv.mean()
                        p = math.erfc(abs(diff) / tot / math.sqrt(2)) if tot > 0 else (1.0 if diff == 0 else 0.0)
                        rows.append({"symbol": sym, "length": var, "N": N, "null": nk, "stat": st, "real": rs[st], "null_mean": float(nv.mean()),
                                     "diff": diff, "ci": [diff - 1.96 * tot, diff + 1.96 * tot], "p": p, "windows": int(len(x))})
            print("pi", sym, var, flush=True)
    q = ps.benjamini_yekutieli([r["p"] for r in rows])
    for r, v in zip(rows, q):
        r["q_by"] = float(v)
    # attacks on what survives: drift (dy less its mean of the day before) and the three periods
    from strategy_audit.sphere_symmetry import PERIODS
    periods, steps_of = periods or PERIODS, {}
    for r in rows:
        if r["q_by"] >= .05:
            r["verdict"] = "не отличается от нулевой модели"
            continue
        m = markets[r["symbol"]]
        key = (r["symbol"], r["length"])
        if key not in steps_of:
            sig = cache[r["symbol"]]["sig"]
            dx, dy, colour = cp.steps(m["t"], m["o"], m["c"], m["v"], m["buy"], sig, r["length"])
            mean_day = np.r_[np.nan, ps.last_mean(np.nan_to_num(dy), 1440)[:-1]]
            steps_of = {key: (dx, dy, colour, dy - mean_day)}
        dx, dy, colour, dyd = steps_of[key]
        rng = np.random.default_rng(1)
        def diff_of(x, y):
            rs = cp.summary(cp.window_stats(x, y, r["N"]))[r["stat"]]
            nv = [cp.summary(cp.window_stats(*cp.null_steps(x, y, colour, r["null"], rng), r["N"]))[r["stat"]] for _ in range(5)]
            return rs - float(np.nanmean(nv))
        att = {"дрейф": diff_of(dx, dyd)}
        for name, lo, hi in periods:
            k = np.ones(len(dx), bool)
            if lo:
                k &= m["t"] >= evaluate.ms(lo)
            if hi:
                k &= m["t"] < evaluate.ms(hi)
            att[name] = diff_of(np.where(k, dx, np.nan), np.where(k, dy, np.nan))
        sign = np.sign(r["diff"])
        r["attacks"] = att
        ok = all(np.sign(v) == sign for v in att.values() if math.isfinite(v))
        r["verdict"] = "устойчивое отличие от нулевой модели" if ok else "неустойчиво"
    return rows


# ------------------------------------------------------------------ main

def place(directory, symbol, symbols):
    """Directory of a symbol's minutes: its own, or for a single symbol the directory itself."""
    own = Path(directory) / symbol
    return Path(directory) if len(symbols) == 1 and not (own / "minutes.npz").exists() else own


def load(directory, symbols):
    out = {}
    for s in symbols:
        home = place(directory, s, symbols)
        if (home / "minutes.npz").exists():
            out[s] = data.load(home)
    return out


def main(argv):
    if not argv:
        raise SystemExit(__doc__)
    directory = argv[0]
    opts = dict(zip(argv[1::2], argv[2::2]))
    symbols = opts.get("--symbols", ",".join(SYMBOLS)).split(",")
    parts = opts.get("--parts", ",".join(PARTS)).split(",")
    out = Path(opts.get("--out", Path(directory) / "sphere"))
    out.mkdir(parents=True, exist_ok=True)
    g, digest = grid(opts.get("--grid", ""))
    markets = load(directory, symbols)
    t0 = time.time()
    cache = {s: prepare(m, g) for s, m in markets.items()}
    print("prepared", round(time.time() - t0), "s", flush=True)
    home = Path(opts.get("--records", place(directory, "BTCUSDT", symbols)))
    if "book_checks" in g and "BTCUSDT" in markets:           # the records are of BTC only
        from strategy_audit import sphere_book
        t = markets["BTCUSDT"]["t"]
        cache["BTCUSDT"].update(book=sphere_book.load_book(home, t), forced=sphere_book.load_forced(home, t))
        print("records", {k: cache["BTCUSDT"][k] is not None for k in ("book", "forced")}, flush=True)
    meta = {"grid_sha256_16": digest, "symbols": list(markets), **AUTHORITY,
            "span": {s: [str(np.datetime64(int(m["t"][0]), "ms")), str(np.datetime64(int(m["t"][-1]), "ms"))] for s, m in markets.items()}}
    for part in parts:
        t1 = time.time()
        if part == "symmetry":
            from strategy_audit import sphere_symmetry as sy
            rows = sy.catalogue(markets, g["symmetry"] | {"q": g["symmetry"]["q"]}, cache)
            res = sy.attack(markets, g["symmetry"], cache, rows, g["symmetry"]["surrogates"], periods=g.get("periods"))
        elif part == "forecast":
            res = part_forecast(markets, cache, g)
        elif part == "reverse":
            res = part_reverse(markets)
        elif part == "gravity":
            res = {f"K{K}": gravity_analysis(markets, cache, K) for K in (60, 240)}
        elif part == "pi":
            res = part_pi(markets, cache, periods=g.get("periods"))
        elif part == "book":
            if "book_checks" not in g:
                continue
            from strategy_audit import sphere_book
            res = sphere_book.part(markets, cache, g)
        elif part == "hypotheses":
            from strategy_audit import sphere_hypotheses as sh
            kept = {} if len(markets) == 1 else None
            res = sh.run_all(markets, cache, g, keep=kept)
            if kept:
                from strategy_audit import sphere_journal
                sphere_journal.save(out, *markets.values(), *cache.values(), kept)
        else:
            raise SystemExit(f"unknown part {part}")
        (out / f"sphere-{part}.json").write_text(json.dumps(_f({"meta": meta, "result": res}), ensure_ascii=False, indent=1), encoding="utf-8")
        print(part, "done", round(time.time() - t1), "s", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
