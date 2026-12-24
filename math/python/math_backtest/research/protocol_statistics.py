"""Selection-aware statistics for the experiment protocol, in pure Python.

* Deflated Sharpe Ratio (Bailey & Lopez de Prado, 2014): the probability that
  the true Sharpe ratio exceeds the EXPECTED MAXIMUM Sharpe ratio of ``N``
  unskilled trials, given the sample length, skewness and kurtosis of the
  selected return series. Assumptions: returns are stationary and weakly
  dependent (the PSR variance formula is asymptotic, Mertens 2002); the
  trials are approximately independent with Sharpe ratios ~ Normal around 0
  with variance ``V`` (the expected-maximum formula); ``N`` counts EVERY
  configuration tried for the hypothesis family, failed ones included.
  Dependent trials make ``N`` conservative (too large).
* Hansen's SPA test (2005) and White's Reality Check (2000) with the
  Politis-Romano stationary bootstrap: is the best of the candidate set
  better than the benchmark once the search over the set is accounted for?
  Assumptions: the relative-performance series ``d_k,t = r_k,t - b_t`` are
  strictly stationary and alpha-mixing (block bootstrap), the candidate set is
  fixed before looking at the test data, and the sample is long relative to
  the mean block length. SPA is studentized (one bad candidate does not hide
  a good one); RC is not.

Sharpe ratios here are per observation (not annualized) unless stated.
"""
from __future__ import annotations

import math
import random
from statistics import NormalDist

EULER_GAMMA = 0.5772156649015329
_N = NormalDist()


def moments(xs):
    """(n, mean, sample std, skewness, kurtosis [non-excess, normal = 3])."""
    n = len(xs)
    if n == 0:
        return 0, 0.0, 0.0, 0.0, 3.0
    mean = math.fsum(xs) / n
    if n < 2:
        return n, mean, 0.0, 0.0, 3.0
    dev = [x - mean for x in xs]
    m2 = math.fsum(d * d for d in dev) / n
    std = math.sqrt(m2 * n / (n - 1))
    if m2 <= 0:
        return n, mean, 0.0, 0.0, 3.0
    m3 = math.fsum(d ** 3 for d in dev) / n
    m4 = math.fsum(d ** 4 for d in dev) / n
    return n, mean, std, m3 / m2 ** 1.5, m4 / m2 ** 2


def sharpe(xs):
    n, mean, std, _, _ = moments(xs)
    return mean / std if std > 0 else 0.0


def annualized_sharpe(xs, periods_per_year):
    return sharpe(xs) * math.sqrt(periods_per_year)


def probabilistic_sharpe(sr, sr0, n, skew, kurt):
    """PSR: P(true SR > sr0) for an observed per-period ``sr`` over ``n`` observations."""
    if n < 2:
        return 0.0
    denom = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom <= 0:
        denom = 1e-12
    return _N.cdf((sr - sr0) * math.sqrt(n - 1) / math.sqrt(denom))


def expected_max_sharpe(trials, sr_variance):
    """E[max SR] of ``trials`` unskilled trials with SR variance ``sr_variance``."""
    trials = int(trials)
    if trials <= 1 or sr_variance <= 0:
        return 0.0
    a = _N.inv_cdf(1.0 - 1.0 / trials)
    b = _N.inv_cdf(1.0 - 1.0 / (trials * math.e))
    return math.sqrt(sr_variance) * ((1.0 - EULER_GAMMA) * a + EULER_GAMMA * b)


def deflated_sharpe(returns, trials, sr_variance=None):
    """Deflated Sharpe Ratio of ``returns`` selected among ``trials`` configurations.

    ``sr_variance``: variance of the per-period Sharpe ratios across the
    trials. When unknown (a single measured trial) the asymptotic variance of
    the SR estimator, ``(1 + SR^2/2) / n``, is used and the result says so.
    """
    n, mean, std, skew, kurt = moments(list(returns))
    sr = mean / std if std > 0 else 0.0
    basis = "TRIAL_SHARPE_DISPERSION"
    if sr_variance is None or not math.isfinite(sr_variance) or sr_variance <= 0:
        sr_variance = (1.0 + sr * sr / 2.0) / max(n, 1)
        basis = "ASYMPTOTIC_ESTIMATOR_VARIANCE"
    sr0 = expected_max_sharpe(trials, sr_variance)
    dsr = probabilistic_sharpe(sr, sr0, n, skew, kurt)
    return {"sharpe": sr, "observations": n, "skewness": skew, "kurtosis": kurt, "trials": int(trials),
            "sr_variance": sr_variance, "sr_variance_basis": basis, "expected_max_sharpe": sr0,
            "deflated_sharpe_ratio": dsr, "psr_zero": probabilistic_sharpe(sr, 0.0, n, skew, kurt)}


