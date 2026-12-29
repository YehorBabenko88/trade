"""Strategies on cluster (footprint) patterns, archived trades and the historical order book.

    python -m strategy_audit.run_clusters export <directory>      (POSTGRES_DSN; clusters.npz)
    python -m strategy_audit.run_clusters events <directory>      (what followed each pattern; cluster-events.json)
    python -m strategy_audit.run_clusters assess <directory>      (the strategies; audit-clusters.json)
    python -m strategy_audit.run_clusters store <directory>       (POSTGRES_DSN; cluster_pattern_stats)

Patterns and bars come from Grid's ``cluster_events`` and ``cluster_bars``; a
pattern is used from ``known_at`` on, the order fills at the next minute's open
and pays the audit's costs. All rules below were written before any of their
returns was looked at. 2026 is sealed: it is reported once and chooses nothing.

* ``CL_<PATTERN>``: with the pattern or against it, all of them or the stronger half
  (stronger than the median of the 200 before it);
* ``CL_STACK_RETEST``: the first return of the price to a stack of imbalances;
* ``CL_REVERSAL_TREND`` / ``CL_CONTINUATION``: reversal patterns towards the week's trend,
  continuation patterns with it;
* ``CL_CONFLUENCE``: patterns of 15m, 1h and 4h that agree;
* ``CL_BIG_FLOW``: net volume of single trades of 100,000 USD and more, unusual for its month;
* ``CL_REVERSAL_BOOK``: reversal patterns confirmed by the order book of the last 15 minutes;
* ``BOOK_FLOW``: orders eaten and withdrawn near the price, without any cluster;
* ``CL_MODEL``: ridge regression of the next day's return on cluster and book features,
  fitted every half year on everything before.
"""
from __future__ import annotations

import itertools
import json
import math
import os
import sys
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, levels as lv, publish, stats

TIMEFRAMES = {"15m": 15, "1h": 60, "4h": 240}
STAT_TIMEFRAMES = {"5m": 5, **TIMEFRAMES, "1d": 1440}
PATTERNS = ("stacked_imbalance", "absorption", "exhaustion", "unfinished_auction", "delta_divergence", "delta_reversal",
            "initiative", "effort_no_result", "poc_migration", "poc_at_extreme", "trapped", "big_trades",
            "value_breakout", "value_return", "naked_poc")
REVERSAL = ("absorption", "exhaustion", "delta_divergence", "delta_reversal", "effort_no_result", "trapped")
CONTINUATION = ("initiative", "poc_migration", "big_trades", "value_breakout")
HORIZONS = (60, 240, 1440)
HOLD_BARS = {"15m": (16, 96), "1h": (12, 72), "4h": (6, 30)}
STOPS = (1.5, 3.0)                   # ATR of the pattern's timeframe
RETEST_BARS = 24
BOOK = ("near_bid_avg", "near_ask_avg", "eaten_bid", "eaten_ask", "pulled_bid", "pulled_ask")
EVENT_FIELDS = ("tf", "t", "known", "pattern", "side", "price", "strength", "lo", "hi")
BAR_FIELDS = ("t", "o", "h", "l", "c", "buy", "sell", "dh", "dl", "bb", "bs", "poc", "val", "vah", "complete")


def export(directory, symbol="BTCUSDT"):
    import psycopg
    if not symbol.isalnum():
        raise ValueError("symbol")
    tfs = ",".join(f"'{x}'" for x in STAT_TIMEFRAMES)
    names = ",".join(f"'{x}'" for x in PATTERNS)
    nan = "'NaN'::float8"
    events = f"""SELECT array_position(ARRAY[{tfs}],tf)::float8,(extract(epoch FROM ts)*1000)::float8,(extract(epoch FROM known_at)*1000)::float8,
      array_position(ARRAY[{names}],pattern)::float8,direction::float8,price,strength,
      coalesce((features->>'lo')::float8,{nan}),coalesce((features->>'hi')::float8,{nan})
      FROM cluster_events WHERE symbol='{symbol}' ORDER BY known_at,tf,pattern,direction,price"""
    bars = "SELECT (extract(epoch FROM ts)*1000)::float8,open,high,low,close,buy_volume,sell_volume,"
    bars += ",".join(f"coalesce({c},{nan})" for c in ("delta_high", "delta_low", "big_buy", "big_sell", "poc", "val", "vah"))
    out = {}
    with psycopg.connect(os.environ["POSTGRES_DSN"], options="-c default_transaction_read_only=on") as con:
        def read(sql, columns):
            with con.cursor().copy(f"COPY ({sql}) TO STDOUT (FORMAT binary)") as copy:
                return data.parse_copy(b"".join(bytes(x) for x in copy), columns)
        out["events"] = read(events, len(EVENT_FIELDS))
        for tf in STAT_TIMEFRAMES:
            out["bars_" + tf] = read(f"{bars},complete::int::float8 FROM cluster_bars WHERE symbol='{symbol}' AND tf='{tf}' ORDER BY ts", len(BAR_FIELDS))
    part = Path(directory) / "clusters.part.npz"
    np.savez(part, **out)
    os.replace(part, Path(directory) / "clusters.npz")
    print({k: v.shape for k, v in out.items()})


