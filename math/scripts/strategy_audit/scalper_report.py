"""Verdicts on the scalping strategies of ``run_scalper``: selection on the past only, sealed 2026, controls, costs, entry checks."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import numpy as np

from . import data, evaluate, run_scalper as R, seconds, stats
from .run_new import forecast

T = {n: i for i, n in enumerate(R.TRADE)}
FIRST = "2023-01-18"
TESTS = ("2024-01-01", "2024-07-01", "2025-01-01", "2025-07-01", evaluate.HOLDOUT)
EARLIER_TRIALS = evaluate.TRIALS + 5784                                          # the audit and the untouched levels looked at this market before
FEES = {"base": (R.TAKER + R.SLIP, R.MAKER), "vip": (3.0e-4 + R.SLIP, 1.0e-4), "zero": (0.0, 0.0)}


# ------------------------------------------------------------------ filters, fixed before any result

def conditions(x):
    f = lambda n: x[:, R.F[n]]                                                   # noqa: E731
    with np.errstate(invalid="ignore"):
        touch = f("touches") >= 2
        squeeze = (f("low_slope_bp") > 0) & (f("pullback_bp") <= 30)
        tape = (f("burst") >= 3) & (f("imbalance_5s") >= .6)
        wall = (f("wall_ratio") >= 3) & (f("eaten") >= .5) & (f("eaten_by_tape") >= .5)
        flat, climax, absorb = np.abs(f("return_24h_pct")) <= 1.5, f("climax") >= 5, f("absorb") >= 2
        near, far, liq = f("wall_near") >= 3, f("vwap_dist_pct") <= -1, f("oi_10m_pct") <= -.3
        every = np.ones(len(x), "?")
        kind = f("level_type")
        bo = {"ALL": every, "TOUCH": touch, "SQUEEZE": touch & squeeze, "TAPE": touch & tape, "WALL": touch & wall, "FULL": touch & squeeze & tape & wall}
        bo |= {n: touch & (kind == i) for i, n in enumerate(R.LEVELS)}
        rv = {"ALL": every, "FLAT": flat, "CLIMAX": climax, "ABSORB": absorb, "WALL": near, "FAR": far, "LIQ": liq, "FULL": climax & far & (absorb | near)}
    return bo, rv


def load(directory):
    ev, fe, pa, tr, n = [], [], [], [], 0
    for f in sorted((Path(directory) / "scalper").glob("????-??-??.npz")):
        with np.load(f) as z:
            t = z["trades"]
            t[:, 0] += n
            n += len(z["events"])
            ev.append(z["events"]), fe.append(z["features"]), pa.append(z["paths"]), tr.append(t)
    return tuple(np.concatenate(v) for v in (ev, fe, pa, tr))


def net_of(t, funding, fees="base"):
    taker, maker = FEES[fees]
    return t[:, T["gross"]] - t[:, T["taker"]] * taker - t[:, T["maker"]] * maker - (funding if fees != "zero" else 0)


def funding_of(t, m):
    """The exchange's rate at the settlements a position was open at (eight hours apart, holds are an hour at most), on what was filled: a grid may hold a third."""
    at = np.flatnonzero(np.isfinite(m["funding"]))
    when, rate = m["t"][at] / 1000, m["funding"][at]
    a, b = np.searchsorted(when, t[:, T["entry_s"]], "right"), np.searchsorted(when, t[:, T["exit_s"]], "right")
    return np.where(b > a, rate[np.minimum(a, len(rate) - 1)], 0.0) * t[:, T["side"]] * (t[:, T["taker"]] + t[:, T["maker"]]) / 2


@R.njit(cache=True)
def _alone(entry, leave):
    keep, free = np.zeros(len(entry), "?"), -1.0
    for i in range(len(entry)):
        if entry[i] > free:
            keep[i] = True
            free = leave[i]
    return keep


def alone(rows, t):
    """One position at a time: signals during a trade are dropped."""
    rows = rows[np.argsort(t[rows, T["entry_s"]], kind="stable")]
    return rows[_alone(t[rows, T["entry_s"]], t[rows, T["exit_s"]])]


