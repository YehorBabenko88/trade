"""What the order book and the tape of forced closings say about levels: accretion, evaporation, cascade.

Used by ``run_sphere`` (part ``book``: what happens) and ``sphere_hypotheses`` (whether it can be traded). Every number of the
rules is in ``book_checks`` and ``book_hypotheses`` of ``sphere_grid_full2021.json``. Nothing is filled in: a minute that the
records do not cover is NaN, a market without records gets no check at all.

* ``book``: ``book-minutes`` of ``strategy_audit.books`` (Bybit's own archive, from 2023-01-18). Its depth is kept by distance from
  the price, not by price, and the archive shows fewer bps with the years (about 20 in 2023, 4 since the autumn of 2025). So the depth
  "at a level" is the depth within ``band_bps`` of the price at the last minute before the touch, on the level's side.
* ``forced``: closings by force on BITFINEX (``strategy_audit.outside``). Bybit publishes no history of its own liquidations and the
  database has none, so this is another exchange and the results say so; it never stands in for Bybit's tape.
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from math_backtest.research import level_gravity as lg
from math_backtest.research import phase_sphere as ps

from . import data, stats

MIN, DAY = data.MIN, data.DAY
SIDES = (("bid", -1), ("ask", 1))            # the side of the book and the direction through it
FIELDS = ("mid", "reach_bps", "bid_5", "ask_5", "eaten_bid", "eaten_ask", "pulled_bid", "pulled_ask",
          *(f"wall_{s}_{k}" for s in ("bid", "ask") for k in ("bps", "usd", "prev_left")))


# ------------------------------------------------------------------ the records on the minutes of a market

def load_book(home, t):
    """{field: value at the close of each minute of ``t``}, NaN where the archive has no row; None without any row."""
    files = sorted((Path(home) / "book-minutes").glob("????-??-??.npz"))
    out, found = {k: np.full(len(t), np.nan) for k in FIELDS}, 0
    for f in files:
        with np.load(f) as z:
            names, x = [str(c) for c in z["columns"]], z["rows"]
        at = x[:, 0].astype("i8") // MIN * MIN
        i = np.searchsorted(t, at)
        ok = (i < len(t)) & (t[np.minimum(i, len(t) - 1)] == at)
        found += int(ok.sum())
        for k in FIELDS:
            out[k][i[ok]] = x[ok, names.index(k)]
    return out if found else None


def load_forced(home, t):
    """USD of longs and shorts closed by force on Bitfinex in each minute of ``t``; None until the record is whole."""
    from . import outside
    got = outside.forced(home, int(t[-1]))
    if got is None or not len(got["t"]):
        return None
    out = {}
    for k in ("longs", "shorts"):
        x = np.where((t >= got["t"][0]) & (t < int(got["until"][0])), 0.0, np.nan)
        i = np.searchsorted(t, got["t"])
        ok = (i < len(t)) & (t[np.minimum(i, len(t) - 1)] == got["t"])
        x[i[ok]] = got[k][ok]
        out[k] = x
    return out


# ------------------------------------------------------------------ small statistics

def mean_by_day(day, x):
    """Mean, 95 % interval from whole days, number."""
    ok = np.isfinite(x)
    day, x = day[ok], x[ok]
    if len(x) < 2:
        return {"n": int(len(x)), "mean": None, "ci": [None, None]}
    return {"n": int(len(x)), "mean": float(x.mean()), "ci": list(stats.ratio_interval(day, x))}


def gap_by_day(day_a, a, day_b, b, runs=2000, block=5, seed=0):
    """mean(a) - mean(b) with a 95 % interval: runs of ``block`` days are drawn for both at once."""
    ka, kb = np.isfinite(a), np.isfinite(b)
    day_a, a, day_b, b = day_a[ka], a[ka], day_b[kb], b[kb]
    days = np.unique(np.r_[day_a, day_b])
    if min(len(a), len(b)) < 30 or len(days) < 10:
        return {"n": [int(len(a)), int(len(b))], "gap": None, "ci": [None, None]}
    col = [np.bincount(np.searchsorted(days, d), w, len(days)) for d, w in ((day_a, a), (day_a, np.ones(len(a))), (day_b, b), (day_b, np.ones(len(b))))]
    run = [np.r_[0.0, np.cumsum(np.r_[c, c[:block]])] for c in col]
    s = np.random.default_rng(seed).integers(0, len(days), (runs, math.ceil(len(days) / block)))
    sa, na, sb, nb = ((c[s + block] - c[s]).sum(1) for c in run)
    with np.errstate(invalid="ignore", divide="ignore"):
        d = sa / na - sb / nb
    return {"n": [int(len(a)), int(len(b))], "gap": float(a.mean() - b.mean()), "ci": [float(x) for x in np.nanquantile(d, (.025, .975))]}


def by_year(t, fn):
    """{year: fn(mask of its rows)}."""
    y = t.astype("datetime64[ms]").astype("datetime64[Y]").astype(int) + 1970
    return {str(k): fn(y == k) for k in np.unique(y)}


def whole_runs(t):
    """Number of holes before each minute: two minutes with the same number have every minute between them."""
    return np.r_[0, np.cumsum(np.diff(t) != MIN)]


def ahead(m, rows, side, minutes):
    """Move after the close of ``rows`` in the direction ``side``, in bps; NaN over a hole."""
    hole, c = whole_runs(m["t"]), np.log(m["c"])
    to = np.minimum(rows + minutes, len(c) - 1)
    ok = (rows + minutes < len(c)) & (hole[to] == hole[rows])
    return np.where(ok, side * (c[to] - c[rows]) * 1e4, np.nan)


# ------------------------------------------------------------------ accretion

def accretion(t, book, rows, side, before):
    """ln(depth at the last close before the minute ``rows`` / its mean over the ``before`` minutes earlier), on the side of the level."""
    hole, out = whole_runs(t), np.full(len(rows), np.nan)
    for name, s in SIDES:
        d = book[f"{name}_5"]
        sums, known = (np.r_[0.0, np.cumsum(x)] for x in (np.nan_to_num(d), np.isfinite(d)))
        k = np.flatnonzero((side == s) & (rows > before))
        a = rows[k]
        whole = (known[a - 1] - known[a - 1 - before] == before) & (hole[a] == hole[a - 1 - before]) & np.isfinite(d[a - 1])
        mean = (sums[a - 1] - sums[a - 1 - before]) / before
        ok = whole & (d[a - 1] > 0) & (mean > 0)
        out[k[ok]] = np.log(d[a[ok] - 1] / mean[ok])
    return out


def touches(c, K=60):
    """First touches of volume levels: (row, side, level, move on after it), and the same of the mirror levels."""
    s = c["gravity"][K]
    out = []
    for when, cont, sign in (("when", "cont", 1), ("when_mirror", "cont_mirror", -1)):
        k = (s["kind"] == lg.HVN) & (s[when] <= K)
        rows, side = (s["row"][k] + s[when][k]).astype("i8"), (sign * s["side"][k]).astype("i8")
        o = np.lexsort((s["level"][k], rows))
        out.append((rows[o], side[o], s["level"][k][o], s[cont][k][o]))
    return out


def accretion_checks(m, c, book, g):
    real, fake = touches(c)
    out = {}
    for before in g["before_min"]:
        a, b = (accretion(m["t"], book, x[0], x[1], before) for x in (real, fake))
        da, db = (m["t"][x[0]] // DAY for x in (real, fake))
        ok = np.isfinite(a)
        rec = {"touches": int(ok.sum()), "level": mean_by_day(da, a), "mirror": mean_by_day(db, b), "gap": gap_by_day(da, a, db, b),
               "gap_by_year": {y: gap_by_day(da[k], a[k], db[j], b[j]) for (y, k), j in
                               ((z, m["t"][fake[0]].astype("datetime64[ms]").astype("datetime64[Y]").astype(int) + 1970 == int(z[0]))
                                for z in by_year(m["t"][real[0]], lambda k: k).items())}}
        if ok.sum() >= 90:
            lo, hi = np.quantile(a[ok], (1 / 3, 2 / 3))
            top, low = a >= hi, a <= lo
            rec["move_on_sigma_top_minus_bottom_third"] = gap_by_day(da[top], real[3][top], da[low], real[3][low])
        out[f"{before}m"] = rec
    return out


# ------------------------------------------------------------------ evaporation against eating

EATEN, PULLED = 1, 2


def episodes(m, book, least_bps):
    """Walls (the largest level near the price) from the first minute sample to the last with the same price.

    Columns: start row, end row (the first sample without it), side (-1 bid, +1 ask), cause, minutes, usd, bps. Cause: ``EATEN``, the price
    came to it; ``PULLED``, less than half is left and the price never came; 0 (censored): it still rests there but another is
    larger, it is out of the archive's sight, or the record has a hole."""
    t, hole, cols = m["t"], whole_runs(m["t"]), []
    for name, s in SIDES:
        bps, usd, left = (book[f"wall_{name}_{k}"] for k in ("bps", "usd", "prev_left"))
        price = np.round(book["mid"] * (1 + s * bps / 1e4), 2)
        there = np.isfinite(price)
        same = np.r_[False, there[1:] & there[:-1] & (price[1:] == price[:-1]) & (hole[1:] == hole[:-1])]
        begins = np.flatnonzero(there & ~same)
        stops = np.flatnonzero(~same)
        nxt = np.searchsorted(stops, begins, side="right")
        k = (nxt < len(stops)) & (bps[begins] >= least_bps)
        a, b = begins[k], stops[np.minimum(nxt, len(stops) - 1)][k]
        P = price[a]
        seen = (hole[a] == hole[b]) & np.isfinite(book["mid"][b])
        reached = seen & ((m["l"][b] <= P) if s < 0 else (m["h"][b] >= P))
        sight = np.abs(P / book["mid"][b] - 1) * 1e4 <= book["reach_bps"][b]
        gone = seen & ~reached & sight & (left[b] < .5)
        cause = np.where(reached, EATEN, np.where(gone, PULLED, 0))
        cols.append(np.column_stack([a, b, np.full(len(a), s), cause, b - a, usd[a], bps[a]]))
    x = np.concatenate(cols)
    return x[np.argsort(x[:, 0], kind="stable")]


