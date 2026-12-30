"""Footprint trading as simulated strategies: absorption, stacked imbalance, exhaustion and the rest, at levels and away from them.

    python -m strategy_audit.run_footprint assess <directory> [FRAME ...]   (footprint-<frame>.json, footprint-<frame>-trades.npz)
    python -m strategy_audit.run_footprint patterns <directory>             (footprint-patterns.json: what follows a signal, without any exit rule)
    python -m strategy_audit.run_footprint report <directory>               (audit-footprint.json and the summary)
    python -m strategy_audit.run_footprint publish <directory>              (POSTGRES_DSN; ``footprint_scalp 1.0``)

SET-UPS are those of ``footprint``, on bars of 5 and 15 minutes, one hour, equal volume (``VOL``) and equal height (``RANGE``).
ENTRY at the open of the minute after the bar is complete; ``STACK3 STACK4`` by a limit order at the border of the zone, waiting 48
usual bars. The program sets both orders at the entry: STOP behind the structure the set-up names and a tenth of a usual bar more, at least
``LEAST`` away; TARGET one, two or three times that distance, or ``next``: the nearest level ahead (at least one distance away, else no
trade), for ``UNFIN`` the unfinished top itself.
MANAGEMENT ``hold``: both stay. ``even``: stop to the entry plus costs after one distance in favour. ``trail``: the stop then follows one
distance behind the best price. ``check``: out at market when the next bar does not confirm (delta not with the trade, or the close on the
wrong side of its POC). ``all``: check, even and trail together.

CONTEXT ``ANY``; ``LEVEL``: the low (high) of the set-up lies within a quarter of a usual bar (at least ``NEAR``) of the day's low (high), of
yesterday's high, low, value area or POC, or of the day's VWAP; ``OFF``: it does not; ``BUSY``: at a level while the last hour traded more
than an ordinary hour of the last seven days.

One position at a time per strategy ``FP_<bars>_<set-up>_<context>``. 20 settings each; the setting of each half year is chosen on the
years before it, 2026 is sealed (``evaluate``). ``2r/hold`` is reported for the whole history. Costs as everywhere: taker 5.5 bp + 2 bp
slippage, maker 2 bp, funding. Within a minute the stop always comes first, which is hard on stops of ten or twenty points.
Written before any return was looked at.
"""
from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, footprint as fp, footprint_bars as fb, levels as lv, managed, stats

STRATEGY = ("footprint_scalp", "1.0")
FRAMES = {"5M": 5, "15M": 15, "1H": 60, "VOL": 10, "RANGE": 10}                  # usual minutes of a bar
HOLD, PAD, LEAST, NEAR, SPAN = 48, .1, .001, .0005, .25
TARGETS, MANAGE = ("1r", "2r", "3r", "next"), ("hold", "even", "trail", "check", "all")
CONTEXTS = ("ANY", "LEVEL", "OFF", "BUSY")
DEFAULT = "2r/hold"
FEWEST, SAMPLE = 30, 40
LEVELS = ("day", "prev_high", "prev_low", "value_high", "value_low", "prev_poc", "vwap")
CHECKS = ("signal_before_fill", "fill_price", "exit_matches_prices", "result_adds_up")
HORIZONS = (15, 60, 240)


def title(frame, setup, context):
    return f"FP_{frame}_{setup}_{context}"


# ------------------------------------------------------------------ levels known at a minute