def strategies(ev, fe, t, net, m):
    """{name: {variant: trade rows}} and each strategy's default variant."""
    real = np.flatnonzero(t[:, T["control"]] == 0)
    of = t[real, 0].astype(int)
    kind, cfg = ev[of, 1].astype(int), t[real, 1].astype(int)
    group = kind * 1000 + ev[of, 5].astype(int) * (kind >= 2) * 100 + cfg
    order = np.argsort(group, kind="stable")
    marks = np.flatnonzero(np.diff(group[order])) + 1
    rows = {int(group[p[0]]): real[p] for p in np.split(order, marks) if len(p)}
    bo, rv = conditions(fe)
    found, default = {}, {}
    for k, name in enumerate(R.KINDS):
        first = k < 2
        chosen = dict(bo if first else rv)
        if name == "BO_EATEN":
            del chosen["WALL"]                                                   # part of its trigger
        base = k * 1000 + (R.BO_DEFAULT if first else R.SPIKE_DEFAULT * 100 + R.RV_DEFAULT)
        chosen["MODEL"] = model(ev, fe, t, net, rows.get(base, np.empty(0, int)))
        for tag, rule in chosen.items():
            into = {}
            grid = [(c, "/".join((f"sl{s * 1e4:g}", f"m{q}", g))) for c, (s, q, g) in enumerate(R.BO_CFG)] if first else [
                (z * 100 + c, f"{k_ * 100:g}%in{w}s/tp{g * 100:g}/sl{b * 100:g}/{h // 60}m") for z, (k_, w) in enumerate(R.SPIKES) for c, (g, b, h) in enumerate(R.RV_CFG)]
            for code, text in grid:
                if tag == "MODEL" and k * 1000 + code != base:
                    continue                                                     # the model knows the default setting only
                q = rows.get(k * 1000 + code)
                if q is None:
                    continue
                q = q[rule[t[q, 0].astype(int)]]
                if len(q):
                    into[text] = alone(q, t)
                if k * 1000 + code == base:
                    default[f"{name}_{tag}"] = text
            if default.get(f"{name}_{tag}") in into:
                found[f"{name}_{tag}"] = into
    return found, default


def model(ev, fe, t, net, rows):
    """Events whose result a ridge regression, refitted every half year on finished trades only, expects to be positive."""
    out = np.zeros(len(ev), "?")
    if len(rows) < 600:
        return out
    of = t[rows, 0].astype(int)
    order = np.argsort(ev[of, 0], kind="stable")
    of, y = of[order], net[rows][order]
    x = fe[of].astype("f8")
    x = x[:, np.isfinite(x).mean(0) > .5]
    x = np.where(np.isfinite(x), x, np.nanmedian(x, 0))
    guess = forecast(x, y, (ev[of, 0] * 1000).astype("i8"), 3_600_000, evaluate.ms("2027-01-01"))
    with np.errstate(invalid="ignore"):
        out[of[guess > 0]] = True
    return out


# ------------------------------------------------------------------ evaluation

def bp(x):
    return None if x is None or not math.isfinite(x) else round(float(x) * 1e4, 2)


