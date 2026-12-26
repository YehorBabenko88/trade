"""What each feature known at a bar's close says about the next bar and about +1 % net before a stop.

    python -m strategy_audit.catalogue <directory>

One observation per closed 15m / 1h / 4h bar, so forward returns of one
timeframe do not overlap. Every value uses only minutes before the fill row.
For each feature and timeframe:

* rank correlation with the forward return, its t-value over days, and its sign year by year;
* mutual information of the feature's bins with terciles of the forward return,
  less its mean over circular shifts of the feature (which keep its own memory);
* per bin: mean forward return, share of rises, and how often a long and a short
  reach +1 % net before a stop 1 % away, each against all bars of the timeframe.

p-values of all of these are corrected together (Benjamini-Hochberg). Bin edges
and every choice come from data before the sealed period; what the sealed period
says is printed next to it and chooses nothing.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parents[1]
for p in (HERE, HERE.parent / "python", HERE.parents[1] / "grid"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from strategy_audit import books, data, engine, evaluate, levels as lv, stats  # noqa: E402
from strategy_audit.signals import day_pocs, mean_last                          # noqa: E402

TIMEFRAMES = {"15m": 15, "1h": 60, "4h": 240}
HOLD = {"15m": 1440, "1h": 2 * 1440, "4h": 5 * 1440}
STOP = .01
SHIFTS = 200
LEVEL_SETS = ("swing_1h", "swing_4h", "swing_1d", "period_1d", "period_1w")
RECENT = 3                               # bars of the timeframe an event stays in view


def z_last(x, n):
    """``x`` against the ``n`` values before it."""
    x = np.asarray(x, "f8")
    ok = np.isfinite(x)
    v = np.where(ok, x, 0.0)
    c, s, q = (np.cumsum(np.r_[0.0, a]) for a in (ok.astype("f8"), v, v * v))
    i = np.arange(len(x))
    a = np.maximum(i - n, 0)
    k = c[i] - c[a]
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = (s[i] - s[a]) / k
        sd = np.sqrt(np.maximum((q[i] - q[a]) / k - mean ** 2, 0))
        return np.where(ok & (k >= n / 2) & (sd > 1e-12 * np.abs(mean) + 1e-300), (x - mean) / sd, np.nan)


def share_of_last(part, whole, k):
    """Sum of ``part`` over sum of ``whole`` in the last ``k`` rows; NaN unless all are there."""
    ok = np.isfinite(part) & np.isfinite(whole)
    have, a, b = (mean_last(v, k) for v in (ok.astype("f8"), np.where(ok, part, 0.0), np.where(ok, whole, 0.0)))
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where((have > 1 - 1e-9) & (b > 0), a / b, np.nan)


def vwap_distance(m, fill, minutes=None):
    """(price - VWAP) / volume-weighted sigma: of the UTC day, or of the last ``minutes``."""
    px = (m["h"] + m["l"] + m["c"]) / 3
    base = px[0]
    d = px - base
    v, pv, ppv = (np.cumsum(np.r_[0.0, a]) for a in (m["v"], m["v"] * d, m["v"] * d * d))
    if minutes:
        a = np.maximum(fill - minutes, 0)
    else:                                # the day of the last closed minute
        a = np.searchsorted(m["t"], m["t"][fill - 1] // data.DAY * data.DAY)
    with np.errstate(invalid="ignore", divide="ignore"):
        w = v[fill] - v[a]
        mean = (pv[fill] - pv[a]) / w
        sd = np.sqrt(np.maximum((ppv[fill] - ppv[a]) / w - mean ** 2, 0))
        return np.where((fill - a >= 30) & (sd > 0), (m["c"][fill - 1] - base - mean) / sd, np.nan)


def bar_dicts(b):
    d = np.nan_to_num(b["buy"]), np.nan_to_num(b["sell"])
    return [{"open": o, "high": h, "low": l, "close": c, "buy_volume": x, "sell_volume": y, "delta": x - y}
            for o, h, l, c, x, y in zip(*(b[k].tolist() for k in "ohlc"), d[0].tolist(), d[1].tolist())]


def patterns(b):
    """{name: -1 / 0 / 1 per bar} of Grid's own closed-bar candle patterns."""
    from grid.pattern_library import candle_patterns
    rows, out = bar_dicts(b), {}
    for i in range(20, len(rows)):
        for p in candle_patterns(rows[i - 20:i + 1]):
            out.setdefault(p.pattern, np.zeros(len(rows)))[i] = p.direction or 2
    return out


