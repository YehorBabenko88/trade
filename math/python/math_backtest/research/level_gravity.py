"""Levels as masses: does price fall onto heavy levels more often than a random walk would (research only).

Concepts of a black hole mapped onto quantities of one-minute bars (no order book):

* MASS ``m``: the share of the volume of the last ``days`` days traded in a price bin that is a local
  maximum of the volume profile (a high volume node, HVN), known from the start of the next UTC day;
  and a PROXY of liquidation clusters built from increases of open interest (``profile_levels``);
* DISTANCE ``r``: |log(level / price)| in units of the minute volatility times sqrt(K) (the move a random
  walk makes in K minutes);
* ATTRACTION: P(the level is reached within K minutes | r, m). For a martingale it depends on r only.
  The control is the MIRROR level at the same distance on the other side of the price at the same moment
  (same volatility, same r, no mass), and the reflection-principle value 2 (1 - Phi(r));
* LENSING: time to reach the level when it is reached, real against mirror;
* COLLAPSE (liquidation cascade): the move on in the crossing direction after a level is crossed.

Order book quantities (accretion of resting liquidity, evaporation of a density) are not in the cache.
"""
from __future__ import annotations

import math

import numpy as np

MIN = 60_000
DAY = 86_400_000
LEVERAGES = (10, 25, 50, 100)
LEVERAGE_PRIOR = (.3, .3, .25, .15)
MAINTENANCE = .005
HVN, LIQ = 0, 1


def profile_levels(t, price, v, close=None, oi=None, delta=None, days=7, bin_frac=.002, top=5):
    """(known_from_ms, price, mass, kind) of every level; a level of day d is built from minutes of the
    ``days`` days BEFORE d and is known from d's start. HVN: peaks of the volume profile of ``price``
    (the minute POC). LIQ (a PROXY, needs ``close``, ``oi`` and ``delta``): where positions opened while
    open interest grew would be liquidated: an increase dOI over 5 minutes at price P opened longs when the
    aggressive delta of those minutes was positive (liquidated near P (1 - 1/lev + mm)) and shorts when it
    was negative (P (1 + 1/lev - mm)), leverage lev in ``LEVERAGES`` with the weights ``LEVERAGE_PRIOR``."""
    t = np.asarray(t, "i8")
    p_all = np.asarray(close if close is not None else price, "f8")
    day = t // DAY
    first, last = int(day[0]), int(day[-1])
    bounds = np.searchsorted(day, np.arange(first, last + 2))
    out = []
    for d in range(first + days, last + 1):
        a, b = bounds[d - days - first], bounds[d - first]
        if b - a < days * 1440 // 2:
            continue
        p, w = np.asarray(price[a:b], "f8"), np.asarray(v[a:b], "f8")
        ok = np.isfinite(p) & np.isfinite(w) & (w > 0)
        if ok.sum() < 100:
            continue
        p, w = p[ok], w[ok]
        ref = float(np.median(p))
        step = ref * bin_frac
        k = np.floor((p - p.min()) / step).astype("i8")
        hist = np.bincount(k, w)
        total = hist.sum()
        peak = np.flatnonzero((hist > np.r_[0, hist[:-1]]) & (hist >= np.r_[hist[1:], 0]))
        peak = peak[np.argsort(-hist[peak])][:top]
        start = d * DAY
        for j in peak:
            out.append((start, p.min() + (j + .5) * step, hist[j] / total, HVN))
        if oi is not None:
            out += _liquidation_clusters(start, p_all[a:b], oi[a:b], delta[a:b], step, top)
    if not out:
        return np.zeros(0, "i8"), np.zeros(0), np.zeros(0), np.zeros(0, "i8")
    a = np.array(out, "f8")
    return a[:, 0].astype("i8"), a[:, 1], a[:, 2], a[:, 3].astype("i8")


def _liquidation_clusters(start, close, oi, delta, step, top):
    n = len(close) // 5 * 5
    if n < 10:
        return []
    c5 = close[:n].reshape(-1, 5)[:, -1]
    o5 = oi[:n].reshape(-1, 5)[:, -1]
    d5 = np.nansum(delta[:n].reshape(-1, 5), 1)
    grow = np.r_[0.0, np.diff(o5)]
    ok = np.isfinite(grow) & (grow > 0) & np.isfinite(c5) & (d5 != 0)
    if ok.sum() < 10:
        return []
    px, w, side = c5[ok], grow[ok], np.sign(d5[ok])
    prices, weights = [], []
    for lev, prior in zip(LEVERAGES, LEVERAGE_PRIOR):
        prices.append(px * (1 - side * (1 / lev - MAINTENANCE)))
        weights.append(w * prior)
    prices, weights = np.concatenate(prices), np.concatenate(weights)
    lo = prices.min()
    k = np.floor((prices - lo) / step).astype("i8")
    hist = np.bincount(k, weights)
    peak = np.flatnonzero((hist > np.r_[0, hist[:-1]]) & (hist >= np.r_[hist[1:], 0]))
    peak = peak[np.argsort(-hist[peak])][:top]
    return [(start, lo + (j + .5) * step, hist[j] / hist.sum(), LIQ) for j in peak]


def _first_cross(path, level, up):
    """Index of the first column where the path reaches the level (K if never)."""
    hit = path >= level[:, None] if up else path <= level[:, None]
    any_ = hit.any(1)
    return np.where(any_, hit.argmax(1), path.shape[1])


