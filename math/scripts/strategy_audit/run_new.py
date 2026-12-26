"""Strategies proposed from the feature catalogue, tested like every other one.

    python -m strategy_audit.run_new <directory> [lag in minutes]

With a lag, open interest, premium and account ratio are used that much later than
stored: a result that needs the fresh value would point to a wrong time stamp.

The catalogue looked at 2020-2025 as a whole, so the walk-forward of these
strategies is not independent of the choice of their features: only the sealed
period is. All parameters below were written down before it was opened.

* ``CROWD_CONTRA``: against the long/short account ratio when it is unusual for its last 30 days;
* ``STRETCH_REVERSION``: against a bar that closed at its extreme far from the day's VWAP;
* ``TREND_BARRIER``: with a strong move of the last 16 bars in the direction of the week's trend
  (+1 % before the stop is likelier with the move than against it);
* ``COMPOSITE``: ridge regression of the next day's return on the ranks of all features,
  fitted every half year on everything before, traded when the forecast exceeds the costs.
"""
from __future__ import annotations

import itertools
import json
import sys
from pathlib import Path

import numpy as np

from . import catalogue, data, engine, evaluate, levels as lv, publish, stats

TIMEFRAMES = {"1h": 60, "4h": 240}
DAYS = (1, 3, 7)
STOPS = (1.0, 2.0)                    # daily ATR
TARGETS = (None, 2.0)                 # None: the least that nets 1 %; else that many daily ATR
RIDGE = 100.0
WARM_DAYS = 365


def daily_atr(m, t):
    """ATR of the last 20 finished UTC days at each time ``t``."""
    b = data.resample(m, 1440)
    k = np.searchsorted(b["t"] + data.DAY, t, side="right") - 1
    return np.where(k >= 0, lv.atr(b)[np.maximum(k, 0)], np.nan)


def rules(x):
    """{name: {setting: side per bar}}; a missing value never trades."""
    out = {"CROWD_CONTRA": {}, "STRETCH_REVERSION": {}, "TREND_BARRIER": {}}
    with np.errstate(invalid="ignore"):
        z = x["lsr_z30d"]
        for limit, way in itertools.product((1.0, 1.5, 2.0), ("both", "long")):
            side = np.where(z <= -limit, 1, np.where((z >= limit) & (way == "both"), -1, 0))
            out["CROWD_CONTRA"][f"z{limit:g}-{way}"] = side
        for edge, far in itertools.product((.1, .2), (1.0, 2.0)):
            c, v = x["close_in_range"], x["vwap_day"]
            out["STRETCH_REVERSION"][f"{edge:g}-{far:g}s"] = np.where((c <= edge) & (v <= -far), 1, np.where((c >= 1 - edge) & (v >= far), -1, 0))
        move, week = x["ret_16bars_sigma"], x["regime_trend"]
        for limit, calm in itertools.product((1.0, 2.0), (False, True)):
            ok = (x["regime_vol"] < 2) | (not calm)
            out["TREND_BARRIER"][f"{limit:g}s{'-calm' if calm else ''}"] = (
                np.where((move >= limit) & (week > 0) & ok, 1, np.where((move <= -limit) & (week < 0) & ok, -1, 0)))
    return out


def past_ranks(x, train):
    """Columns as ranks in [-1, 1] within ``x[train]``; missing values become 0."""
    out = np.zeros(x.shape)
    for j in range(x.shape[1]):
        v = x[:, j]
        ref = np.sort(v[train & np.isfinite(v)])
        if len(ref) < 100 or ref[0] == ref[-1]:
            continue
        r = (np.searchsorted(ref, v, side="left") + np.searchsorted(ref, v, side="right")) / len(ref) - 1
        out[:, j] = np.where(np.isfinite(v), r, 0.0)
    return out


def forecast(x, y, t, horizon_ms, end):
    """Forecast of ``y`` (return over ``horizon_ms`` from ``t``) from models that saw only finished returns."""
    out = np.full(len(y), np.nan)
    marks = [k for y in range(2020, 2100) for k in (evaluate.ms(f"{y}-01-01"), evaluate.ms(f"{y}-07-01")) if k < end] + [end]
    for lo, hi in zip(marks[:-1], marks[1:]):          # the sealed period too: each model still sees only its past
        train = np.isfinite(y) & (t + horizon_ms < lo - evaluate.EMBARGO_MS)
        now = (t >= lo) & (t < hi)
        if train.sum() < 500 or t[train][-1] - t[0] < WARM_DAYS * data.DAY or not now.any():
            continue
        z = past_ranks(x, train)
        a, b = z[train], np.clip(y[train], *np.quantile(y[train], (.01, .99)))
        mean = a.mean(0)
        a = a - mean
        w = np.linalg.solve(a.T @ a / len(a) + RIDGE / len(a) * np.eye(a.shape[1]), a.T @ (b - b.mean()) / len(a))
        out[now] = b.mean() + (z[now] - mean) @ w
    return out