def load(directory):
    with np.load(Path(directory) / "clusters.npz") as z:
        e = dict(zip(EVENT_FIELDS, z["events"].T))
        bars = {tf: dict(zip(BAR_FIELDS, z["bars_" + tf].T)) for tf in STAT_TIMEFRAMES}
    e["tf"] = np.array(list(STAT_TIMEFRAMES))[e["tf"].astype(int) - 1]
    e["pattern"] = np.array(PATTERNS)[e["pattern"].astype(int) - 1]
    for x in (e, *bars.values()):
        for k in ("t", "known"):
            if k in x:
                x[k] = x[k].astype("i8")
    e["side"] = e["side"].astype("i8")
    return e, bars


def load_book(directory, m):
    """Order book per stored minute row of ``m`` (NaN without a book); only the columns used here."""
    out = {k: np.full(len(m["t"]), np.nan) for k in BOOK}
    for f in sorted((Path(directory) / "book-minutes").glob("????-??-??.npz")):
        with np.load(f) as z:
            names, rows = [str(c) for c in z["columns"]], z["rows"]
        start = rows[:, 0].astype("i8") // data.MIN * data.MIN      # stored: the minute's last snapshot
        at = np.searchsorted(m["t"], start)
        ok = at < len(m["t"])
        ok[ok] = m["t"][at[ok]] == start[ok]
        for k in BOOK:
            out[k][at[ok]] = rows[ok, names.index(k)]
    if not np.isfinite(out[BOOK[0]]).any():
        raise ValueError("no minute of the order book matches the candles")
    return out


def select(e, tf=None, patterns=None):
    ok = np.ones(len(e["t"]), bool)
    if tf is not None:
        ok &= e["tf"] == tf
    if patterns is not None:
        ok &= np.isin(e["pattern"], patterns)
    return {k: v[ok] for k, v in e.items()}


def stronger(strength, n=200):
    """Above the median of the ``n`` earlier values (none before there are 50)."""
    out = np.zeros(len(strength), bool)
    for a in range(50, len(strength), 25):         # the median is renewed every 25 events
        out[a:a + 25] = strength[a:a + 25] > np.median(strength[max(0, a - n):a])
    return out


def last_sum(values, n):
    """Sum of the last ``n`` minutes up to each row's PREVIOUS minute; NaN when half of them are missing."""
    ok = np.isfinite(values)
    a = np.cumsum(np.r_[0.0, np.where(ok, values, 0)])
    k = np.cumsum(np.r_[0, ok])
    i = np.arange(len(values))
    j = np.maximum(i - n, 0)
    return np.where(k[i] - k[j] >= n / 2, (a[i] - a[j]) / np.maximum(k[i] - k[j], 1) * n, np.nan)


def fill_rows(m, known):
    """Row of the minute that opens at ``known`` (where the order fills), -1 when it is not stored."""
    i = np.searchsorted(m["t"], known)
    return np.where((i < len(m["t"])) & (m["t"][np.minimum(i, len(m["t"]) - 1)] == known), i, -1)


def atr_known(bars, known):
    """ATR of the last 20 bars that closed by ``known``."""
    width = int(np.median(np.diff(bars["t"][:1000])))
    k = np.searchsorted(bars["t"] + width, known, side="right") - 1
    return np.where(k >= 20, lv.atr(bars)[np.maximum(k, 0)], np.nan)