def features(m, b, minutes, L, tape, book, regime):
    """({name: values}, {names whose values are categories})."""
    fill, c = b["i1"], b["c"]
    n = len(c)
    i = np.arange(n)
    a = lv.atr(b)
    logs = np.log(c)
    back = lambda k: np.where(i >= k, logs - logs[np.maximum(i - k, 0)], np.nan)                    # noqa: E731
    x, cat = {f"ret_{k}bars": back(k) for k in (1, 4, 16, 64)}, set()
    r = np.r_[np.nan, np.diff(logs)]
    day = 1440 // minutes
    vol = lambda k: np.sqrt(mean_last(np.nan_to_num(r) ** 2, k))                                    # noqa: E731
    with np.errstate(invalid="ignore", divide="ignore"):
        x["vol_1d_to_30d"] = vol(max(day, 6)) / vol(30 * day)
        x["range_atr"] = (b["h"] - b["l"]) / a
        x["close_in_range"] = (c - b["l"]) / (b["h"] - b["l"])
        x["trend_strength_30d"] = back(30 * day) / (vol(30 * day) * math.sqrt(30 * day))
        x["volume_z"] = z_last(np.log(b["v"]), 50)
        x["trades_z"] = z_last(np.log(b["n"]), 50)
        x["trade_size_z"] = z_last(np.log(b["v"] / b["n"]), 50)
        d, both = b["buy"] - b["sell"], b["buy"] + b["sell"]
        for k in (1, 4, 16):
            x[f"delta_{k}bars"] = share_of_last(d, both, k)
        x["cvd_1d_minus_price"] = z_last(share_of_last(d, both, day), 30 * day) - z_last(back(day), 30 * day)
    up = np.ones(n, "i8")
    t = tape.at(fill, up)
    x["imbalance_run"] = t["run"]
    x["vwap_day"], x["vwap_24h"], x["vwap_7d"] = vwap_distance(m, fill), vwap_distance(m, fill, 1440), vwap_distance(m, fill, 7 * 1440)
    last = fill - 1                      # derivatives known when the last closed minute opened
    for name in ("oi", "lsr", "basis"):
        v = m[name][last]
        if name != "oi":
            x[name] = v
            x[f"{name}_z30d"] = z_last(v, 30 * day)
        else:
            for label, k in (("1h", 60), ("4h", 240), ("1d", 1440), ("7d", 10080)):
                with np.errstate(invalid="ignore", divide="ignore"):
                    x[f"oi_change_{label}"] = np.where(last >= k, v / m[name][np.maximum(last - k, 0)] - 1, np.nan)
    with np.errstate(invalid="ignore"):
        x["oi_1d_x_ret_1d"] = np.sign(back(day)) * x["oi_change_1d"]
    at = np.flatnonzero(np.isfinite(m["funding"]))
    k = np.searchsorted(at, last, side="right") - 1
    rate = m["funding"][at]
    x["funding"] = np.where(k >= 0, rate[np.maximum(k, 0)], np.nan)
    x["funding_z30d"] = np.where(k >= 0, z_last(rate, 90)[np.maximum(k, 0)], np.nan)
    x["funding_7d"] = np.where(k >= 21, mean_last(rate, 21)[np.maximum(k, 0)], np.nan)
    days, area = day_pocs(L.bars[5])
    q = np.searchsorted((days + 1) * data.DAY, b["t"] + minutes * data.MIN, side="right") - 1
    names = ("poc", "va_1", "va_2")
    for j in range(len(area)):
        x[f"to_prev_{names[j]}_atr"] = np.where(q >= 0, (c - area[j][np.maximum(q, 0)]) / a, np.nan)
    now = b["t"] + minutes * data.MIN
    for name in LEVEL_SETS:
        s = L.sets[name]
        dist = []
        for way in (1, -1):
            best = np.full(n, np.nan)
            lv._next_beyond(now, c, np.full(n, way), s["price"], s["known"], s["dead"], s["span"], best)
            dist.append(np.abs(best - c) / a)
        x[f"room_up_{name}"], x[f"room_down_{name}"] = dist
        e = L.events[name]
        for kind, label in enumerate(lv.KINDS):
            pick = e["kind"] == kind
            et, ed = e["t"][pick], e["dir"][pick]
            k = np.searchsorted(et, now, side="right") - 1
            seen = (k >= 0) & (now - et[np.maximum(k, 0)] < RECENT * max(minutes, e["bar_minutes"]) * data.MIN) if len(et) else np.zeros(n, bool)
            x[f"{label}_{name}"] = np.where(seen, ed[np.maximum(k, 0)] if len(et) else 0, 0).astype("f8")
            cat.add(f"{label}_{name}")
    for name, v in patterns(b).items():
        x[f"pattern_{name}"] = v
        cat.add(f"pattern_{name}")
    hour = now // 3_600_000 % 24
    x["utc_hours"], x["weekday"] = (hour // 3).astype("f8"), ((now // data.DAY + 3) % 7).astype("f8")
    x["regime_vol"], x["regime_trend"] = (v[last].astype("f8") for v in regime)
    cat |= {"utc_hours", "weekday", "regime_vol", "regime_trend"}
    if book is not None:
        y = book.at(fill, up)
        for k in ("imbalance", "front_left", "back_left", "refill"):
            x[f"book_{k}"] = y[k]
        x["book_eaten_ask_minus_bid"] = y["eaten_front"] - y["eaten_back"]
        x["book_pulled_ask_minus_bid"] = y["pulled_front"] - y["pulled_back"]
        x["book_spread_bps"] = np.where(np.isfinite(y["imbalance"]), book.x["spread_avg"][last] / c * 1e4, np.nan)
        x["book_walls"] = y["wall_back"] - y["wall_front"]
        cat.add("book_walls")
    return {k: np.asarray(v, "f8") for k, v in x.items()}, cat


def binned(v, ok, dev, categorical):
    """Bin per observation (-1: none) and the labels; quintile edges from ``dev``."""
    if categorical:
        values = np.unique(v[ok & dev])
        out = np.searchsorted(values, v)
        good = ok & (out < len(values))
        good[good] &= values[out[good]] == v[good]
        return np.where(good, out, -1), [f"{x:g}" for x in values]
    edges = np.unique(np.quantile(v[ok & dev], (.2, .4, .6, .8)))
    return np.where(ok, np.searchsorted(edges, v, side="right"), -1), [f"Q{k + 1}" for k in range(len(edges) + 1)]


def information(a, b, ka, kb):
    n = len(a)
    joint = np.bincount(a * kb + b, minlength=ka * kb).reshape(ka, kb) / n
    outer = joint.sum(1, keepdims=True) * joint.sum(0, keepdims=True)
    ok = joint > 0
    return float((joint[ok] * np.log(joint[ok] / outer[ok])).sum())


def shifted_information(a, b, ka, kb, shifts=SHIFTS, seed=0):
    """(information less its mean under circular shifts, p-value)."""
    rng = np.random.default_rng(seed)
    n = len(a)
    real = information(a, b, ka, kb)
    null = np.array([information(np.roll(a, k), b, ka, kb) for k in rng.integers(n // 20, n - n // 20, shifts)])
    return real - null.mean(), float((1 + (null >= real).sum()) / (shifts + 1))


def two_sided(t):
    return math.erfc(abs(t) / math.sqrt(2))


def cluster(day, x):
    """Mean and t-value of ``x`` with whole days as observations."""
    total, count = stats.day_blocks(day, x)
    n, k = count.sum(), len(total)
    mean = total.sum() / n
    se = math.sqrt(((total - mean * count) ** 2).sum() * k / max(k - 1, 1)) / n
    return float(mean), float(mean / se) if se > 0 else 0.0


def rank_correlation(v, r, day):
    """Spearman's coefficient with a t-value that allows for dependence inside a day."""
    a, b = (np.argsort(np.argsort(z, kind="stable"), kind="stable").astype("f8") for z in (v, r))
    a, b = ((z - z.mean()) / z.std() for z in (a, b))
    return cluster(day, a * b)


def examine(name, tf, v, categorical, ahead, wins, t, dev, sealed):
    """(record of the feature, records of its bins) or None when there is too little to say."""
    ok = np.isfinite(v) & np.isfinite(ahead)
    use = ok & dev
    if use.sum() < 500 or len(np.unique(v[use])) < 2:
        return None
    day = t // (4 * data.DAY if tf == "4h" else data.DAY)
    bins, labels = binned(v, ok, dev, categorical)
    r = ahead * 1e4
    rec = {"feature": name, "timeframe": tf, "n": int(use.sum()), "days": int(len(np.unique(t[use] // data.DAY)))}
    ordered = not categorical or set(np.unique(v[use])) <= {-1.0, 0.0, 1.0}
    if ordered:
        ic, tt = rank_correlation(v[use], r[use], day[use])
        years = t[use].astype("datetime64[ms]").astype("datetime64[Y]").astype(int) + 1970
        by_year = {}
        for y in np.unique(years):
            k = years == y
            if k.sum() >= 200 and len(np.unique(v[use][k])) > 1:
                by_year[int(y)] = round(rank_correlation(v[use][k], r[use][k], day[use][k])[0], 4)
        rec.update(ic=round(ic, 5), ic_t=round(tt, 2), p_ic=two_sided(tt), ic_by_year=by_year,
                   same_sign_years=round(float(np.mean([np.sign(x) == np.sign(ic) for x in by_year.values()])), 2) if by_year else None)
        late = ok & sealed
        if late.sum() >= 200 and len(np.unique(v[late])) > 1:
            s = rank_correlation(v[late], r[late], day[late])
            rec["sealed_ic"], rec["sealed_ic_t"] = round(s[0], 5), round(s[1], 2)
    third = np.searchsorted(np.quantile(r[use], (1 / 3, 2 / 3)), r[use])
    mi, p = shifted_information(bins[use], third, len(labels), 3)
    rec.update(mi_mbits=round(mi / math.log(2) * 1000, 3), p_mi=p)
    rows, base = [], r[use].mean()
    for k, label in enumerate(labels):
        inside = use & (bins == k)
        if inside.sum() < 100:
            continue
        mean, tt = cluster(day[inside], r[inside] - base)
        half = abs(mean / tt) * 1.96 if tt else 0.0
        rise, rt = cluster(day[inside], (r[inside] > 0).astype("f8") - (r[use] > 0).mean())
        row = {"feature": name, "timeframe": tf, "bin": label, "n": int(inside.sum()), "mean_bps": round(mean + base, 2),
               "mean_ci": [round(mean + base - half, 2), round(mean + base + half, 2)], "all_bps": round(base, 2), "p_mean": two_sided(tt),
               "rises": round(float((r[inside] > 0).mean()), 4), "all_rises": round(float((r[use] > 0).mean()), 4), "p_rises": two_sided(rt)}
        for side, win in wins.items():
            got = inside & np.isfinite(win)
            whole = use & np.isfinite(win)
            diff, wt = cluster(day[got], win[got] - win[whole].mean())
            half = abs(diff / wt) * 1.96 if wt else 0.0
            share = diff + win[whole].mean()
            row[f"plus1_{side}"] = [round(share, 4), round(share - half, 4), round(share + half, 4)]
            row[f"all_plus1_{side}"], row[f"p_plus1_{side}"] = round(float(win[whole].mean()), 4), two_sided(wt)
        late = ok & sealed & (bins == k)
        if late.sum() >= 30:
            row["sealed_mean_bps"], row["sealed_n"] = round(float(r[late].mean()), 2), int(late.sum())
        rows.append(row)
    means = [x["mean_bps"] for x in rows]
    if means:
        rec["best_bin_gap_bps"] = round(max(means) - min(means), 2)
    return rec, rows


def outcomes(m, b, tf):
    """1 when a long / short from the next open nets +1 % before its stop, 0 when not, NaN: no trade."""
    out = {}
    n = len(b["c"])
    for side, s in (("long", 1), ("short", -1)):
        ok = b["i1"] < len(m["t"])
        idx = b["i1"][ok]
        px = m["o"][idx]
        tr = engine.simulate(m, idx, np.full(len(idx), s), px * (1 - s * STOP), np.full(len(idx), np.nan), np.full(len(idx), HOLD[tf]), overlap=True)
        win = np.full(n, np.nan)
        win[np.flatnonzero(ok)[tr.signal]] = tr.reason == engine.TP
        out[side] = win
    return out


def forward(m, b, minutes):
    """Return from the open after the bar to the open after the next one; NaN across a gap."""
    i, j = b["i1"], b["i1"] + minutes
    ok = j < len(m["t"])
    ok[ok] &= m["t"][j[ok]] - m["t"][i[ok]] == minutes * data.MIN
    out = np.full(len(i), np.nan)
    out[ok] = m["o"][j[ok]] / m["o"][i[ok]] - 1
    return out


def correct(features, bins):
    """One Benjamini-Hochberg correction over every test made."""
    where = [(r, k) for r in features + bins for k in list(r) if k.startswith("p_")]
    for (r, k), q in zip(where, stats.benjamini_hochberg([r[k] for r, k in where])):
        r["q" + k[1:]] = float(q)
    return len(where)


def main(directory):
    m = data.load(directory)
    L, tape = lv.Levels(m), lv.Tape(m)
    book = lv.Book(m, books.load(directory)) if any((Path(directory) / "book-minutes").glob("*.npz")) else None
    regime = stats.regimes(m)
    seal = evaluate.ms(evaluate.HOLDOUT)
    found, bins = [], []
    for tf, minutes in TIMEFRAMES.items():
        b = data.resample(m, minutes)
        b = {k: v[:-1] for k, v in b.items()} if b["i1"][-1] >= len(m["t"]) else b
        x, cat = features(m, b, minutes, L, tape, book, regime)
        ahead, wins = forward(m, b, minutes), outcomes(m, b, tf)
        dev, late = b["t"] < seal - HOLD[tf] * data.MIN - minutes * data.MIN, b["t"] >= seal
        for name, v in x.items():
            got = examine(name, tf, v, name in cat, ahead, wins, b["t"], dev, late)
            if got:
                found.append(got[0])
                bins += got[1]
        print(tf, len(x), "features", flush=True)
    tests = correct(found, bins)
    found.sort(key=lambda r: (min(r.get("q_ic", 1), r["q_mi"]), -abs(r.get("ic_t", 0))))
    (Path(directory) / "catalogue.json").write_text(json.dumps({"tests": tests, "features": found, "bins": bins}, ensure_ascii=False), encoding="utf-8")
    print(tests, "tests;", sum(r.get("q_ic", 1) <= .05 for r in found), "features with a significant rank correlation,",
          sum(r["q_mi"] <= .05 for r in found), "with significant information, of", len(found))
    for r in found[:25]:
        print({k: v for k, v in r.items() if k not in ("ic_by_year", "p_ic", "p_mi")})


if __name__ == "__main__":
    main(sys.argv[1])