def level_table(m):
    """(minutes, side, LEVELS): prices known at the open of each minute; ``day`` is the day's low for a long, its high for a short."""
    day = m["t"] // data.DAY
    n = len(day)
    out = np.full((n, 2, len(LEVELS)), np.nan, "f4")
    start = np.flatnonzero(np.r_[True, day[1:] != day[:-1]])
    where = np.repeat(np.arange(len(start)), np.diff(np.r_[start, n]))
    for a, e in zip(start, np.r_[start[1:], n]):
        if e - a > 60:                                                           # an hour old at least
            out[a + 60:e, 0, 0] = np.minimum.accumulate(m["l"][a:e - 1])[59:]
            out[a + 60:e, 1, 0] = np.maximum.accumulate(m["h"][a:e - 1])[59:]
            v = np.nan_to_num(m["v"][a:e])
            total = np.cumsum(v)
            with np.errstate(invalid="ignore", divide="ignore"):
                out[a + 60:e, :, 6] = (np.cumsum(v * (m["h"][a:e] + m["l"][a:e] + m["c"][a:e]) / 3) / total)[59:-1, None]
    high, low = np.maximum.reduceat(m["h"], start), np.minimum.reduceat(m["l"], start)
    days, area = lv.day_profiles(m)
    at = {int(d): k for k, d in enumerate(days)}
    known = np.full((len(start), 5), np.nan)
    for q in range(1, len(start)):
        k = at.get(int(day[start[q]]) - 1)
        if k is not None:
            known[q] = high[q - 1], low[q - 1], area[1][k], area[2][k], area[0][k]
    out[:, :, 1:6] = known[where][:, None, :]
    return out


def busy(m):
    """Whether the hour before each minute traded more than an ordinary hour of the seven days before."""
    s = np.cumsum(np.r_[0.0, np.nan_to_num(m["v"])])
    i = np.arange(len(m["t"]))
    return s[i] - s[np.maximum(i - 60, 0)] > (s[i] - s[np.maximum(i - 10_080, 0)]) / 168


# ------------------------------------------------------------------ signals and their trades

class World:
    """The minutes, the bars of one frame seen from both sides, and what is known at each of them."""

    def __init__(self, m, bars, frame):
        self.m, self.frame, self.width = m, frame, FRAMES[frame]
        self.sides = {1: fp.Bars(bars), -1: fp.Bars(fp.flip(bars))}
        self.up = self.sides[1]
        self.open = np.searchsorted(m["t"], self.up.t1, side="left" if frame in fb.FRAMES else "right")      # first minute that opens after the bar
        self.levels, self.busy = level_table(m), busy(m)
        x, n = self.up, len(m["t"])
        ok = x.c - x.poc > 0
        after = {1: (x.delta > 0) & ok, -1: (x.delta < 0) & (x.c < x.poc)}
        self.confirms = after
        self.last = n - 1

    def signals(self, setup):
        """Signals with their entry (row, price), stop and context; an order that was never filled is not among them."""
        z, m = fp.find(setup, self.sides), self.m
        first = self.open[z["i"]]
        ok = first + 1 < len(m["t"])
        ok[ok] &= engine.unbroken(m["t"], first[ok]) & (m["t"][first[ok]] - self.up.t1[z["i"][ok]] <= data.MIN)
        z, first = {k: v[ok] for k, v in z.items()}, first[ok]
        s, usual = z["side"], self.up.usual_range[z["i"]]
        rests = setup in fp.RESTING
        if rests:
            away = (m["o"][first] - z["limit"]) * s > 0                          # the market must still be beyond the zone
            row = np.where(away, managed.fills(m["h"], m["l"], first, first + fp.WAIT * self.width, s, z["limit"]), -1)
            price = z["limit"]
        else:
            row, price = first, m["o"][first]
        k = np.flatnonzero(row >= 0)
        k = k[np.argsort(row[k], kind="stable")]
        z = {a: v[k] for a, v in z.items()}
        s, row, price, usual, first = s[k], row[k], price[k], usual[k], first[k]
        behind = z["stop"] - s * PAD * usual
        good = (price - behind) * s > 0
        risk = np.maximum(np.where(good, (price - behind) * s, 0), LEAST * price)
        z.update(first=first, row=row, price=price, risk=risk, sl=np.where(good, np.round(price - s * risk, 1), np.nan), usual=usual, rests=rests)
        near = self.levels[first, (s < 0) * 1]                                   # what was known when the signal was
        gap = np.abs(near - z["stop"][:, None])
        far = np.where(np.isfinite(gap), gap, np.inf)
        z["level"] = np.where(far.min(1) <= np.maximum(SPAN * usual, NEAR * price), far.argmin(1), -1)
        z["busy"] = self.busy[first]
        ahead = (near - price[:, None]) * s[:, None]
        other = self.levels[first, (s > 0) * 1, 0]                               # the day's far end
        ahead = np.column_stack([ahead, (other - price) * s])
        ahead = np.where(ahead >= risk[:, None], ahead, np.inf).min(1)
        goal = np.where(np.isfinite(ahead), price + s * ahead, np.nan)
        z["next"] = np.where((z["goal"] - price) * s >= LEAST * price, z["goal"], np.nan) if setup == "UNFIN" else goal
        # the bar after the one the position was opened in, or after the signal's own when it was opened at once
        q = np.searchsorted(self.up.t0, m["t"][row] + data.MIN) if rests else z["i"] + 1
        there = q < self.up.n
        q = np.minimum(q, self.up.n - 1)
        fine = np.where(s > 0, self.confirms[1][q], self.confirms[-1][q])
        z["cut"] = np.where(there & ~fine & (self.open[q] > row), self.open[q], -1)
        return z

    def trades(self, z):
        """{setting: (Trades, last stops)}."""
        out, s = {}, z["side"]
        for goal in TARGETS:
            sl = z["sl"]
            if goal == "next":
                target = np.round(z["next"], 1)
                sl = np.where(np.isfinite(target) & ((target - z["price"]) * s > 0), sl, np.nan)
            else:
                target = np.round(z["price"] + s * int(goal[0]) * z["risk"], 1)
            for way in MANAGE:
                out[f"{goal}/{way}"] = managed.simulate(self.m, z["row"], z["price"], z["rests"], s, sl, target, HOLD * self.width, z["cut"] if way in ("check", "all") else None,
                                                        way in ("even", "all"), way in ("trail", "all"))
        return {k: v for k, v in out.items() if len(v[0])}