def incidence(minutes, cause, at):
    """Aalen-Johansen: {cause: [share ended by it within each time of ``at``]}."""
    top = int(max(at))
    T = np.minimum(minutes, top + 1).astype("i8")
    n = np.bincount(T, minlength=top + 2)
    risk = len(T) - np.r_[0, np.cumsum(n)[:-1]]
    alive, total, out = 1.0, {EATEN: 0.0, PULLED: 0.0}, {EATEN: [], PULLED: []}
    d = {e: np.bincount(T[cause == e], minlength=top + 2) for e in out}
    for k in range(1, top + 1):
        if risk[k]:
            for e in out:
                total[e] += alive * d[e][k] / risk[k]
            alive *= 1 - (d[EATEN][k] + d[PULLED][k]) / risk[k]
        if k in at:
            for e in out:
                out[e].append(total[e])
    return out


def fine_gray(minutes, cause, X, event, top, steps=12):
    """Coefficients of the subdistribution hazard of ``event`` (Fine and Gray 1999): those ended by the other cause stay at risk with
    the weight G(t-)/G(T-) of the censoring. Times are whole minutes up to ``top``; ties as Breslow. None when it cannot be fitted."""
    T, e = np.minimum(minutes, top).astype("i8"), np.where(minutes > top, 0, cause)
    n = len(T)
    if (e == event).sum() < 50 or n < 200:
        return None
    risk = n - np.r_[0, np.cumsum(np.bincount(T, minlength=top + 1))[:-1]]
    cens, ended = (np.bincount(T[k], minlength=top + 1) for k in (e == 0, e != 0))
    with np.errstate(invalid="ignore", divide="ignore"):                       # events of a minute come before its censorings
        step = np.where(risk - ended > 0, 1 - cens / np.maximum(risk - ended, 1), 1.0)
    G = np.r_[1.0, np.cumprod(step)[:-1]]                                     # G(t-)
    other, mine = (e != event) & (e != 0), e == event
    p, pairs = X.shape[1], [(a, b) for a in range(X.shape[1]) for b in range(a, X.shape[1])]
    d = np.bincount(T[mine], minlength=top + 1).astype("f8")
    sums = np.array([X[mine, a].sum() for a in range(p)])
    later = lambda v: np.cumsum(np.bincount(T, v, top + 1)[::-1])[::-1]                                  # noqa: E731  T >= k
    share = np.where(other, 1 / np.maximum(G[T], 1e-12), 0.0)
    before = lambda v: np.r_[0.0, np.cumsum(np.bincount(T, v * share, top + 1))[:-1]] * G                # noqa: E731  T < k
    w = np.zeros(p)
    for _ in range(steps):
        r = np.exp(X @ w)
        S0 = later(r) + before(r)
        S1 = np.stack([later(r * X[:, a]) + before(r * X[:, a]) for a in range(p)], 1)
        use = d > 0
        mean = S1[use] / S0[use, None]
        grad = sums - (d[use, None] * mean).sum(0)
        H = np.zeros((p, p))
        for a, b in pairs:
            v = r * X[:, a] * X[:, b]
            H[a, b] = H[b, a] = (d[use] * ((later(v) + before(v))[use] / S0[use] - mean[:, a] * mean[:, b])).sum()
        move = np.linalg.solve(H + 1e-9 * np.eye(p), grad)
        w = w + move
        if np.abs(move).max() < 1e-7:
            break
    return w


