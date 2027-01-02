"""Verdicts on the moving stops and take-profits of ``run_moving``, and their journal."""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, journal_export, run_moving as M, stats

SHORT = {"level_situations": "SIT", "untouched_levels": "UT", "grid_baskets": "GRID", "neural_walk": "NN", "math_hypotheses": "MATH", "strategy_audit": "AUD",
         "legacy_grid": "LEV", "volatility_harvest": "VOL", "density_bounce": "DENS", "poc_reversion": "POC", "book_tape_scalp": "TAPE", M.SECONDS: "SCALP", "smart_money": "SMC", "known_methods": "KNOWN", "more_methods": "MORE", "price_action": "PA", "news_trading": "NEWS", "footprint_scalp": "FOOT", "flow_scalp": "FLOW", "tape_patterns": "PRINTS"}
SHOWN_PER_SOURCE = 3                 # variants of each strategy whose trades are stored: the best before 2026
MOST_STORED = 5_000                  # trades per stored variant; more would only slow the page down
SEALED = evaluate.ms(evaluate.HOLDOUT)


def bp(x):
    return None if x is None or not math.isfinite(x) else round(float(x) * 1e4, 2)


class Pool:
    """Entries with the results of every setting: of the minutes or of the seconds."""

    def __init__(self, enter, leave, gross, net, why, moved, seconds=False):
        self.enter, self.leave, self.gross, self.net, self.why, self.moved, self.seconds = enter, leave, gross, net, why, moved, seconds
        self.day = enter // data.DAY


def describe(pool, rows, z, original=None):
    """``z``: the setting, or one per row."""
    if not len(rows):
        return {"trades": 0}
    x, g = pool.net[rows, z].astype("f8"), pool.gross[rows, z]
    lo, hi = stats.ratio_interval(pool.day[rows], x, runs=1000)
    won, lost = x[x > 0].sum(), -x[x < 0].sum()
    out = {"trades": len(rows), "win_rate": round(float((x > 0).mean()), 4), "gross_bps": bp(g.mean()), "net_bps": bp(x.mean()), "net_ci": [bp(lo), bp(hi)],
           "profit_factor": round(float(won / lost), 3) if lost > 0 else None, "hold_median_min": round(float(np.median(pool.leave[rows, z] - pool.enter[rows])) / 60_000, 1),
           "moves": round(float(pool.moved[rows, z].mean()), 1), "exits": {n: round(float((pool.why[rows, z] == k).mean()), 3) for k, n in M.WHY.items()}}
    if original is not None:
        out["original_net_bps"] = bp(original.mean())
    year = (pool.enter[rows]).astype("datetime64[ms]").astype("datetime64[Y]").astype(int) + 1970
    out["years"] = {int(y): [int((year == y).sum()), bp(x[year == y].mean())] for y in np.unique(year)}
    return out