def trades(m, tf, known, side, atr, out, tag, holds=None, stops=STOPS):
    """Adds one set of trades per holding time and stop distance. One entry per moment: opposite signals cancel."""
    known, inverse = np.unique(known, return_inverse=True)
    total = np.bincount(inverse, side, len(known))
    first = np.full(len(known), np.nan)
    first[inverse] = atr
    i = fill_rows(m, known)
    k = np.flatnonzero((total != 0) & (i > 0) & np.isfinite(first))
    if len(k) < 50:
        return
    i, s, a = i[k], np.sign(total[k]).astype("i8"), first[k]
    px = m["c"][i - 1]
    for bars, stop in itertools.product(holds or HOLD_BARS[tf], stops):
        tr = engine.simulate(m, i, s, px - s * stop * a, np.full(len(k), np.nan), np.full(len(k), bars * TIMEFRAMES[tf]))
        if len(tr):
            out[f"{tf}/{tag}/{bars}b/sl{stop:g}"] = tr


def retests(m, e, atr, width):
    """(known, side, atr) of the first return into each stack's range after the price had left it."""
    out = []
    lows, highs, t = m["l"], m["h"], m["t"]
    for k in range(len(e["t"])):
        i = np.searchsorted(t, e["known"][k])
        j = min(i + RETEST_BARS * width, len(t))
        if j - i < 2 or not math.isfinite(atr[k]):
            continue
        s = e["side"][k]
        edge = e["hi"][k] if s > 0 else e["lo"][k]
        away = np.flatnonzero((lows[i:j] - edge) * s > .5 * atr[k] if s > 0 else (highs[i:j] - edge) * s > .5 * atr[k])
        if not len(away):
            continue
        back = np.flatnonzero((lows[i + away[0]:j] <= edge) if s > 0 else (highs[i + away[0]:j] >= edge))
        if len(back):
            out.append((t[i + away[0] + back[0]] + data.MIN, s, atr[k]))
    r = np.array(out, "f8").reshape(-1, 3)
    r = r[np.argsort(r[:, 0], kind="stable")]
    return r[:, 0].astype("i8"), r[:, 1].astype("i8"), r[:, 2]


def ways(out, m, tf, known, side, atr, tag):
    trades(m, tf, known, side, atr, out, tag + "-with")
    trades(m, tf, known, -side, atr, out, tag + "-against")


def model_features(m, bars, e, book):
    """Matrix of what is known when each 4h bar closes; the moment itself; names."""
    b = bars["4h"]
    now = b["t"] + 240 * data.MIN
    out = {}
    for tf in ("1h", "4h", "1d"):
        x = bars[tf]
        width = STAT_TIMEFRAMES[tf] * data.MIN
        vol = x["buy"] + x["sell"]
        rng = np.maximum(x["h"] - x["l"], 1e-9)
        with np.errstate(invalid="ignore", divide="ignore"):
            cols = {"delta": (x["buy"] - x["sell"]) / vol, "poc": (x["poc"] - x["l"]) / rng, "close": (x["c"] - x["l"]) / rng,
                    "close_poc": (x["c"] - x["poc"]) / lv.atr(x), "area": (x["vah"] - x["val"]) / rng,
                    "delta_up": x["dh"] / vol, "delta_down": x["dl"] / vol, "big": (x["bb"] - x["bs"]) / vol, "big_share": (x["bb"] + x["bs"]) / vol}
        k = np.searchsorted(x["t"] + width, now, side="right") - 1
        for name, v in cols.items():
            out[f"{tf}_{name}"] = np.where(k >= 0, v[np.maximum(k, 0)], np.nan)
    for name in PATTERNS:
        q = select(e, None, (name,))
        for hours in (4, 24):
            c = np.cumsum(np.r_[0, q["side"]])
            out[f"{name}_{hours}h"] = (c[np.searchsorted(q["known"], now, side="right")]
                                       - c[np.searchsorted(q["known"], now - hours * 3_600_000, side="right")]).astype("f8")
    if book is not None:
        i = np.minimum(np.searchsorted(m["t"], now), len(m["t"]) - 1)
        for minutes in (15, 240):
            s = {k: last_sum(book[k], minutes)[i] for k in BOOK}
            with np.errstate(invalid="ignore", divide="ignore"):
                for a, b2, name in (("near_bid_avg", "near_ask_avg", "depth"), ("eaten_ask", "eaten_bid", "eaten"), ("pulled_ask", "pulled_bid", "pulled")):
                    out[f"book_{name}_{minutes}m"] = (s[a] - s[b2]) / (s[a] + s[b2])
    return np.column_stack(list(out.values())), now, list(out)