def evaporation_checks(m, c, book, g):
    x = episodes(m, book, g["least_bps"])
    a, b, side, cause, minutes, usd, bps = x.T
    a, b = a.astype("i8"), b.astype("i8")
    t, top = m["t"][a], max(g["minutes"])
    lp, back = np.log(m["c"]), np.maximum(a - 5, 0)
    hole = whole_runs(m["t"])
    toward = np.where((a >= 5) & (hole[a] == hole[back]), side * (lp[a] - lp[back]) / (c["sig"][a] * math.sqrt(5)), np.nan)
    Z = np.column_stack([np.log(usd), bps, toward])
    good = np.isfinite(Z).all(1)

    def one(k):
        out = {"walls": int(k.sum()), "eaten": int((cause[k] == EATEN).sum()), "pulled": int((cause[k] == PULLED).sum()), "censored": int((cause[k] == 0).sum())}
        if not k.any():
            return out
        inc = incidence(minutes[k], cause[k], g["minutes"])
        out["incidence"] = {"minutes": list(g["minutes"]), "eaten": inc[EATEN], "pulled": inc[PULLED]}
        q = k & good
        if q.sum() >= 200:
            z = (Z[q] - Z[q].mean(0)) / Z[q].std(0)
            for e, name in ((EATEN, "eaten"), (PULLED, "pulled")):
                w = fine_gray(minutes[q], cause[q], z, e, top)
                out[f"fine_gray_{name}"] = None if w is None else dict(zip(("ln_usd", "distance_bps", "price_toward_it"), w.tolist()))
        return out
    rec = {"all": one(np.ones(len(x), bool)), "by_year": by_year(t, one)}
    after = {}
    for h in g["after_min"]:
        move, day = ahead(m, b, side, h), m["t"][b] // DAY
        e, p = cause == EATEN, cause == PULLED
        after[f"{h}m"] = {"eaten": mean_by_day(day[e], move[e]), "pulled": mean_by_day(day[p], move[p]), "pulled_minus_eaten": gap_by_day(day[p], move[p], day[e], move[e])}
    rec["move_through_bps"] = after
    return rec