def variants(m, b, tf, minutes, side, tag, out, holds=DAYS):
    k = np.flatnonzero((side != 0) & np.isfinite(b["atr_1d"]) & (b["i1"] < len(m["t"])))
    s, px, a = side[k], b["c"][k], b["atr_1d"][k]
    for days, stop, goal in itertools.product(holds, STOPS, TARGETS):
        target = np.full(len(k), np.nan) if goal is None else px + s * goal * a
        tr = engine.simulate(m, b["i1"][k], s, px - s * stop * a, target, np.full(len(k), days * 1440), history=engine.history(minutes))
        if len(tr):
            out[f"{tf}/{tag}/{days}d/sl{stop:g}/tp{'min' if goal is None else f'{goal:g}'}"] = tr


def build(m, L, tape, book, regime):
    found = {}
    end = int(m["t"][-1]) + 1
    for tf, minutes in TIMEFRAMES.items():
        b = data.resample(m, minutes)
        if b["i1"][-1] >= len(m["t"]):
            b = {k: v[:-1] for k, v in b.items()}
        now = b["t"] + minutes * data.MIN
        b["atr_1d"] = daily_atr(m, now)
        x, cat = catalogue.features(m, b, minutes, L, tape, None, regime)
        r = np.r_[0.0, np.diff(np.log(b["c"]))]
        sigma = np.sqrt(catalogue.mean_last(r * r, 30 * 1440 // minutes))
        with np.errstate(invalid="ignore", divide="ignore"):
            x["ret_16bars_sigma"] = x["ret_16bars"] / sigma / 4
        for name, settings in rules(x).items():
            for tag, side in settings.items():
                variants(m, b, tf, minutes, side, tag, found.setdefault(name, {}))
        names = [k for k in x if k not in ("utc_hours", "weekday", "regime_vol") and not k.startswith("book_")]
        j = b["i1"] + 1440
        ok = j < len(m["t"])
        y = np.full(len(j), np.nan)
        y[ok] = m["o"][j[ok]] / m["o"][b["i1"][ok]] - 1
        f = forecast(np.column_stack([x[k] for k in names]), y, now, data.DAY, end) * 1e4
        for edge in (15.0, 30.0, 60.0):
            with np.errstate(invalid="ignore"):
                side = np.where(f > edge, 1, np.where(f < -edge, -1, 0))
            variants(m, b, tf, minutes, side, f"{edge:g}bp", found.setdefault("COMPOSITE", {}), (1, 3))
    return found


DEFAULTS = {"CROWD_CONTRA": "4h/z1.5-both/3d/sl1/tpmin", "STRETCH_REVERSION": "4h/0.1-1s/1d/sl1/tpmin",
            "TREND_BARRIER": "4h/1s/3d/sl1/tpmin", "COMPOSITE": "4h/15bp/1d/sl1/tpmin"}


def delayed(m, minutes):
    return dict(m, **{k: np.r_[np.full(minutes, np.nan), m[k][:len(m[k]) - minutes]] for k in ("oi", "lsr", "basis")})


def main(directory, lag=0):
    m = delayed(data.load(directory), int(lag))
    labels = stats.regimes(m)
    records, kept = [], {}
    for name, v in build(m, lv.Levels(m), lv.Tape(m), None, labels).items():
        rec = evaluate.assess(m, name, v, DEFAULTS[name], evaluate.TRIALS, labels, runs=40, keep=kept)
        rec["each_variant"] = {k: {f: evaluate.describe(m, t).get(f) for f in ("trades", "gross_bps", "net_bps", "net_ci", "exits")} for k, t in v.items()}
        records.append(rec)
        print(evaluate.line(rec), flush=True)
        w, h = rec.get("walk_forward") or {}, rec.get("holdout") or {}
        print("   ", len(v), "variants;", [(f["variant"], f["trades"], f["net_bps"]) for f in w.get("folds", [])])
        print("    sealed:", h.get("variant"), h.get("trades"), h.get("gross_bps"), h.get("net_bps"), h.get("net_ci"), h.get("exits"))
    if not int(lag):
        publish.save(directory, kept)
    (Path(directory) / f"audit-new{f'-lag{lag}' if int(lag) else ''}.json").write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:3])
