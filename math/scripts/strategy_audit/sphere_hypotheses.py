"""The sphere, mirror, gravity and pi hypotheses as ordinary hypotheses of the audit (a thin adapter).

Each entry of ``HYPOTHESES`` has an id, what it says, the data it needs and its grid (read from
``sphere_grid.json``, committed before the first run). A hypothesis whose data are missing is not run: it
gets the refusal code of ``math_backtest.research.experiment_protocol.REQUIRED_DATA`` (NO_BOOK_HISTORY ...)
and the verdict "мало данных". The others go through one protocol, the same for all of them:

* trades of every variant on every symbol by ``engine.simulate`` (fill at the next open, real costs, the
  take-profit never below 1 % net, one position at a time per symbol);
* walk-forward: monthly test spans from ``split.first_test``; the variant with the best t-value of its
  daily net results among trades that ENDED an embargo before the span is traded in it; the sealed span is
  opened once with the choice made on everything before it;
* the deflated Sharpe ratio with evaluate.TRIALS + every variant of this grid, Hansen's SPA and the PBO
  (CSCV) over the variants, random entries of the same number, sides, distances and holding times;
* the minimal detectable effect (MDE) of the out-of-sample test, so that "not found" is not read as
  "there is nothing" when the sample is small;
* the verdict of ``stats.verdict`` / ``evaluate.judge`` (прибыльна / убыточна / мало данных /
  преимущество не доказано), "прибыльна" also needing a profit in the sealed span, SPA and PBO below .5
  and random entries rarely as good.

The audit's own runners keep their own split (2022-2025, sealed 2026); the cache here covers 2025-11 to
2026-11, so the split is monthly and the sealed span is the last two months. That is the only difference.
"""
from __future__ import annotations

import itertools
import math

import numpy as np

from math_backtest.research import candle_pi as cp
from math_backtest.research import level_gravity as lg
from math_backtest.research import phase_sphere as ps

from . import data, engine, evaluate, sphere_book, stats

DAY = data.DAY

HYPOTHESES = (
    {"id": "SPHERE_B1", "family": "шар", "requires": ("trades",), "what": "направленный взрыв после сжатия: вход по стороне искр"},
    {"id": "SPHERE_B2", "family": "шар", "requires": ("trades",), "what": "вход по M-прогнозу (путь до противоположного взрыва, прочитанный назад), если он обещает ≥ 1 % чистыми"},
    {"id": "SPHERE_B3", "family": "шар", "requires": ("trades",), "what": "контроль: против ненаправленного взрыва"},
    {"id": "GRAVITY_G1", "family": "чёрные дыры", "requires": ("trades",), "what": "притяжение: вход к тяжёлому уровню (профиль объёма или прокси ликвидаций по OI)"},
    {"id": "GRAVITY_G2", "family": "чёрные дыры", "requires": ("trades",), "what": "убегание: вход от уровня при импульсе выше v"},
    {"id": "GRAVITY_G3", "family": "чёрные дыры", "requires": ("trades", "oi"), "what": "каскад: по направлению пересечения кластера ликвидаций (прокси по OI)"},
    {"id": "GRAVITY_ACCRETION", "family": "чёрные дыры", "requires": ("book",), "what": "аккреция: рост глубины у уровня перед касанием"},
    {"id": "GRAVITY_EVAPORATION", "family": "чёрные дыры", "requires": ("book",), "what": "испарение плотности против поглощения (конкурирующие риски)"},
    {"id": "GRAVITY_LIQUIDATIONS", "family": "чёрные дыры", "requires": ("liquidations",), "what": "каскад по настоящей ленте ликвидаций"},
    {"id": "GRAVITY_BITFINEX", "family": "чёрные дыры", "requires": ("forced",), "what": "каскад по принудительным закрытиям на Bitfinex (другая биржа)"},
    {"id": "PI_1", "family": "π", "requires": ("trades",), "what": "полуоборот: при |Φ_N| = π вход против движения N свечей"},
    {"id": "PI_2", "family": "π", "requires": ("trades",), "what": "низкая извилистость = тренд: вход по движению N свечей"},
)
REFUSALS = {"book": "NO_BOOK_HISTORY", "liquidations": "NO_LIQUIDATION_HISTORY", "forced": "NO_LIQUIDATION_HISTORY", "oi": "NO_DERIVATIVES_HISTORY",
            "trades": "NO_TRADE_HISTORY"}