def stationary_bootstrap_indices(n, mean_block, rng):
    """One Politis-Romano stationary bootstrap resample (circular), as indices."""
    return [s + i for s, length in stationary_bootstrap_segments(n, mean_block, rng) for i in range(length)]


def stationary_bootstrap_segments(n, mean_block, rng):
    """A stationary bootstrap resample of ``n`` positions as non-wrapping
    ``(start, length)`` segments: blocks start uniformly at random, continue
    with probability ``1 - 1/mean_block`` and wrap circularly (a wrap starts a
    new segment at 0). Segments allow O(1) prefix-sum block means."""
    p = 1.0 / max(1.0, float(mean_block))
    segments = []
    start = i = rng.randrange(n)
    length = 0
    for step in range(n):
        length += 1
        if step == n - 1:
            break
        if rng.random() < p:
            nxt = rng.randrange(n)
        else:
            nxt = (i + 1) % n
        if nxt != i + 1:
            segments.append((start, length))
            start, length = nxt, 0
        i = nxt
    segments.append((start, length))
    return segments


def spa_test(candidates, benchmark, *, bootstrap=500, mean_block=None, seed=0):
    """Hansen SPA (lower / consistent / upper p-values) and White RC.

    ``candidates``: list of return series (equal length ``n``); ``benchmark``:
    a series of length ``n``. Higher returns are better. H0: no candidate
    beats the benchmark in expectation.
    """
    k = len(candidates)
    n = len(benchmark)
    if k == 0 or n < 8 or any(len(c) != n for c in candidates):
        return {"candidates": k, "observations": n, "status": "INSUFFICIENT_DATA",
                "spa_p_value": 1.0, "spa_p_lower": 1.0, "spa_p_upper": 1.0, "rc_p_value": 1.0}
    block = float(mean_block) if mean_block else max(1.0, round(n ** (1.0 / 3.0)))
    d = [[c[t] - benchmark[t] for t in range(n)] for c in candidates]
    dbar = [math.fsum(x) / n for x in d]
    prefix = []
    for x in d:
        acc, p = 0.0, [0.0]
        for v in x:
            acc += v
            p.append(acc)
        prefix.append(p)
    rng = random.Random(seed)
    boots = [[0.0] * k for _ in range(bootstrap)]
    for b in range(bootstrap):
        segments = stationary_bootstrap_segments(n, block, rng)
        row = boots[b]
        for j in range(k):
            p = prefix[j]
            total = 0.0
            for s, length in segments:
                total += p[s + length] - p[s]
            row[j] = total / n
    var = [n * math.fsum((boots[b][j] - dbar[j]) ** 2 for b in range(bootstrap)) / bootstrap for j in range(k)]
    omega = [math.sqrt(v) if v > 0 else 1e-12 for v in var]
    sq = math.sqrt(n)
    t_spa = max(0.0, max(sq * dbar[j] / omega[j] for j in range(k)))
    t_rc = max(sq * dbar[j] for j in range(k))
    threshold = math.sqrt(2.0 * math.log(math.log(n))) if n > 15 else math.sqrt(2.0 * math.log(math.log(16)))
    g_lower = [max(x, 0.0) for x in dbar]
    g_cons = [dbar[j] if sq * dbar[j] / omega[j] >= -threshold else 0.0 for j in range(k)]
    g_upper = list(dbar)
    counts = {"lower": 0, "consistent": 0, "upper": 0, "rc": 0}
    for b in range(bootstrap):
        row = boots[b]
        for name, g in (("lower", g_lower), ("consistent", g_cons), ("upper", g_upper)):
            stat = max(0.0, max(sq * (row[j] - g[j]) / omega[j] for j in range(k)))
            if stat >= t_spa:
                counts[name] += 1
        if max(sq * (row[j] - dbar[j]) for j in range(k)) >= t_rc:
            counts["rc"] += 1
    best = max(range(k), key=lambda j: (dbar[j], -j))
    return {"candidates": k, "observations": n, "status": "OK", "bootstrap": bootstrap,
            "mean_block": block, "seed": seed, "statistic": t_spa, "rc_statistic": t_rc,
            "spa_p_value": counts["consistent"] / bootstrap, "spa_p_lower": counts["lower"] / bootstrap,
            "spa_p_upper": counts["upper"] / bootstrap, "rc_p_value": counts["rc"] / bootstrap,
            "best_candidate": best, "best_mean_excess": dbar[best]}


def risk_matched(series, target_vol_per_period):
    """Scale a return series to ``target_vol_per_period`` (ex post, comparison only)."""
    n, mean, std, _, _ = moments(series)
    if std <= 0:
        return [0.0] * len(series), 0.0
    k = target_vol_per_period / std
    return [x * k for x in series], k


def max_drawdown(returns):
    equity = peak = 1.0
    dd = 0.0
    for r in returns:
        equity *= 1.0 + r
        peak = max(peak, equity)
        if peak > 0:
            dd = max(dd, 1.0 - equity / peak)
    return dd