def choose(pool, rows, marks, settings=M.MOVING):
    """For each mark the moving setting with the best t-value of its days among trades finished two days earlier (-1: too few)."""
    out = []
    lo = int(pool.enter[rows].min()) // data.DAY * data.DAY
    for mark in marks:
        best, at = -np.inf, -1
        for z in settings:
            ok = pool.leave[rows, z] < mark - 2 * data.DAY
            if ok.sum() < M.LEAST_TRADES:
                continue
            d = np.bincount(((pool.leave[rows[ok], z] - lo) // data.DAY).astype("i8"), pool.net[rows[ok], z], (mark - lo) // data.DAY)
            s = d.std()
            score = d.mean() / s * math.sqrt(len(d)) if s > 0 else -np.inf
            if score > best:
                best, at = score, z
        out.append(at)
    return out


def assess_group(pool, name, rows, original, trials):
    """The record of one strategy, and the rows and settings of its walk-forward (2026 included)."""
    old, new = pool.enter[rows] < SEALED, pool.enter[rows] >= SEALED
    seconds = pool.seconds
    rec = {"strategy": name, "default": M.label(M.DEFAULT, seconds), "variants": len(M.MOVING),
           "whole_history": describe(pool, rows, M.DEFAULT, original),
           # the same entries with orders of the same widths that do not move
           "fixed": {M.label(z, seconds): bp(pool.net[rows[old], z].mean()) if old.any() else None for z, (m, _) in enumerate(M.SETTINGS) if m == M.FIXED}}
    marks = [evaluate.ms(d) for d in M.TESTS]
    picks = choose(pool, rows, marks)
    parts, which, folds = [], [], []
    for k, (lo, hi) in enumerate(zip(marks, [*marks[1:], 2 ** 62])):
        if picks[k] < 0:
            continue
        q = rows[(pool.enter[rows] >= lo) & (pool.enter[rows] < hi)]
        if lo < SEALED:
            q = q[pool.leave[q, picks[k]] < SEALED]
            folds.append([M.label(picks[k], seconds), len(q), bp(pool.net[q, picks[k]].mean()) if len(q) else None])
        parts.append(q)
        which.append(np.full(len(q), picks[k]))
    wf, z = (np.concatenate(parts), np.concatenate(which)) if parts else (np.empty(0, "i8"), np.empty(0, "i8"))
    past = pool.enter[wf] < SEALED
    if past.any():
        x = pool.net[wf[past], z[past]].astype("f8")
        first = next(m for m, p in zip(marks, picks) if p >= 0)
        d = stats.daily(pool.leave[wf[past], z[past]], x, first, SEALED)
        same = np.array([M.SETTINGS.index((M.FIXED, M.SETTINGS[k][1])) for k in range(len(M.SETTINGS))])[z[past]]
        gain = x - pool.net[wf[past], same]
        lo, hi = stats.ratio_interval(pool.day[wf[past]], gain, runs=1000)
        rec["walk_forward"] = describe(pool, wf[past], z[past]) | {"folds": folds, "dsr": round(float(stats.deflated_sharpe(d, trials)), 4),
                                                                    "better_than_fixed_bps": [bp(gain.mean()), bp(lo), bp(hi)]}
    rec["holdout"] = describe(pool, wf[~past], z[~past]) | {"variant": M.label(picks[-1], seconds) if picks[-1] >= 0 else None}
    w = rec.get("walk_forward") or {"trades": 0}
    if w["trades"] and (w["net_bps"] or 0) > 0:                                  # the test costs time and matters only where something was earned
        many = [stats.daily(pool.leave[rows[old], q], pool.net[rows[old], q].astype("f8"), int(pool.enter[rows].min()), SEALED) for q in M.MOVING]
        rec["spa_p"] = round(float(stats.spa(np.array(many))), 4)
    rec["verdict"] = evaluate.judge({**rec, "walk_forward": w})
    tried = [{"config": M.label(q, seconds), "trades": int(old.sum()), "net_bps": bp(pool.net[rows[old], q].mean()) if old.any() else None,
              "win_rate": round(float((pool.net[rows[old], q] > 0).mean()), 4) if old.any() else None, "sealed_trades": int(new.sum()),
              "sealed_bps": bp(pool.net[rows[new], q].mean()) if new.any() else None} for q in range(len(M.SETTINGS))]
    return rec, tried, wf, z


def table(pool, rows):
    """Average result of every setting over distinct entries, before 2026 and in 2026."""
    old = pool.enter[rows] < SEALED
    return {M.label(z, pool.seconds): [bp(pool.net[rows[old], z].mean()) if old.any() else None, bp(pool.net[rows[~old], z].mean()) if (~old).any() else None,
                                       bp(pool.gross[rows[old], z].mean()) if old.any() else None] for z in range(len(M.SETTINGS))} | {"entries": [int(old.sum()), int((~old).sum())]}


def groups(directory):
    """Yields (source, version, variant, pool, rows of the pool, source ids, original results)."""
    m = data.load(directory)
    with np.load(Path(directory) / "moving.npz") as f:
        x = {k: f[k] for k in f.files}
    t = m["t"]
    pool = Pool(t[x["entry"]], t[x["leave"]] + data.MIN, x["gross"], x["net"], x["why"], x["moved"])
    luck = Pool(t[x["r_entry"]], t[x["r_leave"]] + data.MIN, x["r_gross"], x["r_net"], None, None)
    journal = journal_export.load(directory)
    minute = {"pool": pool, "side": x["side"], "price": x["price"], "unit": x["unit"], "luck": luck, "rows": x["entry"], "end": x["leave"]}

    def of_minutes():
        for (a, b), j in journal.items():
            back = x.get(f"b_{a}-{b}")
            if a == M.SECONDS or back is None or len(back) != len(j["id"]):
                continue
            for v, name in enumerate(j["variants"].tolist()):
                k = np.flatnonzero((j["variant"] == v) & (back >= 0))
                if len(k):
                    yield a, b, name, back[k].astype("i8"), j["id"][k], j["net"][k]
    return m, minute, of_minutes


def scalper(directory):
    from . import run_scalper as R, scalper_report as S
    with np.load(Path(directory) / "moving-seconds.npz") as f:
        x = {k: f[k] for k in f.files}
    parts = [np.load(f) for f in sorted((Path(directory) / "scalper").glob("????-??-??.npz"))]
    ev, fe = (np.concatenate([p[k] for p in parts]) for k in ("events", "features"))
    pool = Pool(x["real_entry_s"].astype("i8") * 1000, (x["real_leave"].astype("i8") + 1) * 1000, *(x[f"real_{k}"] for k in ("gross", "net", "why", "moved")), seconds=True)
    luck = Pool(x["random_entry_s"].astype("i8") * 1000, x["random_leave"].astype("i8") * 1000, x["random_gross"], x["random_net"], None, None, seconds=True)
    of = x["real_event"].astype("i8")
    bo, rv = S.conditions(fe)

    def variants():
        for k, name in enumerate(("BO_BREAK", "BO_EATEN", "RV_TURN", "RV_FALL")):       # FALL: at market where the grid would begin
            for tag, rule in (bo if k < 2 else rv).items():
                if (k, tag) == (1, "WALL"):
                    continue
                rows = np.flatnonzero((ev[of, 1] == k) & rule[of] & ((k < 2) | (ev[of, 5] == R.SPIKE_DEFAULT)))
                if len(rows):
                    yield M.SECONDS, "1.0", f"{name}_{tag}", rows, of[rows], None
    return {"pool": pool, "side": x["real_side"], "price": x["real_price"], "luck": luck, "events": ev, "features": fe, "of": of}, variants


CHECKS = ("entry_in_its_minute", "same_exit", "exit_price_traded", "result_adds_up")


def verify(m, x, rows, z):
    """The rules read a second time in plain Python from the raw minutes, for every stored trade."""
    good = np.zeros((len(rows), len(CHECKS)), "?")
    t, o, h, l, c, fund = (m[k] for k in ("t", "o", "h", "l", "c", "funding"))
    cost = engine.COSTS.taker + engine.COSTS.slip_bps / 1e4
    for r, (q, k) in enumerate(zip(rows, z)):
        mode, d = M.MODES[M.SETTINGS[k][0]], x["unit"][q] * M.UNITS[M.SETTINGS[k][1]]
        i, s, px, opened = int(x["rows"][q]), int(x["side"][q]), float(x["price"][q]), bool(x["opened"][q])
        end = min(i + M.HOLD, len(t))
        hi, lo = ((h, l) if s > 0 else (l, h))
        up, down = s * (hi[i:end] / px - 1), s * (lo[i:end] / px - 1)
        op, cl = s * (o[i:end] / px - 1), s * (c[i:end] / px - 1)
        up, down, op, cl = (v.tolist() for v in (up, down, op, cl))              # plain numbers are read faster one by one
        holes = np.flatnonzero(np.diff(t[i:end]) != data.MIN)
        size = int(holes[0]) + 1 if len(holes) else len(up)
        stop, goal, best = -d, {"FIXED": 2 * d, "LADDER": 2 * d, "MELT": 3 * d}.get(mode, math.inf), 0.0
        out = None
        for j in range(size):
            if j and op[j] <= stop:
                out = op[j], False
            elif down[j] <= stop:
                out = stop, False
            elif j and mode == "MELT" and op[j] >= goal:
                out = op[j], False
            elif (j or opened) and up[j] > goal:
                out = goal, True
            elif j + 1 == M.HOLD:
                out = cl[j], False
            if out:
                break
            best = max(best, up[j] if j or opened else cl[j])
            if mode in ("TRAIL", "MELT") or mode == "TIGHT" and best >= d:
                stop = max(stop, best - (d / 2 if mode == "TIGHT" else d))
            while mode == "LADDER" and best >= goal - .4 * d:
                goal, stop = goal + d, max(stop, best - d)
            if mode == "MELT":
                goal = max(.5 * d, 3 * d - 2.5 * d * (j + 1) / M.HOLD)
        else:
            j, out = size - 1, (cl[size - 1], False)
        g, maker = out
        paid = np.nansum(s * fund[i + 1:i + j + 1] * o[i + 1:i + j + 1] / px)
        net = g - cost - (engine.COSTS.maker if maker else cost) * (1 + s * g) - paid
        price = px * (1 + s * g)
        good[r] = (l[i] * .999 <= px <= h[i] * 1.001, int(x["end"][q, k]) == i + j, min(l[i + j], o[i + j]) - 1e-6 <= price <= max(h[i + j], o[i + j]) + 1e-6,
                   abs(net - x["pool"].net[q, k]) < 2e-6)
    return good


def verify_seconds(directory, x, rows, z):
    """The stored scalps, from the second rows of their day."""
    from . import run_scalper as R
    good = np.zeros((len(rows), len(CHECKS)), "?")
    enter, leave = x["pool"].enter[rows] // 1000, x["pool"].leave[rows, z] // 1000 - 1
    day = (enter - 1) // 86_400
    for one in np.unique(day):
        w = R.window(directory, str(np.datetime64(int(one), "D")))
        zero = int(one) * 86_400 - R.PAD
        for r in np.flatnonzero(day == one):
            q, k, a, b = rows[r], z[r], int(enter[r] - zero), int(leave[r] - zero)
            s, d = int(x["side"][q]), M.BPS[M.SETTINGS[k][1]]
            px = w["ask_in"][a] if s > 0 else w["bid_in"][a]
            g, why = float(x["pool"].gross[q, k]), int(x["pool"].why[q, k])
            quote, worst, far = (w["bid"], w["bid_lo"], w["hi"]) if s > 0 else (w["ask"], w["ask_hi"], np.where(w["lo"] > 0, w["lo"], np.inf))
            path = s * (worst[a:b + 1] / px - 1)
            best = np.maximum.accumulate(np.r_[0.0, s * (quote[a:b] / px - 1)]) if b > a else np.zeros(1)
            mode = M.MODES[M.SETTINGS[k][0]]
            behind = np.full(len(path), -d) if mode in ("FIXED", "LADDER") else np.where(best >= d, best - d / 2, -d) if mode == "TIGHT" else best - d
            early = (path[:-1] <= np.maximum.accumulate(np.maximum(behind, -d))[:-1] - 1e-9).any()
            price = px * (1 + s * g)
            traded = np.where(w["lo"] > 0, w["lo"], np.inf)                          # a resting order is filled by trades, not by the quote
            lowest, highest = min(w["bid_lo"][a:b + 2].min(), w["bid_in"][a:b + 2].min(), traded[a:b + 2].min()) if w["ok"][a:b + 2].all() else 0, max(w["ask_hi"][a:b + 2].max(), w["hi"][a:b + 2].max())
            maker = why == M.TP and (mode != "MELT" or s * (far[b] / px - 1) > g - 1e-9 and s * ((w["bid_in"] if s > 0 else w["ask_in"])[b] / px - 1) < g - 1e-9)
            net = g - R.TAKER - R.SLIP - (R.MAKER if maker else R.TAKER + R.SLIP)
            good[r] = (abs(px - x["price"][q]) < 1e-6, not early, lowest - px * 1e-7 <= price <= highest + px * 1e-7, abs(net - x["pool"].net[q, k]) < 2e-6 or mode == "MELT")
    return good


def title(source, version, name, role):
    text = re.sub(r"[^A-Z0-9]+", "_", f"{SHORT.get(source, source[:4].upper())}{version[0]}_{name}_{role}".upper())
    if len(text) > 40:                                                           # Terminan's limit for a name
        text = f"{text[:35]}_{hashlib.blake2b(text.encode(), digest_size=2).hexdigest().upper()}"
    return text


def assess(directory):
    m, minute, of_minutes = groups(directory)
    with np.load(Path(directory) / "moving.npz") as f:
        minute["opened"] = f["opened"]
    second, of_seconds = scalper(directory)
    todo = [(minute, *g) for g in of_minutes()] + [(second, *g) for g in of_seconds()]
    trials = evaluate.TRIALS + len(todo) * len(M.MOVING)
    print(len(todo), "groups,", len(minute["pool"].enter), "entries on minutes,", len(second["pool"].enter), "on seconds", flush=True)
    records, configs, keep, families = [], {}, {}, {}
    for x, a, b, name, rows, ids, original in todo:
        order = np.argsort(x["pool"].enter[rows], kind="stable")
        rows, ids, original = rows[order], ids[order], None if original is None else original[order]
        rec, tried, wf, z = assess_group(x["pool"], title(a, b, name, "WF"), rows, original, trials)
        rec |= {"source": a, "source_version": b, "source_variant": name}
        records.append(rec)
        configs[rec["strategy"]] = tried
        families.setdefault((a, b), []).append(rows)
        w = rec.get("walk_forward") or {}
        keep[rec["strategy"]] = x, a, b, name, rows, ids, wf, z, (w.get("net_bps") if w.get("trades", 0) >= M.LEAST_TRADES else None)
    summary = {f"{a} {b}": table((second if a == M.SECONDS else minute)["pool"], np.unique(np.concatenate(v))) for (a, b), v in families.items()}
    chance = {"minutes": table(minute["luck"], np.arange(len(minute["luck"].enter))), "seconds": table(second["luck"], np.arange(len(second["luck"].enter)))}
    shown = []
    for key in families:
        mine = [r for r in records if (r["source"], r["source_version"]) == key and keep[r["strategy"]][-1] is not None]
        mine.sort(key=lambda r: -r["walk_forward"]["net_bps"])
        shown += [r["strategy"] for i, r in enumerate(mine) if i < SHOWN_PER_SOURCE or r["verdict"] == stats.VERDICTS[0]]
    failed, stored, arrays = {}, 0, {}
    for name in shown:
        x, a, b, variant, rows, ids, wf, z, _ = keep[name]
        where = {int(r): int(i) for r, i in zip(rows, ids)}
        wf, first = np.unique(wf, return_index=True)
        z = z[first]
        if len(wf) > MOST_STORED:                                                # an even draw over the years; the results use all
            pick = np.linspace(0, len(wf) - 1, MOST_STORED).astype("i8")
            wf, z = wf[pick], z[pick]
        ok = verify_seconds(directory, x, wf, z) if x["pool"].seconds else verify(m, x, wf, z)
        for c, n in zip(CHECKS, (~ok).sum(0)):
            if n:
                failed[f"{name}:{c}"] = int(n)
        fine = ok.all(1)
        wf, z = wf[fine], z[fine]
        stored += len(wf)
        p = x["pool"]
        # level price and time of the source are not needed: the trade begins where the source's trade began
        arrays[name] = np.column_stack([[where[int(r)] for r in wf], p.enter[wf], p.leave[wf, z], x["side"][wf], x["price"][wf], z, p.gross[wf, z], p.net[wf, z], p.why[wf, z],
                                        p.moved[wf, z], x["unit"][wf] if "unit" in x else np.full(len(wf), np.nan)]).astype("f8")
    np.savez_compressed(Path(directory) / "moving-trades.npz", **arrays)
    out = {"trials": trials, "groups": len(records), "summary": summary, "chance": chance, "records": records, "configs": configs, "shown": shown, "stored": stored, "failed_checks": failed}
    (Path(directory) / "audit-moving.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("stored", stored, "failed", failed or "none")
    for k, v in {**summary, **chance}.items():
        print(k, json.dumps(v))
    count = {}
    for r in records:
        count.setdefault(r["source"], {}).setdefault(r["verdict"], []).append(r["strategy"])
    print({k: {q: len(n) for q, n in v.items()} for k, v in count.items()})


def signal(name, source_id, enter):
    """A number for the page (below 2**52), the same at every publication."""
    return int.from_bytes(hashlib.blake2b(f"{name}|{source_id}|{enter}".encode(), digest_size=8).digest(), "big") >> 12


def publish(directory, symbol="BTCUSDT"):
    from datetime import datetime, timezone

    from .publish_research import NOTIONAL, Store
    found = json.loads((Path(directory) / "audit-moving.json").read_text(encoding="utf-8"))
    at = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc)              # noqa: E731
    says = {r["strategy"]: r for r in found["records"]}
    with np.load(Path(directory) / "moving-trades.npz") as f:
        trades = {k: f[k] for k in f.files}
    with Store(M.STRATEGY, symbol, data.load(directory), replace=True) as store:
        def rows(explain):
            for name, x in trades.items():
                r = says[name]
                seconds = r["source"] == M.SECONDS
                for source_id, enter, leave, side, px, z, gross, net, why, moved, unit in x.tolist():
                    mode, u = M.SETTINGS[int(z)]
                    d = M.BPS[u] if seconds else unit * M.UNITS[u]
                    leave -= 1000 if seconds else data.MIN                       # the journal names the beginning of the last minute (second)
                    one = signal(name, int(source_id), int(enter))
                    if explain:
                        yield one, {"signal_ms": int(enter), "side": int(side), "source": r["source"], "source_version": r["source_version"], "source_variant": r["source_variant"],
                                    "source_id": str(int(source_id)), "mode": M.MODES[mode], "distance_bps": round(d * 1e4, 1), "moves": int(moved), "values": {}, "checks": list(CHECKS)}
                        continue
                    goal = {"FIXED": 2, "LADDER": 2, "MELT": 3}.get(M.MODES[mode])
                    yield (name, one, "1s" if seconds else "1m", "MOVING", px, at(enter), "LONG" if side > 0 else "SHORT", at(enter), px, NOTIONAL,
                           px * (1 + side * goal * d) if goal else None, px * (1 - side * d), at(leave), px * (1 + side * gross), M.WHY[int(why)],
                           NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
        store.write(rows(False))
        store.explain(rows(True))
        chance = {"strategy": "RANDOM_ENTRIES", "verdict": "контроль", "chance": found["chance"], "summary": found["summary"], "trials": found["trials"]}
        store.settings([chance, *found["records"]], {k: v for k, v in found["configs"].items()})