def vanished(t, book, cause, q, gap):
    """Minutes when one side lost more walls (``cause``: pulled or eaten) than in the ``q`` share of the minutes of the last 30 days:
    (rows, direction through the side that lost)."""
    bid, ask = book[f"{cause}_bid"], book[f"{cause}_ask"]
    x = np.fmax(bid, ask)
    lim = ps.past_quantile(t, x, q)
    with np.errstate(invalid="ignore"):
        rows = np.flatnonzero((x > lim) & (bid != ask))
    rows = apart(rows, gap)
    return rows, np.where(bid[rows] > ask[rows], -1, 1)


def apart(rows, gap):
    keep, last = [], -10 ** 12
    for r in rows.tolist():
        if r - last >= gap:
            keep.append(r)
            last = r
    return np.array(keep, "i8")


# ------------------------------------------------------------------ the cascade of forced closings

def _sum5(t, x):
    """Sum of the last five minutes; NaN over a hole or where the record is silent."""
    hole, s = whole_runs(t), np.r_[0.0, np.cumsum(np.nan_to_num(x))]
    known = np.r_[0, np.cumsum(np.isfinite(x))]
    i = np.arange(len(x))
    a = np.maximum(i - 4, 0)
    return np.where((i >= 4) & (known[i + 1] - known[a] == 5) & (hole[i] == hole[a]), s[i + 1] - s[a], np.nan)