def build(m, e, bars, book, labels):
    from .run_new import forecast
    found = {}
    into = lambda name: found.setdefault(name, {})                                     # noqa: E731
    atr_of = {tf: atr_known(bars[tf], e["known"]) for tf in TIMEFRAMES}
    flow = {}
    for minutes in (15, 60):
        s = {k: last_sum(book[k], minutes) for k in BOOK}
        with np.errstate(invalid="ignore", divide="ignore"):
            flow[minutes] = {"depth": (s["near_bid_avg"] - s["near_ask_avg"]) / (s["near_bid_avg"] + s["near_ask_avg"]),
                             "eaten": (s["eaten_ask"] - s["eaten_bid"]) / (s["eaten_ask"] + s["eaten_bid"]),
                             "pulled": (s["pulled_ask"] - s["pulled_bid"]) / (s["pulled_ask"] + s["pulled_bid"])}

    def at_minute(values, known):
        i = np.minimum(np.searchsorted(m["t"], known), len(m["t"]) - 1)
        return values[i]

    for tf, width in TIMEFRAMES.items():
        for name in PATTERNS:
            ok = (e["tf"] == tf) & (e["pattern"] == name)
            known, side, atr = e["known"][ok], e["side"][ok], atr_of[tf][ok]
            strong = stronger(e["strength"][ok])
            ways(into("CL_" + name.upper()), m, tf, known, side, atr, "all")
            ways(into("CL_" + name.upper()), m, tf, known[strong], side[strong], atr[strong], "strong")
        ok = (e["tf"] == tf) & (e["pattern"] == "stacked_imbalance")
        known, side, atr = retests(m, {k: v[ok] for k, v in e.items()}, atr_of[tf][ok], width)
        ways(into("CL_STACK_RETEST"), m, tf, known, side, atr, "first")

        for name, group in (("CL_REVERSAL_TREND", REVERSAL), ("CL_CONTINUATION", CONTINUATION)):
            ok = (e["tf"] == tf) & np.isin(e["pattern"], group)
            known, side, atr = e["known"][ok], e["side"][ok], atr_of[tf][ok]
            trend = at_minute(labels[1], known)
            for tag, k in (("with-trend", trend == side), ("against-trend", trend == -side)):
                trades(m, tf, known[k], side[k], atr[k], into(name), tag)
        ok = (e["tf"] == tf) & np.isin(e["pattern"], REVERSAL)
        known, side, atr = e["known"][ok], e["side"][ok], atr_of[tf][ok]
        with np.errstate(invalid="ignore"):
            for sign in ("depth", "eaten", "pulled"):
                v = at_minute(flow[15][sign], known) * side
                trades(m, tf, known[v > .2], side[v > .2], atr[v > .2], into("CL_REVERSAL_BOOK"), sign + "-agrees")
                trades(m, tf, known[v < -.2], side[v < -.2], atr[v < -.2], into("CL_REVERSAL_BOOK"), sign + "-disagrees")

        # Unusual for the last 30 days, measured at the close of each bar.
        b = bars[tf]
        now = b["t"] + width * data.MIN
        atr = atr_known(b, now)
        month = 30 * 1440 // width

        def z(v):
            ok = np.isfinite(v)
            c, q, n = (np.cumsum(np.r_[0.0, np.where(ok, x, 0)]) for x in (v, v * v, ok.astype("f8")))
            i = np.arange(len(v))
            j = np.maximum(i - month, 0)
            with np.errstate(invalid="ignore", divide="ignore"):
                k = n[i] - n[j]
                mean = (c[i] - c[j]) / k
                return np.where(k >= month / 2, (v - mean) / np.sqrt((q[i] - q[j]) / k - mean ** 2), np.nan)
        with np.errstate(invalid="ignore"):
            for limit in (2.0, 3.0):
                v = z(b["bb"] - b["bs"])
                k = np.abs(v) >= limit
                ways(into("CL_BIG_FLOW"), m, tf, now[k], np.sign(v[k]).astype("i8"), atr[k], f"z{limit:g}")
                for sign in ("depth", "eaten", "pulled"):
                    v = z(at_minute(flow[min(60, width)][sign], now))
                    k = np.abs(v) >= limit
                    ways(into("BOOK_FLOW"), m, tf, now[k], np.sign(v[k]).astype("i8"), atr[k], f"{sign}-z{limit:g}")

    # Agreement: net direction of the patterns of the last hour (15m), four hours (1h) and day (4h).
    b = bars["1h"]
    now = b["t"] + 60 * data.MIN
    score = np.zeros((3, len(now)))
    for k, (tf, back) in enumerate((("15m", 1), ("1h", 4), ("4h", 24))):
        q = select(e, tf)
        c = np.cumsum(np.r_[0, q["side"]])
        score[k] = np.sign(c[np.searchsorted(q["known"], now, side="right")] - c[np.searchsorted(q["known"], now - back * 3_600_000, side="right")])
    side = np.where((score > 0).all(0), 1, np.where((score < 0).all(0), -1, 0))
    fresh = (side != 0) & (np.r_[0, side[:-1]] != side)
    ways(into("CL_CONFLUENCE"), m, "1h", now[fresh], side[fresh], atr_known(b, now)[fresh], "3tf")

    x, now, names = model_features(m, bars, e, book)
    i = fill_rows(m, now)
    y = np.full(len(now), np.nan)
    ok = (i >= 0) & (i + 1440 < len(m["t"]))
    y[ok] = m["o"][i[ok] + 1440] / m["o"][i[ok]] - 1
    y[ok & (m["t"][np.minimum(i + 1440, len(m["t"]) - 1)] - now != data.DAY)] = np.nan
    f = forecast(x, y, now, data.DAY, int(m["t"][-1]) + 1) * 1e4
    atr = atr_known(bars["4h"], now)
    for edge in (15.0, 30.0, 60.0):
        with np.errstate(invalid="ignore"):
            k = np.abs(f) > edge
        trades(m, "4h", now[k], np.sign(f[k]).astype("i8"), atr[k], into("CL_MODEL"), f"{edge:g}bp")
    return {k: v for k, v in found.items() if v}