def choose(z, context):
    k = {"ANY": np.ones(len(z["i"]), "?"), "LEVEL": z["level"] >= 0, "OFF": z["level"] < 0, "BUSY": (z["level"] >= 0) & z["busy"]}[context]
    return {a: v[k] if isinstance(v, np.ndarray) else v for a, v in z.items()}


def verify(world, z, tr, last, setting, sample=SAMPLE):
    """A sample of trades read again by other code: {check: failures}."""
    m, way = world.m, setting.split("/")[1]
    pick = np.random.default_rng(len(tr)).permutation(len(tr))[:sample]
    bad = dict.fromkeys(CHECKS, 0)
    for k in pick.tolist():
        q, i = int(tr.signal[k]), int(tr.entry[k])
        s, p = int(z["side"][q]), float(z["price"][q])
        bad["signal_before_fill"] += not world.up.t1[z["i"][q]] <= m["t"][i]
        bad["fill_price"] += not ((m["l"][i] < p if s > 0 else m["h"][i] > p) if z["rests"] else p == m["o"][i])
        j, why, out, net = managed.reread(m, i, p, z["rests"], s, float(z["sl"][q]), round(p * (1 + s * tr.tp_dist[k]), 1), int(tr.hold[k]), int(z["cut"][q]) if way in ("check", "all") else -1,
                                          way in ("even", "all"), way in ("trail", "all"))
        bad["exit_matches_prices"] += not (j == tr.exit[k] and why == tr.reason[k] and abs((out / p - 1) * s - tr.gross[k]) < 1e-9)
        bad["result_adds_up"] += abs(net - tr.net[k]) > 1e-9
    return {a: b for a, b in bad.items() if b}, len(pick)


def trials():
    return evaluate.TRIALS + len(FRAMES) * len(fp.SETUPS) * len(CONTEXTS) * len(TARGETS) * len(MANAGE)