def bursts(t, forced, q, gap):
    """Minutes that end a burst of forced closings: (rows, direction of the closing orders: longs sell, shorts buy)."""
    L, S = _sum5(t, forced["longs"]), _sum5(t, forced["shorts"])
    x = np.fmax(L, S)
    lim = ps.past_quantile(t, x, q)
    with np.errstate(invalid="ignore"):
        rows = np.flatnonzero((x > lim) & (x > 0) & (L != S))
    rows = apart(rows, gap)
    return rows, np.where(L[rows] > S[rows], -1, 1)


def children(c, rows):
    """Burst minutes (|z| > 2) in the six ten-minute windows after each row, and the branching ratio of them all."""
    z, got = np.abs(c["z"]), []
    for r in rows.tolist():
        seg = z[r + 1:r + 61]
        if len(seg) == 60 and np.isfinite(seg).all():
            got.append((seg.reshape(6, 10) > 2).sum(1))
    return float(lg.branching_ratio(np.array(got))) if len(got) >= 2 else None


def cascade_checks(m, c, forced, g, gap, seed=0):
    t, lp = m["t"], np.log(m["c"])
    rows, side = bursts(t, forced, g["q"], gap)
    hole, i = whole_runs(t), np.arange(len(t))
    back = np.maximum(i - 5, 0)
    move = np.where((i >= 5) & (hole[i] == hole[back]), (lp - lp[back]) / (c["sig"] * math.sqrt(5)), np.nan)
    along = move[rows] * side
    quiet = _sum5(t, forced["longs"]) + _sum5(t, forced["shorts"]) == 0
    rng, mine, other = np.random.default_rng(seed), [], []
    year = t.astype("datetime64[ms]").astype("datetime64[Y]").astype(int) + 1970
    edges = np.array(g["match_sigma"], "f8")
    with np.errstate(invalid="ignore"):
        cell, cell_all = np.digitize(along, edges), np.digitize(np.abs(move), edges)
        cell[~(along >= edges[0])], cell_all[~(np.abs(move) >= edges[0]) | ~quiet] = 0, 0
    for y in np.unique(year[rows]):
        for k in range(1, len(edges) + 1):
            a = np.flatnonzero((year[rows] == y) & (cell == k))
            b = np.flatnonzero((year == y) & (cell_all == k))
            if len(a) and len(b) >= len(a):
                mine.append(a)
                other.append(rng.choice(b, min(len(b), g["controls"] * len(a)), replace=False))
    rec = {"source": "Bitfinex, закрытия позиций BTC; не Bybit", "bursts": int(len(rows)), "longs_closed": int((side < 0).sum()), "shorts_closed": int((side > 0).sum()),
           "price_went_with_them": float(np.mean(along[np.isfinite(along)] > 0)) if np.isfinite(along).any() else None}
    if not mine:
        return rec
    a, b = np.concatenate(mine), np.concatenate(other)
    # several controls of one event differ in weight when a cell has few of them: each cell counts as its events do
    w = np.concatenate([np.full(len(o), len(k) / len(o)) for k, o in zip(mine, other)])
    pick = np.sort(rng.choice(b, len(b), p=w / w.sum()))
    sb = np.sign(move[pick]).astype("i8")
    rec["matched"] = int(len(a))
    rec["after"] = {}
    for h in g["after_min"]:
        x, y = ahead(m, rows[a], side[a], h), ahead(m, pick, sb, h)
        rec["after"][f"{h}m"] = {"bursts_bps": mean_by_day(t[rows[a]] // DAY, x), "same_move_without_bps": mean_by_day(t[pick] // DAY, y),
                                 "gap": gap_by_day(t[rows[a]] // DAY, x, t[pick] // DAY, y),
                                 "by_year": by_year(t[rows[a]], lambda k: mean_by_day(t[rows[a]][k] // DAY, x[k]))}
    rec["branching"] = {"bursts": children(c, rows[a]), "same_move_without": children(c, pick)}
    return rec


# ------------------------------------------------------------------ the part and the trades

def part(markets, cache, g):
    k, out = g["book_checks"], {}
    for sym, m in markets.items():
        c, rec = cache[sym], {}
        if c.get("book"):
            there = np.isfinite(c["book"]["mid"])
            rec["book_minutes_by_year"] = by_year(m["t"], lambda q: {"minutes": int(there[q].sum()), "with_depth_5bps": int(np.isfinite(c["book"]["bid_5"][q]).sum())})
            rec["accretion"] = accretion_checks(m, c, c["book"], k["accretion"])
            rec["evaporation"] = evaporation_checks(m, c, c["book"], k["evaporation"])
        else:
            rec["accretion"] = rec["evaporation"] = {"refused": "NO_BOOK_HISTORY"}
        rec["liquidations_bybit"] = {"refused": "NO_LIQUIDATION_HISTORY"}
        rec["cascade_bitfinex"] = (cascade_checks(m, c, c["forced"], k["cascade"], g["sphere"]["declust"]) if c.get("forced")
                                   else {"refused": "NO_LIQUIDATION_HISTORY"})
        out[sym] = rec
    return out


def past_share(x, q, least):
    """True where x is above the ``q`` quantile of the values before it (at least ``least`` of them)."""
    out, seen = np.zeros(len(x), bool), []
    for k, v in enumerate(x.tolist()):
        if v == v:
            if len(seen) >= least:
                out[k] = v > np.quantile(seen, q)
            seen.append(v)
    return out


def build(markets, cache, g, sim):
    """{hypothesis: {variant: {symbol: Trades}}} of ``book_hypotheses``; ``sim(m, rows, side, hold, level=)`` is the simulator."""
    h, out = g.get("book_hypotheses") or {}, {}
    gap = g["sphere"]["declust"]
    for sym, m in markets.items():
        c = cache[sym]
        if h and c.get("book"):
            rule = h["GRAVITY_ACCRETION"]
            (rows, side, level, _), _ = touches(c)
            first = np.r_[True, np.diff(rows) != 0][:len(rows)]
            rows, side, level = rows[first], side[first], level[first]
            for before in rule["grid"]["before_min"]:
                go = past_share(accretion(m["t"], c["book"], rows, side, before), rule["q"], rule["least_touches"])
                for hold in rule["grid"]["hold_min"]:
                    out.setdefault("GRAVITY_ACCRETION", {}).setdefault(f"d{before}/{hold}m", {})[sym] = sim(m, rows[go], -side[go], hold, level=level[go])
            rule = h["GRAVITY_EVAPORATION"]
            for cause in rule["grid"]["cause"]:
                rows, side = vanished(m["t"], c["book"], cause, rule["q"], gap)
                for hold in rule["grid"]["hold_min"]:
                    out.setdefault("GRAVITY_EVAPORATION", {}).setdefault(f"{cause}/{hold}m", {})[sym] = sim(m, rows, side, hold)
        if h and c.get("forced"):
            rule = h["GRAVITY_BITFINEX"]
            for q in rule["grid"]["q"]:
                rows, side = bursts(m["t"], c["forced"], q, gap)
                rows = rows + rule["late_min"]                        # another exchange is heard of a minute later
                k = rows < len(m["t"])
                for hold in rule["grid"]["hold_min"]:
                    out.setdefault("GRAVITY_BITFINEX", {}).setdefault(f"f{q}/{hold}m", {})[sym] = sim(m, rows[k], side[k], hold)
    return out
