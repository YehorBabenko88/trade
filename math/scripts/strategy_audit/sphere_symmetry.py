"""The catalogue of symmetry violations and the attacks on each of them (``run_sphere symmetry``).

Every entry is the mean of a series that is zero under one symmetry (T, P, M, buyers = sellers, above =
below). All entries of all symbols are corrected together (Benjamini-Yekutieli, the tests are dependent).
An entry that survives the correction is then attacked; it is "confirmed" only when it survives every
attack that applies to it:

1. null models (statistics of returns only): IAAFT, shuffled blocks reversed and sign-flipped at random,
   a symmetric GARCH(1,1) fitted to the symbol: the effect must exceed the 95 % quantile of |effect| there;
2. drift: returns less their mean of the day before, and the bull and bear minutes (sign of the 7 day
   return before) separately: the sign must stay;
3. data: minutes within an hour after a hole, days with fewer than 1380 minutes and minutes without volume
   removed: the sign must stay and p < .05;
4. stability: the same sign in every period (``PERIODS``, or those of the grid), the sealed one included;
5. placebo: the lead of the moment shifted by a random offset (moments), or event dates shifted at random
   (events): the effect must exceed the 95 % quantile of the placebo.
"""
from __future__ import annotations

import math

import numpy as np

from math_backtest.research import level_gravity as lg
from math_backtest.research import phase_sphere as ps

from . import evaluate

DAY = 86_400_000
SYMMETRY = {"gamma": "P", "gamma_prime": "P", "TR": "T", "S": "M"}
PERIODS = (("до 2026", None, "2026-01-01"), ("2026 до отложенного", "2026-01-01", "2026-10-01"), ("отложенный", "2026-10-01", None))