def assess(directory, *frames):
    from .books import low_priority
    from .run_neural import settings_row
    sys.stdout.reconfigure(encoding="utf-8")
    low_priority()
    whole = data.load(directory)
    for frame in frames or FRAMES:
        bars = fb.load(directory, frame)
        a = max(0, int(np.searchsorted(whole["t"], bars["t0"][0])) - 10 * 1440)
        m = {k: v[a:] for k, v in whole.items()}
        labels = stats.regimes(m)
        world = World(m, bars, frame)
        records, configs, save, failed, checked = [], {}, {}, {}, 0
        for setup in fp.SETUPS:
            every = world.signals(setup)
            for context in CONTEXTS:
                name, z = title(frame, setup, context), choose(every, context)
                v = world.trades(z)
                if DEFAULT not in v or len(v[DEFAULT][0]) < FEWEST:
                    records.append({"strategy": name, "signals": len(z["i"]), "verdict": None})
                    continue
                kept, signal_of = {}, {}
                rec = evaluate.assess(m, name, {k: t for k, (t, _) in v.items()}, DEFAULT, trials(), labels, runs=20, keep=kept)
                for k, (tr, last) in v.items():
                    bad, count = verify(world, z, tr, last, k)
                    checked += count
                    failed.update({f"{name}|{k}|{c}": b for c, b in bad.items()})
                    signal_of[k] = {e: (q, u) for e, q, u in zip(tr.entry.tolist(), tr.signal.tolist(), last.tolist())}
                rec["signals"] = len(z["i"])
                records.append(rec)
                configs[name] = [settings_row(m, k, t, evaluate.ms(evaluate.HOLDOUT)) for k, (t, _) in v.items()]
                periods = [(evaluate.ms(q["from"]), q["variant"]) for q in (rec.get("walk_forward") or {}).get("folds", [])]
                settings = list(v)
                for role, tr in kept.get(name, {}).items():
                    if role == "BASE":
                        used = [DEFAULT] * len(tr)
                    elif role == "2026":
                        used = [rec["holdout"]["variant"]] * len(tr)
                    else:
                        used = [next(k for lo, k in reversed(periods) if t >= lo) for t in m["t"][tr.entry].tolist()]
                    q, last = (np.array(x) for x in zip(*[signal_of[u][e] for u, e in zip(used, tr.entry.tolist())]))
                    x, b = world.up, z["bar"][q]
                    save[f"{name}|{role}"] = np.column_stack([m["t"][tr.entry], m["t"][tr.exit], tr.side, tr.reason, z["price"][q], tr.gross, tr.net, z["sl"][q], tr.tp_dist, last, [settings.index(u) for u in used],
                                                              z["i"][q], x.t0[b], x.t1[b], x.t1[z["i"][q]], z["lo"][q], z["hi"][q], x.poc[b], x.delta[b], x.buy[b] + x.sell[b], z["level"][q],
                                                              [u.split("/")[1] in ("check", "all") for u in used] & (tr.exit == z["cut"][q])]).astype("f8")
                save[f"{name}|settings"] = np.array(settings)
                print(evaluate.line(rec), flush=True)
        np.savez_compressed(Path(directory) / f"footprint-{frame}-trades.npz", **save)
        out = {"records": records, "configs": configs, "checked": checked, "failed_checks": failed, "bars": world.up.n, "minutes_until": int(m["t"][-1])}
        (Path(directory) / f"footprint-{frame}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        print(frame, checked, "trades read again; failed:", failed or "none", flush=True)


# ------------------------------------------------------------------ what follows a signal

def mean_row(day, y, sealed):
    old, new = sealed[0], sealed[1]
    if old.sum() < 30:
        return None
    lo, hi = stats.ratio_interval(day[old], y[old], confidence=.6827, runs=1000)
    mean, se = float(y[old].mean()), (hi - lo) / 2
    return {"signals": int(old.sum()), "bps": round(mean * 1e4, 2), "error": round(float(se) * 1e4, 2), "p": math.erfc(abs(mean / se) / math.sqrt(2)) if se > 0 else 1.0,
            "in_2026": [int(new.sum()), round(float(y[new].mean()) * 1e4, 2) if new.any() else None]}


def patterns(directory):
    """Move from the entry in the direction of the signal after 15, 60 and 240 minutes, no exit rule and no costs; and whether an unfinished top is visited again more often than a finished one."""
    whole, sealed, rows, tops = data.load(directory), evaluate.ms(evaluate.HOLDOUT), [], {}
    for frame in FRAMES:
        bars = fb.load(directory, frame)
        a = max(0, int(np.searchsorted(whole["t"], bars["t0"][0])) - 10 * 1440)
        m = {k: v[a:] for k, v in whole.items()}
        world = World(m, bars, frame)
        for setup in fp.SETUPS:
            every = world.signals(setup)
            for context in CONTEXTS:
                z = choose(every, context)
                for h in HORIZONS:
                    j = z["row"] + h - 1
                    ok = j < len(m["t"])
                    i, j, s = z["row"][ok], j[ok], z["side"][ok]
                    ok2 = m["t"][j] - m["t"][i] == (h - 1) * data.MIN
                    i, j, s, p = i[ok2], j[ok2], s[ok2], z["price"][ok][ok2]
                    t = m["t"][i]
                    r = mean_row(t // data.DAY, (m["c"][j] / p - 1) * s, (m["t"][j] < sealed, t >= sealed))
                    if r:
                        rows.append({"frame": frame, "setup": setup, "context": context, "minutes": h, **r})
        won = {True: [0, 0], False: [0, 0]}
        month = {True: {}, False: {}}
        for x in world.sides.values():
            j, p, _ = fp.tops(x)
            open_ = fp.unfinished(x, p)
            for q, top, is_open in zip(j.tolist(), p.tolist(), open_.tolist()):
                if x.t1[q] >= sealed or q + fp.RETURN >= x.n:
                    continue
                hit = bool(x.h[q + 1:q + 1 + fp.RETURN].max() >= x.h[top])
                won[is_open][0] += hit
                won[is_open][1] += 1
                g = month[is_open].setdefault(int(x.t1[q] // (30 * data.DAY)), [0, 0])
                g[0] += hit
                g[1] += 1
        both = sorted(set(month[True]) & set(month[False]))
        gaps = np.array([month[True][k][0] / month[True][k][1] - month[False][k][0] / month[False][k][1] for k in both])
        tops[frame] = {"unfinished": won[True], "finished": won[False], "difference_pct": round(float(gaps.mean()) * 100, 2), "error_pct": round(float(gaps.std() / math.sqrt(len(gaps))) * 100, 2)} if len(gaps) > 2 else None
        print(frame, tops[frame], flush=True)
    q = stats.benjamini_hochberg(np.array([r["p"] for r in rows]))
    for r, v in zip(rows, q):
        r["q"] = round(float(v), 4)
        r["p"] = round(r["p"], 5)
    (Path(directory) / "footprint-patterns.json").write_text(json.dumps({"after": rows, "tops": tops}, ensure_ascii=False, indent=1), encoding="utf-8")
    for r in sorted(rows, key=lambda r: r["q"])[:40]:
        print(r)


# ------------------------------------------------------------------ report and journal

def report(directory):
    sys.stdout.reconfigure(encoding="utf-8")
    parts = {f: json.loads((Path(directory) / f"footprint-{f}.json").read_text(encoding="utf-8")) for f in FRAMES}
    records, configs = [r for p in parts.values() for r in p["records"]], {k: v for p in parts.values() for k, v in p["configs"].items()}
    failed = {k: v for p in parts.values() for k, v in p["failed_checks"].items()}
    full = [r for r in records if r.get("whole_history")]
    table = {}
    for place, group in ((1, "frame"), (2, "setup"), (3, "context")):
        for r in full:
            w = r["whole_history"]
            g = table.setdefault(group, {}).setdefault(r["strategy"].split("_")[place], [0, 0.0, 0.0, 0.0])
            g[0] += w["trades"]
            g[1] += w["trades"] * w["gross_bps"]
            g[2] += w["trades"] * w["net_bps"]
            g[3] += w["trades"] * w["hit_rate"]
    table = {g: {k: {"trades": n, "gross_bps": round(a / n, 2), "net_bps": round(b / n, 2), "won": round(c / n, 3)} for k, (n, a, b, c) in v.items()} for g, v in table.items()}
    ways = {}
    for rows in configs.values():
        for x in rows:
            g = ways.setdefault(x["config"], [0, 0.0])
            if x.get("trades") and x.get("net_bps") is not None:
                g[0] += x["trades"]
                g[1] += x["trades"] * x["net_bps"]
    out = {"records": records, "configs": configs, "checked": sum(p["checked"] for p in parts.values()), "failed_checks": failed, "groups": table,
           "settings": {k: [n, round(v / max(n, 1), 2)] for k, (n, v) in ways.items()}, "verdicts": {str(v): sum(r["verdict"] == v for r in records) for v in (*stats.VERDICTS, None)}}
    (Path(directory) / "audit-footprint.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(len(records), "strategies,", sum(map(len, configs.values())), "settings,", out["checked"], "read again, failed", failed or "none")
    print(out["verdicts"], json.dumps(table, indent=1), json.dumps(out["settings"]), sep="\n")
    best = sorted((r for r in full if r.get("walk_forward")), key=lambda r: -(r["walk_forward"]["net_ci"][0] or -1e9))[:12]
    for r in best:
        print(evaluate.line(r))


def publish(directory, symbol="BTCUSDT"):
    from .publish_research import NOTIONAL, Store, number
    found = json.loads((Path(directory) / "audit-footprint.json").read_text(encoding="utf-8"))
    if found["failed_checks"]:
        raise SystemExit("trades failed the second reading: nothing stored")
    m = data.load(directory)
    moment = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc)                                          # noqa: E731
    order = {r["strategy"]: k for k, r in enumerate(found["records"])}
    with Store(STRATEGY, symbol, m, replace=True) as store:
        for frame in FRAMES:
            with np.load(Path(directory) / f"footprint-{frame}-trades.npz") as z:
                for key in z.files:
                    name, role = key.split("|")
                    if role == "settings":
                        continue
                    settings, rows, reasons = z[f"{name}|settings"].tolist(), [], []
                    _, _, setup, context = name.split("_")
                    for t0, t1, s, why, px, gross, net, sl, tp, last, used, sig, b0, b1, known, lo, hi, poc, delta, volume, level, cut in z[key].tolist():
                        one = (order[name] * 2 + (role != "BASE")) * 10_000_000 + int(sig) * 2 + (s < 0)
                        moved = abs(last - sl) > 1e-9
                        reason = {engine.TP: "TP", engine.SL: "TRAIL" if moved else "SL", engine.TIME: "CUT" if cut else "TIME", engine.GAP: "TIME"}[int(why)]
                        rows.append((f"{name}_{'BASE' if role == 'BASE' else 'WF'}", one, frame.lower(), setup, (lo + hi) / 2, moment(b0), "LONG" if s > 0 else "SHORT", moment(t0), px, NOTIONAL,
                                     px * (1 + s * tp) if math.isfinite(tp) else None, sl, moment(t1), px * (1 + s * gross), reason, NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net))
                        reasons.append((one, {"setup": setup, "context": context, "setting": settings[int(used)], "side": int(s), "signal_ms": int(known), "bar_ms": int(b0), "bar_end_ms": int(b1), "zone": [number(lo, 8), number(hi, 8)],
                                              "poc": number(poc, 8), "last_stop": number(last, 8), "level": LEVELS[int(level)] if level >= 0 else None, "values": {"delta": number(delta, 4), "volume": number(volume, 4)}, "checks": list(CHECKS)}))
                    store.write(rows)
                    store.explain(reasons)
        store.settings(found["records"], found["configs"])


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("assess", "patterns", "report", "publish"):
        raise SystemExit(__doc__)
    {"assess": assess, "patterns": patterns, "report": report, "publish": publish}[sys.argv[1]](*sys.argv[2:])