def describe(rows, t, net, funding):
    if not len(rows):
        return {"trades": 0}
    x, q = net[rows], t[rows]
    lo, hi = stats.ratio_interval(q[:, T["entry_s"]] // 86_400, x)
    won, lost = x[x > 0].sum(), -x[x < 0].sum()
    taker = q[:, T["taker"]].mean()
    out = {"trades": len(rows), "per_day": round(len(rows) / max(1, np.ptp(q[:, T["entry_s"]]) / 86_400), 2), "win_rate": round(float((x > 0).mean()), 4),
           "gross_bps": bp(q[:, T["gross"]].mean()), "net_bps": bp(x.mean()), "net_ci": [bp(lo), bp(hi)], "profit_factor": round(won / lost, 3) if lost > 0 else None,
           "hold_median_s": float(np.median(q[:, T["exit_s"]] - q[:, T["entry_s"]])), "mfe_bps": bp(q[:, T["mfe"]].mean()), "mae_bps": bp(q[:, T["mae"]].mean()),
           "exits": {n: round(float((q[:, T["reason"]] == i).mean()), 3) for i, n in enumerate(R.REASONS) if (q[:, T["reason"]] == i).any()},
           "vip_net_bps": bp(net_of(q, funding[rows], "vip").mean()),
           # the taker fee (bp per market order, maker orders free) at which the average trade would end at zero
           "breakeven_taker_bps": bp(q[:, T["gross"]].mean() / taker) if taker else None}
    year = (q[:, T["entry_s"]] * 1000).astype("datetime64[ms]").astype("datetime64[Y]").astype(int) + 1970
    out["years"] = {int(y): [int((year == y).sum()), bp(x[year == y].mean())] for y in np.unique(year)}
    return out


def walk(variants, t, net):
    """The best variant of the past (t-value of its days) is traded in each half year; 2026 uses the choice made on everything before."""
    marks = [evaluate.ms(d) // 1000 for d in TESTS]
    start = evaluate.ms(FIRST) // 1000

    def best(until):
        scores = {}
        for k, rows in variants.items():
            ok = rows[t[rows, T["exit_s"]] < until - 2 * 86_400]
            if len(ok) >= 50:
                d = stats.daily((t[ok, T["exit_s"]] * 1000).astype("i8"), net[ok], start * 1000, int(until) * 1000)
                scores[k] = stats.sharpe(d) * math.sqrt(len(d))
        return max(scores, key=scores.get) if scores else None
    parts, folds = [], []
    for lo, hi in zip(marks[:-1], marks[1:]):
        k = best(lo)
        if k is not None:
            rows = variants[k]
            rows = rows[(t[rows, T["entry_s"]] >= lo) & (t[rows, T["exit_s"]] < hi)]
            parts.append(rows)
            folds.append([k, len(rows), bp(net[rows].mean()) if len(rows) else None])
    k = best(marks[-1])
    rows = variants[k] if k else np.empty(0, int)
    return (np.concatenate(parts) if parts else None), folds, k, rows[t[rows, T["entry_s"]] >= marks[-1]]


def controls(rows, t, net):
    """The trades of the default setting against their own random and opposite twins."""
    ids = t[rows, 0]
    out = {}
    for code, name in ((2, "random"), (1, "opposite")):
        q = np.flatnonzero(t[:, T["control"]] == code)
        q = q[np.isin(t[q, 0], ids)]
        if len(q):
            out[name] = {"gross_bps": bp(t[q, T["gross"]].mean()), "net_bps": bp(net[q].mean())}
            if code == 2:
                mean = np.bincount(t[q, 0].astype(int), t[q, T["gross"]], len(t)) / np.maximum(np.bincount(t[q, 0].astype(int), minlength=len(t)), 1)
                has = np.isin(ids, t[q, 0])
                d = t[rows[has], T["gross"]] - mean[ids[has].astype(int)]
                out["better_than_random_bps"] = [bp(d.mean()), *map(bp, stats.ratio_interval(t[rows[has], T["entry_s"]] // 86_400, d))]
    return out


def followed(ev, fe, paths):
    """Average move after the signal in its direction, before any cost or exit rule."""
    bo, rv = conditions(fe)
    old = ev[:, 0] * 1000 < evaluate.ms(evaluate.HOLDOUT)
    out = {}
    for k, name in enumerate(R.KINDS):
        for tag, rule in (bo if k < 2 else rv).items():
            q = (ev[:, 1] == k) & rule & ((ev[:, 5] == R.SPIKE_DEFAULT) | (k < 2))
            if q.sum() < 30:
                continue
            row = {"events": int((q & old).sum()), "events_2026": int((q & ~old).sum())}
            for when, part in (("before_2026", q & old), ("2026", q & ~old)):
                if part.sum() >= 20:
                    row[when] = {str(a): [bp(np.nanmean(paths[part, i])), *map(bp, stats.ratio_interval(ev[part, 0][np.isfinite(paths[part, i])] // 86_400,
                                                                                                         paths[part, i][np.isfinite(paths[part, i])], runs=500))]
                                 for i, a in enumerate(R.AHEAD)}
            out[f"{name}_{tag}"] = row
    return out


def entry_statistics(ev, fe, t, net, buckets=5):
    """Every default trade by the value of each indicator at its entry; edges and q-values from entries before 2026."""
    sealed, out = evaluate.ms(evaluate.HOLDOUT) / 1000, []
    for k, name in enumerate(R.KINDS):
        cfg = R.BO_DEFAULT if k < 2 else R.RV_DEFAULT
        of = t[:, 0].astype(int)
        rows = np.flatnonzero((t[:, T["control"]] == 0) & (t[:, 1] == cfg) & (ev[of, 1] == k) & ((k < 2) | (ev[of, 5] == R.SPIKE_DEFAULT)))
        when, x = t[rows, T["entry_s"]], net[rows]
        for j, feature in enumerate(R.FEATURES):
            v = fe[of[rows], j].astype("f8")
            seen = np.isfinite(v)
            old, new = seen & (when < sealed), seen & (when >= sealed)
            if old.sum() < 300:
                continue
            edges = np.unique(np.quantile(v[old], np.linspace(0, 1, buckets + 1)[1:-1]))
            which = np.searchsorted(edges, v, side="right")
            for b in range(len(edges) + 1):
                a, z, rest = old & (which == b), new & (which == b), old & (which != b)
                if a.sum() < 50 or not rest.any():
                    continue
                lo, hi = stats.ratio_interval(when[a] // 86_400, x[a], runs=500)
                rlo, rhi = stats.ratio_interval(when[rest] // 86_400, x[rest], runs=500)
                se = math.hypot(hi - lo, rhi - rlo) / 3.92
                out.append({"family": name, "feature": feature, "bucket": b, "lo": float(edges[b - 1]) if b else None, "hi": float(edges[b]) if b < len(edges) else None,
                            "trades": int(a.sum()), "win_rate": float((x[a] > 0).mean()), "net_bps": float(x[a].mean() * 1e4), "ci_low_bps": lo * 1e4,
                            "ci_high_bps": hi * 1e4, "rest_bps": float(x[rest].mean() * 1e4),
                            "p": math.erfc(abs(x[a].mean() - x[rest].mean()) / se / math.sqrt(2)) if se > 0 else 1.0, "sealed_trades": int(z.sum()),
                            "sealed_win_rate": float((x[z] > 0).mean()) if z.any() else None, "sealed_net_bps": float(x[z].mean() * 1e4) if z.any() else None})
    for row, value in zip(out, stats.benjamini_hochberg([x["p"] for x in out]) if out else []):
        row["q"] = float(value)
    return out


def settings(variants, t, net):
    """Every setting that was tried: its trades before 2026 and, apart from them, in 2026."""
    sealed, out = evaluate.ms(evaluate.HOLDOUT) / 1000, []
    for k, rows in variants.items():
        new = t[rows, T["entry_s"]] >= sealed
        old, late = net[rows[~new]], net[rows[new]]
        out.append({"config": k, "trades": len(old), "net_bps": bp(old.mean()) if len(old) else None, "win_rate": round(float((old > 0).mean()), 4) if len(old) else None,
                    "sealed_trades": len(late), "sealed_bps": bp(late.mean()) if len(late) else None})
    return out


# ------------------------------------------------------------------ a second reading of every stored trade

CHECKS = ("signal_known", "book_known", "entry_price", "setup_true", "stop_side", "no_earlier_stop", "exit_price", "result")


def verify(directory, ev, fe, t, rows, m):
    """Plain re-reading of the second rows by other code than the simulation's; one row of ``CHECKS`` per trade."""
    ok = np.zeros((len(rows), len(CHECKS)), "?")
    day_of = (ev[t[rows, 0].astype(int), 0] - 1) // 86_400
    for day in np.unique(day_of):
        x = R.window(directory, str(np.datetime64(int(day), "D")))
        zero = int(day) * 86_400 - R.PAD
        first = int(np.searchsorted(m["t"], day * 86_400_000))
        for r in np.flatnonzero(day_of == day):
            q = t[rows[r]]
            signal, kind, side, level, low, kind_of = ev[int(q[0])]
            f = fe[int(q[0])]
            a, b, s, up = int(q[T["entry_s"]] - zero), int(q[T["exit_s"]] - zero), int(signal - zero) - 1, side > 0
            px, stop, goal, reason, grid = q[T["px"]], q[T["stop"]], q[T["target"]], int(q[T["reason"]]), kind == 3
            quote_in, quote_out, worst = (x["ask_in"], x["bid_in"], x["bid_lo"]) if up else (x["bid_in"], x["ask_in"], x["ask_hi"])
            known = s < a and (grid or a == s + 1)
            good = [known, bool(x["ok"][s] and x["ok"][a:b].all())]
            if grid:
                start = x["bid_in"][s + 1] if up else x["ask_in"][s + 1]
                fall = abs(level - (x["bid"][s] if up else x["ask"][s]))
                offers = [start - side * z * fall for z in (0, .15, .30)]
                live = slice(s + 2, min(b, s + 120) + 1)                         # the bids are cancelled after two minutes
                traded = x["hi"][live] > 0
                deep = (x["lo"][live][traded].min() if up else x["hi"][live][traded].max()) if traded.any() else start
                done = [p for p in offers if (deep < p if up else deep > p)]
                means = [np.mean(offers[:n]) for n in range(1, len(done) + 1)]
                good.append(any(abs(px / v - 1) < 1e-9 for v in means))
            else:
                good.append(abs(px - quote_in[a]) < 1e-6)
            if kind < 2:                                                         # nothing traded beyond the level since it was made
                i = first + (s - R.PAD) // 60
                since = {0: first, 1: first, 2: i - 240, 3: i - 240}[int(kind_of)]
                h = since == i or (m["h"][since:i].max() <= level + 1e-9 if up else m["l"][since:i].min() >= level - 1e-9)
                own = {0: lambda: (m["h"][first:i].max() if up else m["l"][first:i].min()), 1: lambda: (m["h"][first - 1440:first].max() if up else m["l"][first - 1440:first].min()),
                       2: lambda: (m["h"][i - 240:i].max() if up else m["l"][i - 240:i].min()), 3: lambda: round(level / 1000) * 1000}[int(kind_of)]()
                here = x["bid"][s] if up else x["ask"][s]
                near = side * (here - level) >= 0 if kind == 0 else 0 <= side * (level - here) <= 3.1e-4 * level
                good.append(bool(h and abs(own - level) < 1e-6 and near))
            else:
                k, width = R.SPIKES[int(kind_of)]
                part = slice(s - width - 10, s + 1)
                traded = x["hi"][part] > 0
                top, bottom = (x["hi"][part][traded].max(), x["lo"][part][traded].min())
                origin = top if up else bottom
                good.append(bool(abs(origin - level) < 1e-6 and side * (level - low) >= k * level * (1 - 1e-9) and bottom - 1e-6 <= low <= top + 1e-6))
            good.append(side * (px - stop) > 0)
            path = worst[a:b]
            hit = path <= stop + 1e-9 if up else path >= stop - 1e-9
            good.append(not hit[:-1].any() if reason in (R.TIME, R.MOMENTUM, R.FADE) and b > a else not hit.any())
            taker, maker = q[T["taker"]], q[T["maker"]]
            if reason == R.TP:
                fine = (x["hi"][b] > goal - 1e-6) if up else (0 < x["lo"][b] < goal + 1e-6)
            elif reason == R.SL:
                fine = bool(worst[b] <= stop + 1e-9 if up else worst[b] >= stop - 1e-9)
            else:
                fine = True
            good.append(bool(fine))
            last = b if reason in (R.GAP, R.SL) else b - 1
            closing = (x["bid"] if up else x["ask"])[last]                       # the last price known when the next second has none
            if reason == R.GAP:
                out = closing
            elif reason == R.SL:
                after = quote_out[b + 1] if x["ok"][b + 1] else closing
                out = min(stop, after) if up else max(stop, after)
            else:
                out = quote_out[b] if x["ok"][b] else closing
            if grid:
                share = maker / 2 if reason == R.TP else taker
                want = share * side * ((goal if reason == R.TP else out) - px) / start
                same = share > 0 and abs(share * 3 - round(share * 3)) < 1e-9 and round(share * 3) in (len(done), max(1, len(done) - 1))
            else:
                left = taker - 1
                near_goal, far_goal = R.BO_TARGETS[R.BO_CFG[int(q[1])][2]][:2] if kind < 2 else [side * (goal - px) / px] * 2
                want = {1.0: 0.0, .5: .5 * near_goal, 0.0: .5 * (near_goal + far_goal)}.get(left, math.nan) + left * side * (out - px) / px
                same = abs(taker + maker - 2) < 1e-9
            same = same and abs(q[T["gross"]] - want) < 1e-9
            good.append(bool(same))
            ok[r] = good
    return ok


# ------------------------------------------------------------------ all of it

def assess(directory):
    ev, fe, paths, t = load(directory)
    m = data.load(directory)
    m = {k: v[m["t"] >= evaluate.ms("2022-12-01")] for k, v in m.items()}
    funding = funding_of(t, m)
    net = net_of(t, funding)
    found, default = strategies(ev, fe, t, net, m)
    trials = EARLIER_TRIALS + sum(len(v) for v in found.values())
    lo_ms, sealed = evaluate.ms(FIRST), evaluate.ms(evaluate.HOLDOUT)
    print(len(ev), "events", len(t), "trades", len(found), "strategies", sum(len(v) for v in found.values()), "settings", flush=True)
    records, stored = [], {}
    for name, variants in found.items():
        base = variants[default[name]]
        rec = {"strategy": name, "default": default[name], "variants": len(variants), "whole_history": describe(base, t, net, funding), "controls": controls(base, t, net)}
        oos, folds, chosen, new = walk(variants, t, net) if not name.endswith("MODEL") else (None, [], None, base[t[base, T["entry_s"]] * 1000 >= sealed])
        if name.endswith("MODEL"):
            oos, chosen = base[t[base, T["entry_s"]] * 1000 < sealed], default[name]
        if oos is not None and len(oos):
            d = stats.daily((t[oos, T["exit_s"]] * 1000).astype("i8"), net[oos], evaluate.ms(TESTS[0]), sealed)
            rec["walk_forward"] = describe(oos, t, net, funding) | {"folds": folds, "dsr": round(stats.deflated_sharpe(d, trials), 4)}
        rec["holdout"] = describe(new, t, net, funding) | {"variant": chosen}
        many = [v for v in variants.values() if (t[v, T["exit_s"]] * 1000 < sealed).sum() >= 50]
        if many:
            rec["spa_p"] = round(stats.spa(np.array([stats.daily((t[v, T["exit_s"]] * 1000).astype("i8"), net[v], lo_ms, sealed) for v in many])), 4)
        rec["verdict"] = evaluate.judge({**rec, "walk_forward": rec.get("walk_forward") or {"trades": 0}})
        records.append(rec)
        for role, rows in (("BASE", base), ("WF", np.concatenate([oos if oos is not None else np.empty(0, int), new]).astype(int))):
            if len(rows) and not (role == "WF" and name.endswith("MODEL")):
                stored[re.sub(r"[^A-Z0-9]+", "_", f"{name}_{role}")] = rows
    every = np.unique(np.concatenate(list(stored.values())))
    ok = verify(directory, ev, fe, t, every, m)
    bad = {c: int(n) for c, n in zip(CHECKS, (~ok).sum(0)) if n}
    print("checked", len(every), "failed:", bad or "none", flush=True)
    fine = every[ok.all(1)]
    stored = {k: v[np.isin(v, fine)] for k, v in stored.items()}
    entry = entry_statistics(ev, fe, t, net)
    np.savez_compressed(Path(directory) / "scalper-trades.npz", events=ev, features=fe, rows=fine, trades=t[fine], net=net[fine],
                        **{f"v_{k}": np.searchsorted(fine, v) for k, v in stored.items()})
    days = len(list((Path(directory) / "scalper").glob("????-??-??.npz")))
    out = {"days": days, "trials": trials, "events": {n: int((ev[:, 1] == k).sum()) for k, n in enumerate(R.KINDS)}, "records": records, "followed": followed(ev, fe, paths),
           "checked": len(every), "failed_checks": bad, "entry_statistics": entry,
           "configs": {n: settings(v, t, net) for n, v in found.items()}}
    (Path(directory) / "audit-scalper.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    for r in sorted(records, key=lambda r: -((r.get("walk_forward") or {}).get("net_bps") or -1e9)):
        w, o, h, c = r["whole_history"], r.get("walk_forward") or {}, r["holdout"], r["controls"]
        print(f"{r['strategy']:<18}{w['trades']:>7} g{w['gross_bps']} n{w['net_bps']} {w['net_ci']} win{w['win_rate']:.2f} rnd{(c.get('random') or {}).get('gross_bps')}"
              f" | wf {o.get('trades')} g{o.get('gross_bps')} n{o.get('net_bps')} {o.get('net_ci')} dsr{o.get('dsr')} spa{r.get('spa_p')} | 26 {h.get('trades')} g{h.get('gross_bps')} n{h.get('net_bps')} | {r['verdict']}")


# ------------------------------------------------------------------ journal

STRATEGY = ("second_scalper", "1.0")
NOTIONAL = 100.0


def publish(directory, symbol="BTCUSDT"):
    """Verified trades, one reason per signal used and the statistics by indicator. They replace the stored ones: other rules need another version."""
    import os
    from datetime import datetime, timezone

    import psycopg
    at = lambda s: datetime.fromtimestamp(float(s), timezone.utc)                # noqa: E731
    number = lambda v: float(f"{v:.6g}") if math.isfinite(v) else None           # noqa: E731
    found = json.loads((Path(directory) / "audit-scalper.json").read_text(encoding="utf-8"))
    with np.load(Path(directory) / "scalper-trades.npz") as z:
        ev, fe, t, net = z["events"], z["features"], z["trades"], z["net"]
        variants = {k[2:]: z[k] for k in z.files if k.startswith("v_")}
    one = lambda e: int(e[0]) * 1000 + int(e[1]) * 100 + int(e[5]) * 2 + (e[2] > 0)                                         # noqa: E731
    columns = ("strategy_id,strategy_version,symbol,variant,level_id,timeframe,level_type,level_price,level_start,direction,entry_ts,entry_price,"
               "notional,take_profit,stop_loss,exit_ts,exit_price,exit_reason,gross_pnl,fees,net_pnl")
    details = "strategy_id,strategy_version,symbol,signal_id,detail"
    used, count = set(), 0
    with psycopg.connect(os.environ["POSTGRES_DSN"]) as con, con.cursor() as cur:
        for table in ("strategy_journal_trades", "strategy_signal_details"):     # the same rules on corrected or longer data
            cur.execute(f"DELETE FROM {table} WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s)", (*STRATEGY, symbol))
        cur.execute(f"CREATE TEMP TABLE j ON COMMIT DROP AS SELECT {columns} FROM strategy_journal_trades LIMIT 0")
        cur.execute(f"CREATE TEMP TABLE d ON COMMIT DROP AS SELECT {details} FROM strategy_signal_details LIMIT 0")
        with cur.copy(f"COPY j({columns}) FROM STDIN") as copy:
            for name, rows in variants.items():
                if len(name) > 40:
                    raise ValueError(name)
                for r in rows:
                    q, e = t[r], ev[int(t[r, 0])]
                    kind, side = int(e[1]), int(q[T["side"]])
                    start = (e[0] // 86_400 * 86_400 - (86_400 if e[5] == 1 else 0) if e[5] < 2 else e[0] - 14_400) if kind < 2 else e[0] - R.SPIKES[int(e[5])][1]
                    size = (q[T["taker"]] + q[T["maker"]]) / 2                   # a grid may be filled in part
                    used.add(int(q[0]))
                    count += 1
                    copy.write_row((*STRATEGY, symbol, name, one(e), "1s", R.LEVELS[int(e[5])] if kind < 2 else "SPIKE", float(e[3]), at(start),
                                    "LONG" if side > 0 else "SHORT", at(q[T["entry_s"]]), float(q[T["px"]]), NOTIONAL * size, float(q[T["target"]]), float(q[T["stop"]]),
                                    at(q[T["exit_s"]]), float(q[T["px"]] * (1 + side * q[T["gross"]] / size)), R.REASONS[int(q[T["reason"]])],
                                    float(NOTIONAL * q[T["gross"]]), float(NOTIONAL * (q[T["gross"]] - net[r])), float(NOTIONAL * net[r])))
        with cur.copy(f"COPY d({details}) FROM STDIN") as copy:
            for k in sorted(used):
                e = ev[k]
                spike = e[1] >= 2
                copy.write_row((*STRATEGY, symbol, one(e), json.dumps({
                    "kind": R.KINDS[int(e[1])], "side": int(e[2]), "signal_ms": int(e[0]) * 1000, "level": number(e[3]) if not spike else float(e[3]),
                    "extreme": float(e[4]) if spike else None, "spike_window_s": R.SPIKES[int(e[5])][1] if spike else None,
                    "values": {f: number(float(v)) for f, v in zip(R.FEATURES, fe[k])}, "checks": list(CHECKS)})))
        cur.execute(f"INSERT INTO strategy_journal_trades({columns}) SELECT * FROM j ON CONFLICT DO NOTHING")
        cur.execute(f"INSERT INTO strategy_signal_details({details}) SELECT * FROM d ON CONFLICT DO NOTHING")
        names = ("family", "feature", "bucket", "lo", "hi", "trades", "win_rate", "net_bps", "ci_low_bps", "ci_high_bps", "rest_bps", "q", "sealed_trades",
                 "sealed_win_rate", "sealed_net_bps")
        cur.execute("DELETE FROM strategy_entry_stats WHERE strategy_id=%s AND strategy_version=%s AND symbol=%s", (*STRATEGY, symbol))
        cur.executemany(f"INSERT INTO strategy_entry_stats(strategy_id,strategy_version,symbol,{','.join(names)}) VALUES({','.join(['%s'] * 18)})",
                        [(*STRATEGY, symbol, *(x[n] for n in names)) for x in found["entry_statistics"]])
        cur.execute("DELETE FROM strategy_config_stats WHERE strategy_id=%s AND strategy_version=%s AND symbol=%s", (*STRATEGY, symbol))
        said = [(r["strategy"], "*", json.dumps(r, ensure_ascii=False)) for r in found["records"]]
        said += [(name, x["config"], json.dumps({k: v for k, v in x.items() if k != "config"})) for name, tried in found["configs"].items() for x in tried]
        cur.executemany("INSERT INTO strategy_config_stats(strategy_id,strategy_version,symbol,name,config,metrics) VALUES(%s,%s,%s,%s,%s,%s)",
                        [(*STRATEGY, symbol, *r) for r in said])
        cur.execute("""INSERT INTO strategy_journal_state(strategy_id,strategy_version,symbol,first_ts,through,minutes,status)
          VALUES(%s,%s,%s,%s,%s,%s,'CURRENT') ON CONFLICT(strategy_id,strategy_version,symbol) DO UPDATE SET
          through=EXCLUDED.through,minutes=EXCLUDED.minutes,updated_at=now()""", (*STRATEGY, symbol, at(ev[0, 0]), at(ev[-1, 0]), found["days"] * 1440))
    print(count, "trades,", len(used), "signals,", len(found["entry_statistics"]), "entry statistics stored")
