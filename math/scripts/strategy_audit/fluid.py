"""The price as a flow of a liquid, measured on the archived seconds: what of the picture is true, and does it forecast.

    python -m strategy_audit.fluid cells <directory> [processes]     (fluid-cells.npz: rows of ten seconds)
    python -m strategy_audit.fluid assess <directory>                (audit-fluid.json, fluid-trades.npz)

THE PICTURE. The price is a body in a liquid of resting orders. Market orders are the pressure on it, the resting volume is the viscosity.

* DARCY       speed = pressure / viscosity: the move of a stretch is K * (bought - sold), K falls with the volume that rests nearby;
* IMPACT      the exponent d of |move| ~ (|bought - sold| / volume of the day)^d. A solid wall gives 1, the "latent order book", a liquid whose
              density grows away from the price, gives 1/2 (Donier, Bonart, Mastromatteo, Bouchaud 2015);
* RELAXATION  that liquid flows back: the push of an order decays like t^-1/2, which is a forecast. The decay is measured, not assumed;
* TURBULENCE  scaling of the moves over the time step, how the tails thicken towards small scales, whether large movements break into small ones
              (Ghashghaie et al. 1996; Mueller et al. 1997) and the Reynolds number: does the present stretch flow or stir;
* BURGERS     the speed carries itself: u_t + u u_x = nu u_xx. Fast parts run into slow ones. As a forecast: the terms u, u|u| and the change of u.

THE FORECAST. Rows of ten seconds, known at their end; next move over one, ten and sixty minutes. Inputs in units without scale: the pressure of the
last 10 s to 1 h, the leaning of the book within 3 and 10 bp and how it changed (continuity: volume that flows in or out), Burgers' terms, and
the pressure times the thinness of the book. Ridge regression, refitted each half year on everything before it with a gap of an hour; judged by the
correlation with what followed, against the same regression that sees only the price itself (``PRICE``). Then it is traded: a market order when the
forecast is larger than one, two or three times the costs, held for the horizon, one position at a time, the best archived quotes, 0.2 s late.
Nothing is chosen on 2026. Written before any forecast was looked at.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from . import evaluate, run_scalper as R, seconds, stats

STEP, PER_DAY = 10, 8640
COLUMNS = ("mid", "ask_in", "bid_in", "flow", "volume", "lean3", "lean10", "depth", "ok")
HORIZONS = {"1m": 6, "10m": 60, "60m": 360}
MEMORY = (1, 3, 12, 60, 360)
COST = 2 * (R.TAKER + R.SLIP)
TIMES = (1, 2, 3)
FOLDS = ("2023-07-01", "2024-01-01", "2024-07-01", "2025-01-01", "2025-07-01", "2026-01-01", "2026-07-01", "2027-01-01")


# ------------------------------------------------------------------ rows of ten seconds

def cells_of(directory, day):
    seconds.pace()
    with np.load(Path(directory) / "seconds" / f"{day}.npz") as z:
        x = {k: z[k] for k in ("bid", "ask", "bid_in", "ask_in", "buy", "sell", "ok", "depth")}
    end = np.arange(STEP - 1, seconds.SECONDS, STEP)
    ok = x["ok"].reshape(-1, STEP).all(1)
    row = R.DECODED[x["depth"][end]]
    m = seconds.BINS
    near = [row[:, m - k:m].sum(1) - row[:, m:m + k].sum(1) for k in (3, 10)], [row[:, m - k:m + k].sum(1) for k in (3, 10)]
    with np.errstate(invalid="ignore", divide="ignore"):
        lean = [np.nan_to_num(a / b) for a, b in zip(*near)]
    nxt = np.minimum(end + 1, seconds.SECONDS - 1)                               # the order placed at the end of the row
    flow, volume = ((x["buy"] + s * x["sell"]).reshape(-1, STEP).sum(1) for s in (-1, 1))
    out = [(x["bid"][end] + x["ask"][end]) / 2 / seconds.TICKS, x["ask_in"][nxt] / seconds.TICKS, x["bid_in"][nxt] / seconds.TICKS, flow, volume, *lean, near[1][1], ok & x["ok"][nxt]]
    return np.stack(out).astype("f8")


def cells(directory, processes=3):
    from .books import low_priority
    low_priority()
    days = [f.stem for f in sorted((Path(directory) / "seconds").glob("????-??-??.npz"))]
    with ProcessPoolExecutor(int(processes), initializer=low_priority) as pool:
        got = list(pool.map(cells_of, [str(directory)] * len(days), days, chunksize=8))
    first = dt.date.fromisoformat(days[0]).toordinal()
    n = dt.date.fromisoformat(days[-1]).toordinal() - first + 1
    x = np.zeros((len(COLUMNS), n * PER_DAY))                                    # missing days are rows that are not ok
    for d, v in zip(days, got):
        a = (dt.date.fromisoformat(d).toordinal() - first) * PER_DAY
        x[:, a:a + PER_DAY] = v
    np.savez(Path(directory) / "fluid-cells.npz", x=x, start=evaluate.ms(days[0]))
    print(len(days), "days,", x.shape[1], "rows, known", round(float(x[-1].mean()), 4))


class Cells:
    def __init__(self, x, start):
        self.__dict__.update({k: v for k, v in zip(COLUMNS, x)})
        self.ok = self.ok > 0
        self.t = start + 1000 * STEP * (np.arange(1, len(self.ok) + 1))          # the end of each row
        self.n = len(self.ok)
        known = np.maximum.accumulate(np.where(self.ok, np.arange(self.n), 0))
        self.logp = np.log(np.maximum(self.mid[known], 1.0))                     # the last known price stands through unknown rows: a hole is no movement
        self.logp[:np.argmax(self.ok)] = self.logp[np.argmax(self.ok)]
        self.gaps = np.cumsum(np.r_[0, ~self.ok])

    def whole(self, a, b):
        """No unknown row in [a, b) (arrays)."""
        return self.gaps[b] == self.gaps[a]

    def past(self, v, k):
        c = np.cumsum(np.r_[0.0, v])
        return np.r_[np.full(k - 1, np.nan), c[k:] - c[:-k]]


# ------------------------------------------------------------------ is it a liquid

def r2(x, y):
    return float(np.corrcoef(x, y)[0, 1] ** 2)


def line(x, y):
    return float(np.polyfit(np.log(x), np.log(y), 1)[0])


def physics(c, before):
    """Measured on rows before ``before`` (2026 apart)."""
    out, usable = {}, c.t < before
    day_volume = c.past(c.volume, PER_DAY)
    darcy, impact = {}, {}
    for name, k in (("10s", 1), ("1m", 6), ("10m", 60), ("60m", 360)):
        e = np.arange(PER_DAY + k, c.n, k)
        e = e[usable[e] & c.whole(e - k, e + 1)]
        move, push = c.logp[e] - c.logp[e - k], c.past(c.flow, k)[e]
        thick, vol = c.depth[e - k], np.maximum(day_volume[e - k], 1)
        good = (thick > 0) & np.isfinite(push)
        move, push, thick, vol = move[good], push[good], thick[good], vol[good]
        rel = push / vol
        root = np.sign(rel) * np.sqrt(np.abs(rel))
        darcy[name] = {"rows": len(move), "flow": round(r2(push, move), 3), "flow_over_day": round(r2(rel, move), 3), "flow_over_depth": round(r2(push / thick, move), 3), "root": round(r2(root, move), 3)}
        size = np.abs(rel)
        edges = np.quantile(size, np.linspace(.3, .999, 25))
        which = np.digitize(size, edges)
        mean = lambda v: np.array([v[which == b].mean() for b in range(1, len(edges))])                          # noqa: E731
        impact[name] = round(line(mean(size), np.maximum(mean(move * np.sign(rel)), 1e-9)), 3)
        q = np.quantile(thick, (.2, .8))
        slope = lambda pick: float((move[pick] * push[pick]).sum() / (push[pick] ** 2).sum() * 1e4)              # noqa: E731
        darcy[name]["bp_per_100_btc"] = {"thin_book": round(100 * slope(thick <= q[0]), 2), "thick_book": round(100 * slope(thick >= q[1]), 2)}
    out["darcy_r2"], out["impact_exponent"] = darcy, impact
    # the response to the pressure of one minute, later on: how much of the push is left
    e = np.arange(PER_DAY, c.n - 4000, 6)
    e = e[usable[e] & c.whole(e - 6, e + 1) & c.ok[e]]
    push = c.past(c.flow, 6)[e] / np.maximum(day_volume[e], 1)
    push = np.clip(push, *np.quantile(push, (.001, .999)))
    at = {}
    first = (push * (c.logp[e] - c.logp[e - 6])).sum() / (push ** 2).sum()
    for ahead in (1, 6, 30, 60, 180, 360, 1440, 3600):
        good = c.ok[e + ahead]
        later = c.logp[e + ahead] - c.logp[e]
        slope = push[good] * later[good]
        week = (c.t[e][good] // (7 * 86_400_000)).astype(int)
        parts = np.bincount(week - week[0], slope)
        parts = parts[parts != 0]
        at[f"{ahead * STEP}s"] = [round(float(slope.sum() / (push[good] ** 2).sum() / first), 4), round(float(parts.mean() / parts.std() * math.sqrt(len(parts))), 1)]
    out["after_the_push"] = at                                                   # share of the first move that is added (+) or given back (-), and its t-value over weeks
    # turbulence
    scales, moments, flat = (1, 6, 30, 90, 360, 1440, 8640), {q: [] for q in (1, 2, 3, 4)}, {}
    for k in scales:
        e = np.arange(k, c.n, max(1, k // 4))
        e = e[usable[e] & c.ok[e] & c.ok[e - k]]
        d = c.logp[e] - c.logp[e - k]
        for q in moments:
            moments[q].append((np.abs(d) ** q).mean())
        flat[f"{k * STEP}s"] = round(float((d ** 4).mean() / (d ** 2).mean() ** 2), 1)
    zeta = {q: line(np.array(scales[1:]), np.array(v[1:])) for q, v in moments.items()}
    out["scaling"] = {str(q): round(v, 3) for q, v in zeta.items()} | {"bend": round(zeta[4] - 2 * zeta[2], 3)}   # 0: one scale rules all; below: intermittent like turbulence
    out["flatness"] = flat                                                       # 3 is a calm (Gaussian) liquid
    hour = np.arange(0, c.n - 360, 360)
    hour = hour[usable[hour] & c.whole(hour, hour + 360) & (hour > 0)]
    coarse = np.abs(c.logp[hour + 359] - c.logp[hour])
    small = np.abs(np.diff(c.logp, prepend=c.logp[0]))
    fine = np.array([small[a + 1:a + 360].mean() for a in hour])
    near = np.diff(hour) == 360
    lc, lf = np.log(coarse + 1e-6), np.log(fine + 1e-8)
    corr = lambda a, b: float(np.corrcoef(a, b)[0, 1])                                                          # noqa: E731
    out["cascade"] = {"large_then_small": round(corr(lc[:-1][near], lf[1:][near]), 3), "small_then_large": round(corr(lf[:-1][near], lc[1:][near]), 3)}
    # Reynolds number of the last hour: does a stream go on more than stirring does
    e = np.arange(720, c.n - 360, 60)
    e = e[usable[e] & c.whole(e - 360, e + 1) & c.ok[e + 60]]
    way = c.logp[e] - c.logp[e - 360]
    square = c.past(np.diff(c.logp, prepend=c.logp[0]) ** 2, 360)[e]
    number = np.abs(way) / np.sqrt(np.maximum(square, 1e-16))
    on = np.sign(way) * (c.logp[e + 60] - c.logp[e])
    cut = np.quantile(number, (.2, .4, .6, .8))
    out["reynolds"] = [{"number": round(float(number[np.digitize(number, cut) == b].mean()), 2), "next_10m_bp": round(1e4 * float(on[np.digitize(number, cut) == b].mean()), 3)} for b in range(5)]
    return out


# ------------------------------------------------------------------ the forecast

def inputs(c):
    """(names, values) known at the end of each row; without scale."""
    unit = np.sqrt(c.past(np.diff(c.logp, prepend=c.logp[0]) ** 2, PER_DAY) / PER_DAY)
    usual = c.past(c.volume, PER_DAY) / PER_DAY
    names, x = [], []

    def add(name, v):
        names.append(name)
        x.append(np.clip(np.nan_to_num(v), -8, 8).astype("f4"))
    with np.errstate(invalid="ignore", divide="ignore"):
        u = {}
        for k in MEMORY:
            u[k] = (c.logp - np.r_[np.full(k, np.nan), c.logp[:-k]]) / unit / math.sqrt(k)
            add(f"price_{k}", u[k])
        for k in MEMORY:
            q = c.past(c.flow, k) / usual / math.sqrt(k)
            add(f"pressure_{k}", q)
            add(f"pressure_root_{k}", np.sign(q) * np.sqrt(np.abs(q)))
        add("lean3", c.lean3)
        add("lean10", c.lean10)
        for k in (1, 6):
            add(f"inflow_{k}", c.lean10 - np.r_[np.full(k, np.nan), c.lean10[:-k]])
        thin = c.past(c.depth, 360) / 360 / np.where(c.depth > 0, c.depth, np.nan)
        add("thin_pressure", np.clip(thin, 0, 5) * c.past(c.flow, 3) / usual / math.sqrt(3))
        add("thin_lean", np.clip(thin, 0, 5) * c.lean3)
        for k in (12, 60):
            add(f"self_{k}", u[k] * np.abs(u[k]) / 2)                             # u u_x: the speed carries itself
            add(f"speeding_{k}", u[k] - np.r_[np.full(k, np.nan), u[k][:-k]])      # u_t
    return names, np.stack(x, 1), unit


def forecasts(c, x, unit, columns, ahead, every=6):
    """Out of sample forecast of the next ``ahead`` rows in units of usual moves; NaN where none can be made."""
    out = np.full(c.n, np.nan)
    e = np.arange(PER_DAY, c.n - ahead, every)
    e = e[c.whole(e - 360, e + 1) & c.ok[e + ahead] & (unit[e] > 0)]
    y = np.clip((c.logp[e + ahead] - c.logp[e]) / unit[e] / math.sqrt(ahead), -8, 8)
    z = x[:, columns]
    marks = [evaluate.ms(d) for d in FOLDS]
    for lo, hi in zip(marks[:-1], marks[1:]):
        old = c.t[e] < lo - 3_600_000 - ahead * STEP * 1000
        here = np.flatnonzero((c.t >= lo) & (c.t < hi) & (np.arange(c.n) >= PER_DAY))
        if old.sum() < 50_000 or not len(here):
            continue
        seconds.pace()
        a = z[e[old]].astype("f8")
        mean, spread = a.mean(0), a.std(0) + 1e-9
        a = (a - mean) / spread
        w = np.linalg.solve(a.T @ a + 1e-3 * len(a) * np.eye(a.shape[1]), a.T @ y[old])
        here = here[c.whole(here - 360, here + 1)]
        out[here] = ((z[here] - mean) / spread) @ w
    return out


def weekly(t, v):
    week = (t // (7 * 86_400_000)).astype(int)
    total, count = np.bincount(week - week[0], v), np.bincount(week - week[0])
    return total[count > 0], count[count > 0]


def assess(directory):
    from .books import low_priority
    low_priority()
    sys.stdout.reconfigure(encoding="utf-8")
    with np.load(Path(directory) / "fluid-cells.npz") as z:
        c = Cells(z["x"], int(z["start"]))
    sealed = evaluate.ms(evaluate.HOLDOUT)
    out = {"rows": int(c.ok.sum()), "physics": physics(c, sealed)}
    print(json.dumps(out["physics"], indent=1), flush=True)
    names, x, unit = inputs(c)
    price = [k for k, n in enumerate(names) if n.startswith("price_")]
    burgers = [k for k, n in enumerate(names) if n.startswith(("price_", "self_", "speeding_"))]
    models = {"PRICE": price, "BURGERS": burgers, "FLUID": list(range(len(names)))}
    out["inputs"], out["forecasts"], out["strategies"], kept = names, {}, [], {}
    for h, ahead in HORIZONS.items():
        for model, columns in models.items():
            f = forecasts(c, x, unit, columns, ahead)
            e = np.flatnonzero(np.isfinite(f[:c.n - ahead]) & (np.arange(c.n - ahead) % 6 == 0))
            e = e[c.ok[e + ahead]]
            y = (c.logp[e + ahead] - c.logp[e]) / unit[e] / math.sqrt(ahead)
            row = {}
            for part, pick in (("before_2026", c.t[e] < sealed), ("2026", c.t[e] >= sealed)):
                a, b = f[e][pick], np.clip(y[pick], -8, 8)
                total, _ = weekly(c.t[e][pick], a * b)
                top = np.abs(a) >= np.quantile(np.abs(a), .99)
                bp = (c.logp[e + ahead] - c.logp[e])[pick] * np.sign(a) * 1e4
                row[part] = {"correlation": round(float(np.corrcoef(a, b)[0, 1]), 4), "t": round(float(total.mean() / total.std() * math.sqrt(len(total))), 1), "always_bp": round(float(bp.mean()), 3), "strongest_1pct_bp": round(float(bp[top].mean()), 2)}
            out["forecasts"][f"{model}_{h}"] = row
            print(model, h, row, flush=True)
            if model == "PRICE":
                continue
            guess = f * unit * math.sqrt(ahead)
            for times in TIMES:
                k, free, trades = np.flatnonzero(np.abs(np.nan_to_num(guess)) >= times * COST), -1, []
                for a in k.tolist():
                    if a >= free and a + ahead < c.n and c.ok[a] and c.ok[a + ahead]:
                        s = 1 if guess[a] > 0 else -1
                        px, end = (c.ask_in[a], c.bid_in[a + ahead]) if s > 0 else (c.bid_in[a], c.ask_in[a + ahead])
                        trades.append((c.t[a], c.t[a + ahead], s, px, end, s * (end / px - 1), s * (end / px - 1) - COST, guess[a]))
                        free = a + ahead
                q = np.array(trades, "f8").reshape(-1, 8)
                name = f"MM_{model}_{h}_{times}X"
                kept[name] = q
                rec = {"strategy": name, "variants": 1}
                for part, pick in (("walk_forward", q[:, 0] < sealed), ("holdout", q[:, 0] >= sealed)):
                    r = q[pick]
                    lo, hi = stats.ratio_interval(r[:, 0] // 86_400_000, r[:, 6]) if len(r) else (math.nan, math.nan)
                    b = evaluate._bps
                    rec[part] = {"trades": len(r)} | ({"win_rate": round(float((r[:, 6] > 0).mean()), 4), "gross_bps": b(r[:, 5].mean()), "net_bps": b(r[:, 6].mean()), "net_ci": [b(lo), b(hi)]} if len(r) else {})
                rec["whole_history"] = rec["walk_forward"]
                w = rec["walk_forward"]
                rec["verdict"] = stats.verdict(w["trades"], *(v if v is not None else math.nan for v in w["net_ci"])) if w["trades"] else stats.VERDICTS[2]
                if rec["verdict"] == stats.VERDICTS[0] and (rec["holdout"].get("net_bps") or 0) <= 0:
                    rec["verdict"] = stats.VERDICTS[3]
                out["strategies"].append(rec)
                print(name, rec["walk_forward"], "| 2026", rec["holdout"], "|", rec["verdict"], flush=True)
    np.savez_compressed(Path(directory) / "fluid-trades.npz", **kept)
    (Path(directory) / "audit-fluid.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("cells", "assess"):
        raise SystemExit(__doc__)
    {"cells": cells, "assess": assess}[sys.argv[1]](*sys.argv[2:])