_SHARED = {}
WORKERS = 4


def _shared(directory):
    m = data.load(directory)
    _SHARED.update(m=m, labels=stats.regimes(m))


def _assess(job):
    """One strategy: its record and the trades behind it (runs in a worker)."""
    name, variants, default, trials = job
    m, kept = _SHARED["m"], {}
    rec = evaluate.assess(m, name, variants, default, trials, _SHARED["labels"], runs=40, keep=kept)
    rec["each_variant"] = {k: {f: d.get(f) for f in ("trades", "gross_bps", "gross_ci", "net_bps", "net_ci")}
                           for k, d in ((k, evaluate.describe(m, before(m, t))) for k, t in variants.items())}
    return rec, kept


def assess_all(directory, m, found, default):
    """Every strategy of ``found`` in ``WORKERS`` processes; records and trades in the order of ``found``."""
    from concurrent.futures import ProcessPoolExecutor
    for out in (sys.stdout, sys.stderr):
        out.reconfigure(encoding="utf-8")               # verdicts are in Russian, a Windows console is not
    count = sum(len(v) for v in found.values())
    print(len(found), "strategies,", count, "configurations", flush=True)
    jobs = [(name, v, default(v), evaluate.TRIALS + count) for name, v in found.items()]
    records, kept = [], {}
    with ProcessPoolExecutor(WORKERS, initializer=_shared, initargs=(directory,)) as pool:
        for rec, trades_ in pool.map(_assess, jobs):
            kept.update(trades_)
            records.append(rec)
            print(evaluate.line(rec), flush=True)
            h = rec.get("holdout") or {}
            print("    sealed:", h.get("variant"), h.get("trades"), h.get("gross_bps"), h.get("net_bps"), h.get("net_ci"), flush=True)
    return records, kept


def assess(directory):
    m = data.load(directory)
    e, bars = load(directory)
    found = build(m, e, bars, load_book(directory, m), stats.regimes(m))
    # The default was fixed beforehand: with the pattern, on 1h, the longer holding, the wider stop.
    rank = lambda k: (not k.startswith("1h/"), "against" in k, not k.endswith(f"/{HOLD_BARS['1h'][1]}b/sl3"), k)     # noqa: E731
    records, kept = assess_all(directory, m, found, lambda v: min(v, key=rank))
    publish.save(directory, kept)
    (Path(directory) / "audit-clusters.json").write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")


def before(m, t):
    """Trades that ended before the sealed period."""
    return t.take(m["t"][t.exit] < evaluate.ms(evaluate.HOLDOUT))