def _z(r, scale, half_life=60):
    rs = ps.aggregate(r, scale) if scale > 1 else np.asarray(r, "f8")
    sig = ps.sigma_before(rs, half_life, warm=min(240, len(rs) // 10))
    with np.errstate(invalid="ignore", divide="ignore"):
        return ps.clip_z(rs / sig)


def moment_entries(r, grid):
    """{key: (symmetry, summand series, lead index -> minute row factor, lag)} of the statistics of returns."""
    out = {}
    for scale in grid["scales"]:
        z = _z(r, scale)
        lags = grid["lags"] if scale == 1 else grid["scale_lags"]
        for k in lags:
            if k >= len(z) // 4:
                continue
            for name, x in ps.symmetry_summands(z, k).items():
                out[f"{name}|{scale}m|k{k}"] = (SYMMETRY[name], x, scale, k)
    zs = ps.zumbach_summand(r, 60)
    out["zumbach|60m"] = ("T", zs, 60, 1)
    return out


def moment_means(r, grid):
    with np.errstate(invalid="ignore"):
        return {k: float(np.nanmean(v[1])) for k, v in moment_entries(r, grid).items()}


def _rows_of(entry, n_min):
    """Minute row of the lead of each summand (to mask by time)."""
    _, x, scale, k = entry
    return np.minimum((np.arange(len(x)) + k) * scale + scale - 1, n_min - 1)


def flow_events(m, X, z, sig, threshold=.5, vmin=2.0, horizon=15, declust=15):
    """Buy and sell bursts (delta5 beyond +-threshold with volume z above vmin) and the move after them, in
    units of sigma sqrt(horizon). Returns (rows, side, forward)."""
    d, v = X[:, 4], X[:, 5]
    with np.errstate(invalid="ignore"):
        cand = np.flatnonzero((np.abs(d) >= threshold) & (v >= vmin))
    keep, last = [], -10 ** 9
    for i in cand:
        if i - last >= declust:
            keep.append(i)
            last = i
    rows = np.array(keep, "i8")
    rows = rows[rows + horizon < len(z)]
    lp = np.log(m["c"])
    ok = ps.unbroken(m["t"], horizon + 1)
    fwd = np.full(len(rows), np.nan)
    good = ok[np.minimum(rows + horizon, len(ok) - 1)] & np.isfinite(sig[rows])
    fwd[good] = (lp[rows[good] + horizon] - lp[rows[good]]) / (sig[rows[good]] * math.sqrt(horizon))
    return rows, np.sign(d[rows]).astype("i8"), fwd


def flow_stat(side, fwd):
    """E[move | buy burst] + E[move | sell burst], its standard error and p (zero when the reactions are symmetric)."""
    b, s = fwd[(side > 0) & np.isfinite(fwd)], fwd[(side < 0) & np.isfinite(fwd)]
    if len(b) < 20 or len(s) < 20:
        return math.nan, math.nan, 1.0
    eff = b.mean() + s.mean()
    se = math.sqrt(ps.newey_west_var(b) + ps.newey_west_var(s))
    return float(eff), se, math.erfc(abs(eff) / se / math.sqrt(2)) if se > 0 else 1.0


def omori_entry(z, rows, runs=200, seed=0):
    """p_plus - p_minus of the excess |z| around explosions, its bootstrap interval over events and p."""
    absz = np.abs(z)
    _, _, _, pp, pm = ps.omori(absz, rows)
    if not (math.isfinite(pp) and math.isfinite(pm)):
        return math.nan, [math.nan, math.nan], 1.0, pp, pm
    rng = np.random.default_rng(seed)
    base = np.nanmean(absz)
    boot = []
    for _ in range(runs):
        pick = rows[rng.integers(0, len(rows), len(rows))]
        _, _, _, a, b = ps.omori(absz, pick, baseline=base)
        boot.append(a - b)
    boot = np.array(boot)
    boot = boot[np.isfinite(boot)]
    eff = pp - pm
    if len(boot) <= 10:
        return float(eff), [math.nan, math.nan], 1.0, pp, pm
    # percentile bootstrap: the exponents of a few dozen events are skewed, a normal p would be too small
    p = min(1.0, 2 * min((boot <= 0).mean(), (boot >= 0).mean()) + 1 / len(boot))
    return float(eff), [float(np.quantile(boot, .025)), float(np.quantile(boot, .975))], float(p), pp, pm


def level_entry(s):
    """Approach from below against approach from above: E[(hit - hit_mirror) * side] (side +1: level above)."""
    x = (s["hit"].astype("f8") - s["hit_mirror"].astype("f8")) * s["side"]
    return x


def _mask_minutes(m, r):
    """Returns with the data artefacts removed (see the module's text)."""
    t = np.asarray(m["t"], "i8")
    out = np.array(r, "f8", copy=True)
    hole = np.r_[False, np.diff(t) != 60_000]
    after = np.zeros(len(t), "i8")
    after[hole] = 1
    recent = np.convolve(after, np.ones(60, "i8"))[:len(t)] > 0
    out[recent] = np.nan
    day = t // DAY
    days, inv, counts = np.unique(day, return_inverse=True, return_counts=True)
    out[counts[inv] < 1380] = np.nan
    out[~(np.asarray(m["v"], "f8") > 0)] = np.nan
    return out


def _period_mask(m, lo, hi):
    t = np.asarray(m["t"], "i8")
    k = np.ones(len(t), bool)
    if lo:
        k &= t >= evaluate.ms(lo)
    if hi:
        k &= t < evaluate.ms(hi)
    return k


def _regime(m):
    """+1 / -1: sign of the 7 day return known at each minute."""
    lp = np.log(np.asarray(m["c"], "f8"))
    w = 7 * 1440
    out = np.zeros(len(lp))
    out[w:] = np.sign(lp[w:] - lp[:-w])
    return out


def catalogue(markets, grid, cache):
    """All entries of all symbols (see the module's text), BY-corrected. ``cache``: per symbol the state of
    ``run_sphere`` (r, z, sig, X, explosions, gravity samples)."""
    rows = []
    for sym, m in markets.items():
        c = cache[sym]
        for key, entry in moment_entries(c["r"], grid).items():
            res = ps.mean_test(entry[1], runs=200, seed=len(rows))
            rows.append({"symbol": sym, "key": key, "symmetry": entry[0], "kind": "moment", "effect": res["mean"],
                         "ci": res["ci"], "p": res["p"], "n": res["n"]})
        fr, fs, ff = c["flow"]
        eff, se, p = flow_stat(fs, ff)
        rows.append({"symbol": sym, "key": "buy_vs_sell|15m", "symmetry": "покупатели/продавцы", "kind": "flow", "effect": eff,
                     "ci": [eff - 1.96 * se, eff + 1.96 * se] if math.isfinite(se) else [math.nan, math.nan], "p": p,
                     "n": int(np.isfinite(ff).sum())})
        eff, ci, p, pp, pm = omori_entry(c["z"], c["explosions"][0])
        rows.append({"symbol": sym, "key": "omori p+ - p-", "symmetry": "T", "kind": "omori", "effect": eff, "ci": ci, "p": p,
                     "n": int(len(c["explosions"][0])), "p_plus": pp, "p_minus": pm})
        for tr in ("M", "T", "P"):
            d, p = ps.block_energy(c["z"], 10, tr, size=300, runs=99, seed=7)
            rows.append({"symbol": sym, "key": f"energy|{tr}|L10", "symmetry": tr, "kind": "energy", "effect": d, "ci": [math.nan, math.nan],
                         "p": p, "n": 600})
        x = level_entry(c["gravity"][60])
        res = ps.mean_test(x, runs=200)
        rows.append({"symbol": sym, "key": "levels below_vs_above|60m", "symmetry": "уровни сверху/снизу", "kind": "levels",
                     "effect": res["mean"], "ci": res["ci"], "p": res["p"], "n": res["n"]})
    q = ps.benjamini_yekutieli([r["p"] if math.isfinite(r["p"]) else 1.0 for r in rows])
    for r, v in zip(rows, q):
        r["q_by"] = float(v)
    return rows


def attack(markets, grid, cache, rows, surrogates=19, seed=0, periods=None):
    """Attacks on every entry with q_by < .05; fills ``rows[i]["attacks"]`` and ``rows[i]["verdict"]``."""
    by_symbol, periods = {}, periods or PERIODS
    for r in rows:
        if r["q_by"] < grid["q"]:
            by_symbol.setdefault(r["symbol"], []).append(r)
    for sym, todo in by_symbol.items():
        m, c = markets[sym], cache[sym]
        r1 = c["r"]
        need_moments = any(x["kind"] == "moment" for x in todo)
        nulls = {}
        if need_moments:
            fit = ps.fit_garch(r1)
            clean = np.where(np.isfinite(r1), r1, 0.0)
            for name, make in (("IAAFT", lambda s: ps.iaaft(clean, 10, seed=s)),
                               ("блоки со сменой знака и времени", lambda s: ps.block_flip(clean, 60, seed=s, reverse=True)),
                               ("симметричный GARCH", lambda s: ps.garch_surrogate(fit, len(clean), seed=s))):
                vals = [moment_means(make(seed + j), grid) for j in range(surrogates)]
                nulls[name] = {k: np.array([v[k] for v in vals]) for k in vals[0]}
            entries = moment_entries(r1, grid)
            demeaned = r1 - np.r_[np.nan, ps.last_mean(np.nan_to_num(r1), 1440)[:-1]]
            drift = moment_means(demeaned, grid)
            regime = _regime(m)
            clean_means = moment_entries(_mask_minutes(m, r1), grid)
            per = {name: moment_entries(np.where(_period_mask(m, lo, hi), r1, np.nan), grid) for name, lo, hi in periods}
            placebo = _placebo_moments(r1, entries, surrogates, seed)
        for row in todo:
            att = {}
            k = row["key"]
            eff = row["effect"]
            sign = np.sign(eff)
            if row["kind"] == "moment":
                e = entries[k]
                for name, vals in nulls.items():
                    lim = float(np.quantile(np.abs(vals[k]), .95))
                    att[f"нуль: {name}"] = {"limit": lim, "passed": bool(abs(eff) > lim)}
                d = drift[k]
                lead_rows = _rows_of(e, len(r1))
                reg = regime[lead_rows]
                bull, bear = np.nanmean(np.where(reg > 0, e[1], np.nan)), np.nanmean(np.where(reg < 0, e[1], np.nan))
                att["дрейф"] = {"demeaned": d, "bull": float(bull), "bear": float(bear),
                                "passed": bool(np.sign(d) == sign and np.sign(bull) == sign and np.sign(bear) == sign)}
                ce = ps.mean_test(clean_means[k][1], runs=100)
                att["данные"] = {"effect": ce["mean"], "p": ce["p"], "passed": bool(np.sign(ce["mean"]) == sign and ce["p"] < .05)}
                with np.errstate(invalid="ignore"):
                    vals = {name: float(np.nanmean(per[name][k][1])) if np.isfinite(per[name][k][1]).sum() >= 100 else math.nan
                            for name, _, _ in periods}
                att["устойчивость"] = {"periods": vals, "passed": _stable(vals, sign)}
                lim = float(np.quantile(np.abs(placebo[k]), .95))
                att["плацебо"] = {"limit": lim, "passed": bool(abs(eff) > lim)}
            elif row["kind"] == "flow":
                fr, fs, ff = c["flow"]
                lp = np.log(m["c"])
                base = np.nanmean((lp[15:] - lp[:-15]) / (c["sig"][:-15] * math.sqrt(15)))
                att["дрейф"] = {"demeaned": eff - 2 * base, "passed": bool(np.sign(eff - 2 * base) == sign)}
                tms = m["t"][fr]
                vals = {}
                for name, lo, hi in periods:
                    msk = np.ones(len(fr), bool)
                    if lo:
                        msk &= tms >= evaluate.ms(lo)
                    if hi:
                        msk &= tms < evaluate.ms(hi)
                    vals[name] = flow_stat(fs[msk], ff[msk])[0]
                att["устойчивость"] = {"periods": vals, "passed": _stable(vals, sign)}
                rng = np.random.default_rng(seed)
                pl = []
                lpv = lp
                for j in range(surrogates):
                    sh = rng.integers(1440, len(lp) - 1440)
                    rr = (fr + sh) % (len(lp) - 16)
                    fw = (lpv[rr + 15] - lpv[rr]) / (c["sig"][rr] * math.sqrt(15))
                    pl.append(flow_stat(fs, fw)[0])
                lim = float(np.nanquantile(np.abs(pl), .95))
                att["плацебо"] = {"limit": lim, "passed": bool(abs(eff) > lim)}
                att["данные"] = {"passed": True, "note": "события только на непрерывных минутах"}
            elif row["kind"] in ("omori", "levels", "energy"):
                rng = np.random.default_rng(seed)
                if row["kind"] == "omori":
                    ex = c["explosions"][0]
                    pl = []
                    for j in range(surrogates):
                        fake = np.sort(rng.integers(240, len(c["z"]) - 240, len(ex)))
                        _, _, _, a, b = ps.omori(np.abs(c["z"]), fake)
                        pl.append(a - b)
                    lim = float(np.nanquantile(np.abs(pl), .95))
                    att["плацебо"] = {"limit": lim, "passed": bool(abs(eff) > lim)}
                    tms = m["t"][ex]
                    vals = {}
                    for name, lo, hi in periods:
                        msk = np.ones(len(ex), bool)
                        if lo:
                            msk &= tms >= evaluate.ms(lo)
                        if hi:
                            msk &= tms < evaluate.ms(hi)
                        _, _, _, a, b = ps.omori(np.abs(c["z"]), ex[msk])
                        vals[name] = a - b
                    att["устойчивость"] = {"periods": vals, "passed": _stable(vals, sign)}
                elif row["kind"] == "levels":
                    s = c["gravity"][60]
                    x = level_entry(s)
                    tms = m["t"][s["row"].astype("i8")]
                    vals = {}
                    for name, lo, hi in periods:
                        msk = np.ones(len(x), bool)
                        if lo:
                            msk &= tms >= evaluate.ms(lo)
                        if hi:
                            msk &= tms < evaluate.ms(hi)
                        vals[name] = float(np.mean(x[msk])) if msk.any() else math.nan
                    att["устойчивость"] = {"periods": vals, "passed": _stable(vals, sign)}
                    reg = _regime(m)[s["row"].astype("i8")]
                    bull, bear = x[reg > 0].mean(), x[reg < 0].mean()
                    att["дрейф"] = {"bull": float(bull), "bear": float(bear), "passed": bool(np.sign(bull) == sign and np.sign(bear) == sign)}
                    att["плацебо"] = {"passed": True, "note": "зеркальный уровень на том же расстоянии уже является плацебо"}
                    rr = s["row"].astype("i8")
                    lp = np.log(np.asarray(m["c"], "f8"))
                    mv = np.where(rr >= 1440, (lp[rr] - lp[np.maximum(rr - 1440, 0)]) * s["side"], np.nan)
                    cells = {}
                    for sg, nm in ((1, "ход за сутки к уровню"), (-1, "ход за сутки от уровня")):
                        q = np.sign(mv) == sg
                        cells[nm] = float(x[q].mean()) if q.sum() >= 100 else math.nan
                    fin = [v for v in cells.values() if math.isfinite(v)]
                    att["размещение плацебо (ход за сутки)"] = {**cells, "passed": bool(len(fin) == 2 and all(np.sign(v) == sign for v in fin))}
                else:
                    vals = {}
                    for name, lo, hi in periods:
                        zz = np.where(_period_mask(m, lo, hi), c["z"], np.nan)
                        vals[name] = ps.block_energy(zz, 10, k.split("|")[1], size=200, runs=49, seed=3)[1]
                    att["устойчивость"] = {"periods_p": vals, "passed": bool(all(v < .05 for v in vals.values()))}
                    flip = ps.block_flip(np.nan_to_num(c["z"]), 60, seed=5, reverse=True)
                    d0, p0 = ps.block_energy(flip, 10, k.split("|")[1], size=300, runs=99, seed=7)
                    att["нуль: блоки со сменой знака и времени"] = {"p_on_null": p0, "passed": bool(p0 > .05)}
                    att["дрейф"] = {"passed": None, "note": "не применимо: расстояние законов, не среднее"}
            row["attacks"] = att
            row["verdict"] = _verdict(att)
    for r in rows:
        r.setdefault("verdict", "не значимо после BY")
    return rows


def _placebo_moments(r1, entries, runs, seed):
    """{key: values}: each moment with its lead (the later factor) shifted by a random offset, which keeps
    both marginal series and destroys their time relation."""
    rng = np.random.default_rng(seed)
    zs = {}
    out = {k: [] for k in entries}
    for _ in range(runs):
        for k, (sym_, x, scale, lag) in entries.items():
            if k.startswith("zumbach"):
                n = len(r1) // 60 * 60
                B = np.asarray(r1[:n], "f8").reshape(-1, 60)
                cv, fv = np.abs(B.sum(1)), np.sqrt((B * B).sum(1))
                with np.errstate(invalid="ignore"):
                    cz = (cv - np.nanmean(cv)) / np.nanstd(cv)
                    fz = (fv - np.nanmean(fv)) / np.nanstd(fv)
                sh = int(rng.integers(len(cz) // 10, len(cz) - len(cz) // 10))
                cl, fl = np.roll(cz, sh), np.roll(fz, sh)
                out[k].append(float(np.nanmean(cz[:-1] * fl[1:] - fz[:-1] * cl[1:])))
                continue
            if scale not in zs:
                zs[scale] = _z(r1, scale)
            zz = zs[scale]
            sh = int(rng.integers(len(zz) // 10, len(zz) - len(zz) // 10))
            lead = np.roll(zz, sh)
            a, b = zz[:-lag] * lead[lag:] ** 2, zz[:-lag] ** 2 * lead[lag:]
            name = k.split("|")[0]
            val = {"gamma": a, "gamma_prime": b, "TR": b - a, "S": a + b}[name]
            with np.errstate(invalid="ignore"):
                out[k].append(float(np.nanmean(val)))
    return out


def _stable(vals, sign):
    """The same sign in every period that has data, at least two of them, the sealed one included."""
    fin = {k: v for k, v in vals.items() if v is not None and math.isfinite(v)}
    return bool(len(fin) >= 2 and "отложенный" in fin and all(np.sign(v) == sign for v in fin.values()))


def _verdict(att):
    failed = [k for k, v in att.items() if v.get("passed") is False]
    if not failed:
        return "подтверждено"
    if failed == ["устойчивость"]:
        return "неустойчиво"
    first = [k for k in failed if k != "устойчивость"][0]
    return f"объясняется: {first}"