STOP = .01


def available(markets, cache=None):
    """``liquidations`` means Bybit's own: neither the database nor the exchange has a history of them."""
    records = [(cache or {}).get(s, {}) for s in markets]
    have = {"trades": all(np.isfinite(m["buy"]).any() for m in markets.values()),
            "oi": all(np.isfinite(m.get("oi", np.full(1, np.nan))).any() for m in markets.values()),
            "book": all(c.get("book") for c in records), "forced": all(c.get("forced") for c in records), "liquidations": False}
    return have


def _sim(m, rows, side, hold, stop_frac=STOP, target=None, level=None):
    """Signals known at the close of ``rows`` fill at the next open. ``level``: the price a trade is about, kept for the page."""
    rows, side = np.asarray(rows, "i8"), np.asarray(side, "i8")
    o = np.argsort(rows, kind="stable")
    rows, side = rows[o], side[o]
    idx = rows + 1
    keep = idx < len(m["t"])
    idx, side = idx[keep], side[keep]
    px = m["o"][idx]
    stop = px * (1 - side * stop_frac) if np.ndim(stop_frac) == 0 else px * (1 - side * np.asarray(stop_frac)[o][keep])
    tgt = np.full(len(idx), np.nan) if target is None else np.asarray(target, "f8")[o][keep]
    tr = engine.simulate(m, idx, side, stop, tgt, np.full(len(idx), hold), history=60)
    if level is not None:
        tr.about = np.asarray(level, "f8")[o][keep][tr.signal]
    return tr


def build_b(markets, cache, g):
    h = g["hypotheses"]
    out = {"SPHERE_B1": {}, "SPHERE_B2": {}, "SPHERE_B3": {}}
    for sym, m in markets.items():
        c = cache[sym]
        t, cl = m["t"], c["cloud"]
        lim = {q: ps.past_quantile(t, cl["energy"], q) for q in (.1, .2)}
        ex = {}
        for q_lo, q_hi in itertools.product((.1, .2), (.995, .999)):
            ex[(q_lo, q_hi)] = ps.explosions(t, cl, q_lo, q_hi, g["sphere"]["hold_compression"], g["sphere"]["declust"], limit=lim[q_lo])
        gb = h["SPHERE_B1"]["grid"]
        for q_lo, q_hi, kmin, hold in itertools.product(gb["q_lo"], gb["q_hi"], gb["kappa_min"], gb["hold_min"]):
            rows, side, kap = ex[(q_lo, q_hi)]
            k = kap >= kmin
            out["SPHERE_B1"].setdefault(f"qlo{q_lo}/qhi{q_hi}/k{kmin}/{hold}m", {})[sym] = _sim(m, rows[k], side[k], hold)
        gb = h["SPHERE_B3"]["grid"]
        for q_hi, hold in itertools.product(gb["q_hi"], gb["hold_min"]):
            rows, side, kap = ex[(.2, q_hi)]
            k = kap < h["SPHERE_B3"]["kappa_max"]
            out["SPHERE_B3"].setdefault(f"qhi{q_hi}/{hold}m", {})[sym] = _sim(m, rows[k], -side[k], hold)
        gb = h["SPHERE_B2"]["grid"]
        gap = g["forecast"]["main_gap"]
        for q_hi, hold in itertools.product(gb["q_hi"], gb["hold_min"]):
            rows, side, _ = ex[(.2, q_hi)]
            P, Q = ps.paths(c["lp"], c["sig"], rows, hold, gap)
            f, _ = ps.predictors(rows, side, P, Q, hold, g["forecast"]["least_events"])
            end = f["m_mirror"][:, -1] * c["sig"][rows]              # log move promised over the hold
            ok = np.isfinite(end) & (rows + 1 < len(t))
            rows_, end_ = rows[ok], end[ok]
            s = np.sign(end_).astype("i8")
            px = m["o"][rows_ + 1]
            need = engine.min_target(s, px * (1 + s * engine.COSTS.slip_bps / 1e4), px * (1 - s * np.abs(end_)), hold) / px - 1
            go = (np.abs(end_) >= np.abs(need)) & (s != 0)
            dist = np.abs(end_[go])
            out["SPHERE_B2"].setdefault(f"qhi{q_hi}/{hold}m", {})[sym] = _sim(m, rows_[go], s[go], hold, stop_frac=dist,
                                                                           target=px[go] * np.exp(s[go] * dist))
    return out