def followed(m, known, side, minutes):
    """Return in the pattern's direction from the next open over ``minutes``; NaN across holes."""
    i = fill_rows(m, known)
    j = np.minimum(i + minutes, len(m["t"]) - 1)
    ok = (i >= 0) & (m["t"][j] - known == minutes * data.MIN)
    out = np.full(len(known), np.nan)
    out[ok] = (m["o"][j[ok]] / m["o"][i[ok]] - 1) * side[ok]
    return out


def events(directory):
    """Mean return after every pattern before the sealed period and in it, with the market's own drift beside it."""
    m = data.load(directory)
    e, _ = load(directory)
    sealed = evaluate.ms(evaluate.HOLDOUT)
    out = []
    for tf, name, side, h in itertools.product(STAT_TIMEFRAMES, PATTERNS, (1, -1), HORIZONS):
        ok = (e["tf"] == tf) & (e["pattern"] == name) & (e["side"] == side)
        known = np.unique(e["known"][ok])
        r = followed(m, known, np.full(len(known), side), h)
        good = np.isfinite(r)
        old = good & (known + h * data.MIN < sealed)
        if old.sum() < 50:
            continue
        x, day = r[old], known[old] // data.DAY
        lo, hi = stats.ratio_interval(day, x, runs=1000)
        every = np.arange(known[old][0], known[old][-1], 60 * data.MIN)
        usual = np.nanmean(followed(m, every, np.full(len(every), side), h))
        new = good & (known >= sealed)
        se = (hi - lo) / 3.92
        out.append({"tf": tf, "pattern": name, "direction": side, "horizon_minutes": h, "events": int(old.sum()),
                    "mean_bps": round(x.mean() * 1e4, 3), "ci_low_bps": round(lo * 1e4, 3), "ci_high_bps": round(hi * 1e4, 3),
                    "usual_bps": round(usual * 1e4, 3), "hit_rate": round(float((x > 0).mean()), 4),
                    "p": math.erfc(abs(x.mean() - usual) / se / math.sqrt(2)) if se > 0 else 1.0,
                    "first_ms": int(known[old][0]), "last_ms": int(known[old][-1]),
                    "sealed_events": int(new.sum()), "sealed_mean_bps": round(float(r[new].mean()) * 1e4, 3) if new.any() else None})
    for row, q in zip(out, stats.benjamini_hochberg([x["p"] for x in out])):
        row["q"] = round(float(q), 5)
        row["p"] = round(row["p"], 6)
    (Path(directory) / "cluster-events.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    best = sorted(out, key=lambda x: x["p"])
    print(len(out), "tests; q<=0.05:", sum(x["q"] <= .05 for x in out))
    for x in best[:25]:
        print(x)


def store(directory, symbol="BTCUSDT", rules_version=1):
    import datetime as dt
    import psycopg
    at = lambda ms: dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc)              # noqa: E731
    found = json.loads((Path(directory) / "cluster-events.json").read_text(encoding="utf-8"))
    with psycopg.connect(os.environ["POSTGRES_DSN"]) as con, con.cursor() as cur:
        cur.executemany("""INSERT INTO cluster_pattern_stats(symbol,tf,pattern,direction,horizon_minutes,events,mean_bps,ci_low_bps,
          ci_high_bps,usual_bps,hit_rate,first_ts,last_ts,rules_version) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
          ON CONFLICT(symbol,tf,pattern,direction,horizon_minutes) DO UPDATE SET events=EXCLUDED.events,mean_bps=EXCLUDED.mean_bps,
          ci_low_bps=EXCLUDED.ci_low_bps,ci_high_bps=EXCLUDED.ci_high_bps,usual_bps=EXCLUDED.usual_bps,hit_rate=EXCLUDED.hit_rate,
          first_ts=EXCLUDED.first_ts,last_ts=EXCLUDED.last_ts,rules_version=EXCLUDED.rules_version,updated_at=now()""",
                        [(symbol, x["tf"], x["pattern"], x["direction"], x["horizon_minutes"], x["events"], x["mean_bps"], x["ci_low_bps"],
                          x["ci_high_bps"], x["usual_bps"], x["hit_rate"], at(x["first_ms"]), at(x["last_ms"]), rules_version) for x in found])
    print(len(found), "rows stored")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("export", "events", "assess", "store"):
        raise SystemExit(__doc__)
    {"export": export, "events": events, "assess": assess, "store": store}[sys.argv[1]](sys.argv[2])