def samples(t, o, h, l, c, scale, levels, K=60, step=60, max_r=4.0, momentum=5, follow=30):
    """One row per (sample minute, level within ``max_r``): samples every ``step`` minutes at minute closes,
    levels known before the sample. Columns: row, r, mass, kind, side (+1 level above), hit, hit_mirror,
    when, when_mirror (minutes to reach; K+1 when not), toward (return of the last ``momentum`` minutes toward
    the level, in units of the volatility of that many minutes), cont, cont_mirror (move on in the direction
    of the crossing ``follow`` minutes after reaching, in units of sqrt(follow) volatility)."""
    t = np.asarray(t, "i8")
    known, price, mass, kind = levels
    n = len(t)
    rows = np.arange(max(momentum, 1), n - K - follow - 1, step)
    contiguous = np.r_[0, np.cumsum(np.diff(t) != MIN)]
    rows = rows[(contiguous[rows + K + follow] == contiguous[rows - momentum]) & np.isfinite(scale[rows]) & (scale[rows] > 0)]
    order = np.argsort(known, kind="stable")
    known, price, mass, kind = known[order], price[order], mass[order], kind[order]
    cols = {k: [] for k in ("row", "r", "mass", "kind", "side", "hit", "hit_mirror", "when", "when_mirror", "toward", "cont", "cont_mirror", "level")}
    off = np.arange(1, K + 1)
    for i in rows:
        p = c[i]
        sig = scale[i] * math.sqrt(K)
        # levels of the latest day known at this minute
        k = np.searchsorted(known, t[i], side="right")
        if not k:
            continue
        lo = np.searchsorted(known, known[k - 1])
        L, M_, Kd = price[lo:k], mass[lo:k], kind[lo:k]
        r = np.abs(np.log(L / p)) / sig
        sel = (r <= max_r) & (r > 0)
        if not sel.any():
            continue
        L, M_, Kd, r = L[sel], M_[sel], Kd[sel], r[sel]
        mirror = p * p / L
        side = np.where(L > p, 1, -1)
        H, Lo = h[i + off], l[i + off]
        w_up = _first_cross(np.broadcast_to(H, (len(L), K)), np.where(side > 0, L, np.inf), True)
        w_dn = _first_cross(np.broadcast_to(Lo, (len(L), K)), np.where(side < 0, L, -np.inf), False)
        when = np.where(side > 0, w_up, w_dn)
        m_up = _first_cross(np.broadcast_to(H, (len(L), K)), np.where(side < 0, mirror, np.inf), True)
        m_dn = _first_cross(np.broadcast_to(Lo, (len(L), K)), np.where(side > 0, mirror, -np.inf), False)
        when_m = np.where(side > 0, m_dn, m_up)
        mom = math.log(p / c[i - momentum]) / (scale[i] * math.sqrt(momentum))
        fs = scale[i] * math.sqrt(follow)

        def cont(w, lev, s):
            j = i + 1 + np.minimum(w, K - 1) + follow
            return np.where(w < K, s * np.log(c[j] / lev) / fs, np.nan)
        cols["row"].append(np.full(len(L), i))
        cols["r"].append(r)
        cols["mass"].append(M_)
        cols["kind"].append(Kd)
        cols["side"].append(side)
        cols["hit"].append(when < K)
        cols["hit_mirror"].append(when_m < K)
        cols["when"].append(np.where(when < K, when + 1, K + 1))
        cols["when_mirror"].append(np.where(when_m < K, when_m + 1, K + 1))
        cols["toward"].append(side * mom)
        cols["cont"].append(cont(when, L, side))
        cols["cont_mirror"].append(cont(when_m, mirror, -side))
        cols["level"].append(L)
    if not cols["row"]:
        return {k: np.zeros(0) for k in cols}
    return {k: np.concatenate(v) for k, v in cols.items()}


def random_walk_hit(r):
    """Reflection principle: P(max of a driftless Brownian path over the horizon >= r sigma)."""
    r = np.asarray(r, "f8")
    return np.vectorize(lambda x: math.erfc(x / math.sqrt(2)))(r) if r.size else r


def power_law(r, excess):
    """Least squares fit of log(excess) = log A - alpha log r on the positive points: (A, alpha)."""
    r, e = np.asarray(r, "f8"), np.asarray(excess, "f8")
    ok = (e > 0) & (r > 0) & np.isfinite(e)
    if ok.sum() < 3:
        return math.nan, math.nan
    b, a = np.polyfit(np.log(r[ok]), np.log(e[ok]), 1)
    return float(math.exp(a)), float(-b)


def kyle_lambda(r, signed_volume, mask):
    """Price impact: least squares slope of the minute return on the signed volume over the minutes of ``mask``."""
    x, y = np.asarray(signed_volume, "f8")[mask], np.asarray(r, "f8")[mask]
    ok = np.isfinite(x) & np.isfinite(y)
    x, y = x[ok], y[ok]
    if len(x) < 30 or x.var() == 0:
        return math.nan
    return float(((x - x.mean()) * (y - y.mean())).sum() / ((x - x.mean()) ** 2).sum())


def branching_ratio(counts):
    """Branching ratio of a self-exciting process from counts of events in equal windows (rows: episodes,
    columns: windows): n = 1 - sqrt(mean / variance) (Hardiman and Bouchaud), 0 when not over-dispersed."""
    c = np.asarray(counts, "f8").ravel()
    c = c[np.isfinite(c)]
    if len(c) < 10 or c.mean() <= 0:
        return math.nan
    v = c.var()
    return float(max(0.0, 1 - math.sqrt(c.mean() / v))) if v > 0 else 0.0