def _day_mass_threshold(levels, kind):
    known, price, mass, kd = levels
    thr = {}
    for d in np.unique(known[kd == kind]):
        x = mass[(known == d) & (kd == kind)]
        thr[int(d)] = np.quantile(x, 2 / 3) if len(x) else np.inf
    return thr


def build_g(markets, cache, g):
    h = g["hypotheses"]
    out = {"GRAVITY_G1": {}, "GRAVITY_G2": {}, "GRAVITY_G3": {}}
    for sym, m in markets.items():
        c = cache[sym]
        t = m["t"]
        samples = {}
        for hold in sorted(set(h["GRAVITY_G1"]["grid"]["hold_min"]) | set(h["GRAVITY_G2"]["grid"]["hold_min"])):
            samples[hold] = c["gravity"].get(hold) or lg.samples(t, m["o"], m["h"], m["l"], m["c"], c["sig"], c["levels"], K=hold)
        gb = h["GRAVITY_G1"]["grid"]
        for kind, band, hold in itertools.product(gb["kind"], gb["r_band"], gb["hold_min"]):
            s = samples[hold]
            kd = lg.HVN if kind == "HVN" else lg.LIQ
            thr = _day_mass_threshold(c["levels"], kd)
            day0 = (t[s["row"].astype("i8")] // DAY) * DAY
            heavy = s["mass"] >= np.array([thr.get(int(d), np.inf) for d in day0])
            k = (s["kind"] == kd) & heavy & (s["r"] > band[0]) & (s["r"] <= band[1])
            rows, side, lvl, mass = s["row"][k].astype("i8"), s["side"][k].astype("i8"), s["level"][k], s["mass"][k]
            rows, side, lvl = _heaviest(rows, side, lvl, mass)
            px = m["o"][np.minimum(rows + 1, len(t) - 1)]
            dist = np.abs(np.log(lvl / px))
            out["GRAVITY_G1"].setdefault(f"{kind}/r{band[0]:g}-{band[1]:g}/{hold}m", {})[sym] = _sim(m, rows, side, hold, stop_frac=dist, target=lvl, level=lvl)
        gb = h["GRAVITY_G2"]["grid"]
        for v, hold in itertools.product(gb["v"], gb["hold_min"]):
            s = samples[hold]
            away = -s["toward"]
            k = (s["kind"] == lg.HVN) & (s["r"] < 1) & (away >= v)
            rows, side = s["row"][k].astype("i8"), -s["side"][k].astype("i8")
            rows, side, lvl = _first_per_row(rows, side, s["level"][k])
            out["GRAVITY_G2"].setdefault(f"v{v:g}/{hold}m", {})[sym] = _sim(m, rows, side, hold, level=lvl)
        gb = h["GRAVITY_G3"]["grid"]
        s = c["gravity"][60]
        k = (s["kind"] == lg.LIQ) & (s["when"] <= 60)
        cross = (s["row"][k] + s["when"][k]).astype("i8")
        side = s["side"][k].astype("i8")
        cross, side, lvl = _first_per_row(cross, side, s["level"][k])
        z = np.abs(c["z"])
        br = np.full(len(cross), np.nan)
        for j, a in enumerate(cross):
            seg = z[max(0, a - 119):a + 1]
            if len(seg) == 120 and np.isfinite(seg).all():
                br[j] = lg.branching_ratio((seg.reshape(12, 10) > 2).sum(1)) if (seg > 2).any() else 0.0
        past_med = np.array([np.nanmedian(br[:j]) if j > 20 else np.nan for j in range(len(br))])
        for mode, hold in itertools.product(gb["branching"], gb["hold_min"]):
            keep = np.ones(len(cross), bool) if mode == "any" else (br > past_med)
            out["GRAVITY_G3"].setdefault(f"{mode}/{hold}m", {})[sym] = _sim(m, cross[keep], side[keep], hold, level=lvl[keep])
    return out


def _heaviest(rows, side, lvl, mass):
    order = np.lexsort((-mass, rows))
    rows, side, lvl = rows[order], side[order], lvl[order]
    first = np.r_[True, np.diff(rows) != 0]
    return rows[first], side[first], lvl[first]


def _first_per_row(rows, *more):
    o = np.argsort(rows, kind="stable")
    first = np.r_[True, np.diff(rows[o]) != 0][:len(rows)]
    return [x[o][first] for x in (rows, *more)]


def build_pi(markets, cache, g):
    h = g["hypotheses"]
    out = {"PI_1": {}, "PI_2": {}}
    for sym, m in markets.items():
        c = cache[sym]
        lp = c["lp"]
        gb = h["PI_1"]["grid"]
        for N, var, hold in itertools.product(gb["N"], gb["length"], gb["hold_min"]):
            dx, dy, _ = cp.steps(m["t"], m["o"], m["c"], m["v"], m["buy"], c["sig"], var)
            f = cp.rolling(dx, dy, N)
            a = np.abs(f["phi_over_pi"])
            with np.errstate(invalid="ignore"):
                cross = np.flatnonzero((a >= 1) & (np.r_[np.inf, a[:-1]] < 1))
            cross = cross[cross >= N]
            cross = _declust(cross, N)
            side = -np.sign(lp[cross] - lp[cross - N]).astype("i8")
            k = side != 0
            out["PI_1"].setdefault(f"N{N}/{var}/{hold}m", {})[sym] = _sim(m, cross[k], side[k], hold)
        gb = h["PI_2"]["grid"]
        for N, hold in itertools.product(gb["N"], gb["hold_min"]):
            dx, dy, _ = cp.steps(m["t"], m["o"], m["c"], m["v"], m["buy"], c["sig"], "unit")
            lam = cp.rolling(dx, dy, N)["sinuosity"]
            thr = ps.past_quantile(m["t"], lam, .2)
            rows = np.arange(N, len(lp) - 1, N)
            with np.errstate(invalid="ignore"):
                k = lam[rows] < thr[rows]
            rows = rows[k]
            side = np.sign(lp[rows] - lp[rows - N]).astype("i8")
            k = side != 0
            out["PI_2"].setdefault(f"N{N}/{hold}m", {})[sym] = _sim(m, rows[k], side[k], hold)
    return out


def _declust(rows, gap):
    keep, last = [], -10 ** 12
    for r in rows:
        if r - last >= gap:
            keep.append(r)
            last = r
    return np.array(keep, "i8")


# ------------------------------------------------------------------ the protocol

def _pool(markets, by_sym):
    cols = {k: [] for k in ("entry_ms", "exit_ms", "net", "gross", "sym", "side", "stop_dist", "tp_dist", "hold", "entry", "exit", "reason", "about")}
    for j, (sym, tr) in enumerate(by_sym.items()):
        m = markets[sym]
        cols["entry_ms"].append(m["t"][tr.entry])
        cols["exit_ms"].append(m["t"][tr.exit])
        cols["net"].append(tr.net)
        cols["gross"].append(tr.gross)
        cols["sym"].append(np.full(len(tr), j))
        for f in ("side", "stop_dist", "tp_dist", "hold", "entry", "exit", "reason"):
            cols[f].append(getattr(tr, f))
        cols["about"].append(getattr(tr, "about", np.full(len(tr), np.nan)))
    out = {k: np.concatenate(v) if v else np.zeros(0) for k, v in cols.items()}
    o = np.argsort(out["entry_ms"], kind="stable")
    return {k: v[o] for k, v in out.items()}


def _describe(x):
    n = len(x["net"])
    if n < 2:
        return {"trades": int(n)}
    day = x["exit_ms"] // DAY
    lo, hi = stats.ratio_interval(day, x["net"])
    return {"trades": int(n), "net_bps": float(x["net"].mean() * 1e4), "gross_bps": float(x["gross"].mean() * 1e4),
            "net_ci": [lo * 1e4 if math.isfinite(lo) else None, hi * 1e4 if math.isfinite(hi) else None],
            "hit_rate": float((x["net"] > 0).mean()), "days": int(len(np.unique(day)))}


def _take(x, k):
    return {kk: v[k] for kk, v in x.items()}


def _random(markets, x, runs, seed):
    """Random entries in the time of the trades ``x``, as many, with the same sides, distances and holding times."""
    ctrl = []
    for j, sym in enumerate(markets):
        k = x["sym"] == j
        if k.sum() < 2:
            continue
        m = markets[sym]
        rows_e = np.searchsorted(m["t"], x["entry_ms"][k])
        rows_x = np.searchsorted(m["t"], x["exit_ms"][k])
        n_ = int(k.sum())
        tr = engine.Trades(rows_e, rows_x, x["side"][k].astype("i8"), np.zeros(n_, "i8"), x["gross"][k], x["net"][k],
                           np.zeros(n_), np.zeros(n_), np.zeros(n_), rows_e, x["stop_dist"][k], x["tp_dist"][k],
                           x["hold"][k].astype("i8"))
        rc = engine.random_control(m, tr, int(rows_e[0]), int(rows_e[-1]) + 1, runs, seed + j)
        ctrl.append((k.sum(), rc[:, 0]))
    if not ctrl:
        return {}
    w = np.array([c[0] for c in ctrl], "f8")
    means = (np.array([c[1] for c in ctrl]) * w[:, None]).sum(0) / w.sum()
    return {"random_control_net_bps": float(means.mean() * 1e4), "random_control_share_not_worse": float((means >= x["net"].mean()).mean())}


def protocol(markets, variants, g, trials, runs=40, seed=0, keep=None):
    """``variants``: {name: {symbol: Trades}}. The whole record of one hypothesis. ``keep``: a dict that receives the trades for the
    journal: BASE, the first variant of the grid over the whole history, and WF, the choices on the past, those of the sealed span included."""
    sp = g["split"]
    first, sealed = evaluate.ms(sp["first_test"]), evaluate.ms(sp["holdout_from"])
    emb = sp["embargo_days"] * DAY
    end = max(int(m["t"][-1]) for m in markets.values()) + 1
    start = min(int(m["t"][0]) for m in markets.values())
    pooled = {k: _pool(markets, v) for k, v in variants.items()}
    names = list(pooled)

    def score(k, until):
        x = pooled[k]
        ok = x["exit_ms"] < until - emb
        if ok.sum() < 30:
            return -np.inf
        d = stats.daily(x["exit_ms"][ok], x["net"][ok], start, until)
        return stats.sharpe(d) * math.sqrt(len(d))
    marks, y, mo = [], int(sp["first_test"][:4]), int(sp["first_test"][5:7])
    while True:
        at = evaluate.ms(f"{y}-{mo:02d}-01")
        if at >= sealed:
            break
        marks.append(at)
        mo += 1
        if mo > 12:
            y, mo = y + 1, 1
    marks.append(sealed)
    folds, parts = [], []
    for lo, hi in zip(marks[:-1], marks[1:]):
        s = [score(k, lo) for k in names]
        if max(s) == -np.inf:
            folds.append({"from": str(np.datetime64(lo, "ms"))[:10], "variant": None})
            continue
        k = names[int(np.argmax(s))]
        x = pooled[k]
        part = _take(x, (x["entry_ms"] >= lo) & (x["entry_ms"] < hi) & (x["exit_ms"] < hi))
        parts.append((k, part))
        folds.append({"from": str(np.datetime64(lo, "ms"))[:10], "variant": k, "trades": int(len(part["net"])),
                      "net_bps": float(part["net"].mean() * 1e4) if len(part["net"]) else None})
    rec = {"variants": len(names), "folds": folds}
    whole = {k: _describe(_take(v, v["entry_ms"] < sealed)) for k, v in pooled.items()}
    rec["each_variant_before_sealed"] = whole
    pv = []
    for k, v in pooled.items():
        x = v["net"][v["exit_ms"] < sealed]
        if len(x) >= 10:
            mt = ps.newey_west_var(x)
            z = x.mean() / math.sqrt(mt) if mt > 0 else 0.0
            pv.append(.5 * math.erfc(z / math.sqrt(2)))
        else:
            pv.append(1.0)
    rec["min_q_bh"] = float(stats.benjamini_hochberg(pv).min()) if pv else None
    rec["min_q_by"] = float(ps.benjamini_yekutieli(pv).min()) if pv else None
    if parts:
        oos = {f: np.concatenate([p[f] for _, p in parts]) for f in parts[0][1]}
        wf = _describe(oos)
        if wf["trades"] >= 2:
            d = stats.daily(oos["exit_ms"], oos["net"], first, sealed)
            wf["dsr"] = float(stats.deflated_sharpe(d, trials))
            s = float(oos["net"].std(ddof=1))
            n_eff = wf["days"]
            wf["mde_bps"] = ps.mde(s, n_eff) * 1e4 if n_eff else None
            wf["n_eff_days"] = n_eff
            wf.update(_random(markets, oos, runs, seed))
        rec["walk_forward"] = wf
    many = [v for v in pooled.values() if (v["exit_ms"] < sealed).sum() >= 50]
    if many:
        D = np.array([stats.daily(v["exit_ms"][v["exit_ms"] < sealed], v["net"][v["exit_ms"] < sealed], start, sealed) for v in many])
        rec["spa_p"] = float(stats.spa(D))
        rec["pbo"], rec["pbo_combinations"] = ps.pbo_cscv(D) if len(many) >= 2 else (None, 0)
    s = [score(k, sealed) for k in names]
    if max(s) > -np.inf:
        k = names[int(np.argmax(s))]
        x = pooled[k]
        late = _take(x, x["entry_ms"] >= sealed)
        rec["holdout"] = dict(_describe(late), variant=k)
        parts.append((k, late))
        for name, lo, hi in sp.get("sealed_parts", ()):
            year = _take(late, (late["entry_ms"] >= evaluate.ms(lo)) & (late["entry_ms"] < evaluate.ms(hi)))
            rec.setdefault("holdout_parts", {})[name] = {**_describe(year), **_random(markets, year, runs, seed)}
    if keep is not None:
        keep["BASE"] = [(names[0], pooled[names[0]])]
        keep["WF"] = [p for p in parts if len(p[1]["net"])]
    rec["verdict"] = verdict(rec)
    return rec


def verdict(rec):
    w = rec.get("walk_forward") or {}
    if not w.get("trades"):
        return stats.VERDICTS[2]
    lo, hi = (v if v is not None else float("nan") for v in w.get("net_ci", [None, None]))
    v = stats.verdict(w["trades"], lo, hi, w.get("dsr"))
    if v == stats.VERDICTS[0]:
        h = rec.get("holdout") or {}
        if (not h.get("trades") or (h.get("net_bps") or 0) <= 0 or (rec.get("spa_p") or 1) > .05
                or (rec.get("pbo") if rec.get("pbo") is not None else 1) >= .5 or (w.get("random_control_share_not_worse") or 1) > .05):
            return stats.VERDICTS[3]
    return v


def run_all(markets, cache, g, runs=40, keep=None):
    have = available(markets, cache)
    built = {}
    for f in (build_b, build_g, build_pi):
        built.update(f(markets, cache, g))
    built.update(sphere_book.build(markets, cache, g, _sim))
    trials = evaluate.TRIALS + sum(len(v) for v in built.values())
    out = []
    for h in HYPOTHESES:
        miss = [REFUSALS[r] for r in h["requires"] if not have.get(r)]
        row = {"id": h["id"], "family": h["family"], "what": h["what"], "requires": list(h["requires"]),
               "grid": (g["hypotheses"] | g.get("book_hypotheses", {})).get(h["id"], {}).get("grid")}
        if miss or h["id"] not in built:
            row.update(refused=miss or ["NOT_BUILT"], verdict=stats.VERDICTS[2])
            out.append(row)
            continue
        row.update(protocol(markets, built[h["id"]], g, trials, runs, keep=None if keep is None else keep.setdefault(h["id"], {})))
        row["trials_counted"] = trials
        if h["id"] == "GRAVITY_G3":
            row["proxy"] = "масса ликвидаций — прокси по росту OI (Binance), настоящей ленты ликвидаций нет"
        out.append(row)
        print("hypothesis", h["id"], row["verdict"], (row.get("walk_forward") or {}).get("net_bps"), flush=True)
    return out
