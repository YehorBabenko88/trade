"""Statistics of the strategy audit: intervals, regimes, selection and verdicts."""
from __future__ import annotations

import math
from statistics import NormalDist

import numpy as np

DAY = 86_400_000
_N = NormalDist()


def block_means(x, runs=2000, block=None, seed=0):
    """Means of circular block resamples of a time-ordered series."""
    x = np.asarray(x, "f8")
    n = len(x)
    block = block or max(1, round(n ** (1 / 3)))
    rng = np.random.default_rng(seed)
    p = np.r_[0.0, np.cumsum(np.r_[x, x[:block]])]
    whole, rest = divmod(n, block)
    out = np.empty(runs)
    for a in range(0, runs, 100):
        r = min(100, runs - a)
        s = rng.integers(0, n, (r, whole))
        total = (p[s + block] - p[s]).sum(1)
        if rest:
            e = rng.integers(0, n, r)
            total += p[e + rest] - p[e]
        out[a:a + r] = total / n
    return out


def interval(x, confidence=.95, **kw):
    if len(x) < 2:
        return (math.nan, math.nan)
    a = (1 - confidence) / 2
    lo, hi = np.quantile(block_means(x, **kw), (a, 1 - a))
    return float(lo), float(hi)


def day_blocks(day, x):
    """Sum and count of ``x`` per day (trades of a day are not independent)."""
    days, inv = np.unique(day, return_inverse=True)
    return np.bincount(inv, x), np.bincount(inv).astype("f8")


def ratio_interval(day, x, confidence=.95, runs=2000, block=5, seed=0):
    """Interval of the mean of ``x`` when whole runs of ``block`` active days are resampled."""
    total, count = day_blocks(day, x)
    n = len(total)
    if n < 10:
        return (math.nan, math.nan)
    rng = np.random.default_rng(seed)
    pt, pc = (np.r_[0.0, np.cumsum(np.r_[v, v[:block]])] for v in (total, count))
    k = math.ceil(n / block)
    out = np.empty(runs)
    for a in range(0, runs, 100):
        s = rng.integers(0, n, (min(100, runs - a), k))
        out[a:a + len(s)] = (pt[s + block] - pt[s]).sum(1) / (pc[s + block] - pc[s]).sum(1)
    a = (1 - confidence) / 2
    lo, hi = np.quantile(out, (a, 1 - a))
    return float(lo), float(hi)


def daily(t_exit, net, lo_ms, hi_ms):
    """Sum of net returns per calendar day of [lo, hi), zero on days without exits."""
    first, last = lo_ms // DAY, (hi_ms - 1) // DAY
    d = t_exit // DAY - first
    ok = (d >= 0) & (d <= last - first)
    return np.bincount(d[ok], net[ok], last - first + 1)


def sharpe(x):
    s = x.std(ddof=1) if len(x) > 1 else 0.0
    return float(x.mean() / s) if s > 0 else 0.0


def deflated_sharpe(x, trials, sr_variance=None):
    """``protocol_statistics.deflated_sharpe`` on an array (same formula)."""
    n, s = len(x), sharpe(x)
    if n < 3 or x.std() == 0:
        return 0.0
    z = (x - x.mean()) / x.std()
    skew, kurt = float((z ** 3).mean()), float((z ** 4).mean())
    v = sr_variance if sr_variance and sr_variance > 0 else (1 + s * s / 2) / n
    g = 0.5772156649015329
    sr0 = 0.0 if trials <= 1 else math.sqrt(v) * (
        (1 - g) * _N.inv_cdf(1 - 1 / trials) + g * _N.inv_cdf(1 - 1 / (trials * math.e)))
    return _N.cdf((s - sr0) * math.sqrt(n - 1) / math.sqrt(max(1 - skew * s + (kurt - 1) / 4 * s * s, 1e-12)))


def spa(candidates, runs=1000, block=None, seed=0):
    """Hansen's consistent SPA p-value of the best candidate against zero.

    ``candidates``: (k, days) net daily results of EVERY configuration tried."""
    d = np.asarray(candidates, "f8")
    k, n = d.shape
    block = block or max(1, round(n ** (1 / 3)))
    rng = np.random.default_rng(seed)
    mean = d.mean(1)
    p = np.concatenate([np.zeros((k, 1)), np.cumsum(np.concatenate([d, d[:, :block]], 1), 1)], 1)
    whole = math.ceil(n / block)
    boot = np.empty((runs, k))
    for r in range(runs):
        s = rng.integers(0, n, whole)
        boot[r] = (p[:, s + block] - p[:, s]).sum(1) / (whole * block)
    omega = np.sqrt(n * ((boot - mean) ** 2).mean(0))
    omega[omega <= 0] = 1e-12
    root = math.sqrt(n)
    stat = max(0.0, float((root * mean / omega).max()))
    keep = np.where(root * mean / omega >= -math.sqrt(2 * math.log(math.log(max(n, 16)))), mean, 0.0)
    return float((np.maximum((root * (boot - keep) / omega).max(1), 0) >= stat).mean())


def benjamini_hochberg(p):
    """Adjusted p-values (FDR)."""
    p = np.asarray(p, "f8")
    order = np.argsort(p)
    ranked = p[order] * len(p) / np.arange(1, len(p) + 1)
    out = np.empty(len(p))
    out[order] = np.minimum(np.minimum.accumulate(ranked[::-1])[::-1], 1)
    return out


def regimes(m):
    """Per minute: volatility (0 low, 1 middle, 2 high) and trend (-1, 0, 1), known at that minute's open.

    Volatility: the last 24 h's realised volatility of 5 min returns against its own
    terciles over the 180 days before. Trend: the 7 day return beyond half of
    what that volatility would give by chance."""
    t, o = m["t"], m["o"]
    grid = np.arange(t[0] // 300_000 + 1, t[-1] // 300_000 + 1) * 300_000
    px = o[np.minimum(np.searchsorted(t, grid), len(t) - 1)]
    r = np.diff(np.log(px), prepend=math.log(px[0]))
    day = 288
    total = np.cumsum(np.r_[0.0, r * r])
    i = np.arange(len(grid))
    rv = np.sqrt((total[i + 1] - total[np.maximum(i + 1 - day, 0)]) / day)
    vol = np.full(len(grid), 1)
    for a in range(0, len(grid), day):
        past = rv[max(0, a - 180 * day):a]
        if len(past) >= 30 * day:
            q1, q2 = np.quantile(past, (1 / 3, 2 / 3))
            vol[a:a + day] = (rv[a:a + day] > q1).astype(int) + (rv[a:a + day] > q2)
    week = np.log(px / px[np.maximum(i - 7 * day, 0)])
    trend = np.sign(week) * (np.abs(week) > .5 * rv * math.sqrt(7 * day))
    at = np.clip(np.searchsorted(grid, t, side="right") - 1, 0, None)
    return vol[at], trend[at].astype(int)


VERDICTS = ("прибыльна", "убыточна", "мало данных", "преимущество не доказано")


def verdict(trades, lo, hi, dsr=None, least=100):
    """``lo``/``hi``: interval of the mean net result; ``dsr`` corrects for the search."""
    if trades < least or not (math.isfinite(lo) and math.isfinite(hi)):
        return VERDICTS[2]
    if hi < 0:
        return VERDICTS[1]
    if lo > 0 and (dsr is None or dsr >= .95):
        return VERDICTS[0]
    return VERDICTS[3]
