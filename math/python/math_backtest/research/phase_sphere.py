"""The market as a cloud of points on a sphere, its explosions and the mirror of time (research only).

Notation of docs/PHASE-SPHERE.md (appendix "Математическая спецификация"). Every value at minute t uses
minutes up to t only; p = ln price; r_t = p_t - p_{t-1}.

* sigma_t: EWMA of r^2 with a half-life of 60 min; z_t = r_t / sigma_{t-1};
* state x_t = (R1, R5, R15, R60, delta5, v): R_h = (p_t - p_{t-h}) / (sigma_{t-1} sqrt h), delta5 =
  sum(buy - sell) / sum(buy + sell) over 5 min, v a robust z of the 5 min volume against the 7 days before
  (median, 1.4826 MAD);
* whitening y = S^{-1/2}(x - mu) with mu, S (Ledoit-Wolf shrunk) of the 30 days before, recomputed once a
  UTC day; radius rho = |y| (Mahalanobis), u = F(rho^2) the empirical law of the 30 days before (heavy
  tails: no chi^2 table), direction e = y / rho on S^5;
* cloud of the last W minutes: resultant R = |mean e|, von Mises-Fisher kappa (Banerjee), energy
  E = EWMA(rho^2), radial velocity d ln E;
* compression: E below its past ``q_lo`` quantile for at least ``hold`` minutes in a row; EXPLOSION: the
  first minute after a compression with u > ``q_hi``; side sign(R5); directedness kappa of the last 5
  minutes; explosions closer than ``declust`` minutes are one (runs declustering).

The mirrors of a return series: T (r_{n+1-t}), P (-r_t), M = P∘T. Reading a price chart backwards in time
is exactly M on the returns, so "prices returned by the reverse dynamics" is M, and "a flare is the
rupture of the opposite flare" is M-invariance: (r_1..r_k) =_d (-r_k..-r_1).

Third cross moments separate the symmetries: gamma(k) = E[z_{t-k} z_t^2] (leverage), gamma'(k) =
E[z_{t-k}^2 z_t]; P: both 0; T: gamma = gamma' (TR = gamma' - gamma = 0); M: gamma = -gamma'
(S = gamma + gamma' = 0). A Gaussian stationary process is always T-reversible.
Only numpy here; numba is used when installed.
"""
from __future__ import annotations

import math
from itertools import combinations
from statistics import NormalDist

import numpy as np

try:  # the same functions run without it, slower
    from numba import njit
except ImportError:  # pragma: no cover
    def njit(*args, **kw):
        return args[0] if args and callable(args[0]) else (lambda f: f)

MIN = 60_000
DAY = 86_400_000
LAGS = (1, 5, 15, 60)
NAMES = ("R1", "R5", "R15", "R60", "delta5", "v")
RETURN_AXES = 5                       # the first five coordinates flip sign under P
HALF_LIFE = 60
WHITEN_DAYS = 30
VOLUME_DAYS = 7
CLOUD = 15
SPARK = 5
GAMMA_LAGS = (1, 2, 5, 15, 60, 240)


# ------------------------------------------------------------------ small causal helpers

def _prefix(x):
    ok = np.isfinite(x)
    return np.r_[0.0, np.cumsum(np.where(ok, x, 0.0))], np.r_[0, np.cumsum(ok)]


def last_sum(x, k):
    """Sum of ``x`` at rows [i-k+1, i]; NaN when any is missing or i < k-1."""
    x = np.asarray(x, "f8")
    s, c = _prefix(x)
    i = np.arange(1, len(x) + 1)
    lo = np.maximum(i - k, 0)
    return np.where(c[i] - c[lo] == k, s[i] - s[lo], np.nan)


def last_mean(x, k):
    return last_sum(x, k) / k


def unbroken(t, k):
    """Whether rows [i-k+1, i] are consecutive minutes (k rows, k-1 steps)."""
    step = np.r_[1, (np.diff(np.asarray(t, "i8")) != MIN).astype("i8")]   # step[j]: hole between j-1 and j
    s = np.r_[0, np.cumsum(step)]
    i = np.arange(len(t))
    lo = i - k + 1
    return (lo >= 0) & (s[i + 1] - s[np.maximum(lo, 0) + 1] == 0)


@njit(cache=True)
def _ewma(x, lam):
    out = np.empty(len(x))
    m, w = 0.0, 0.0
    for i in range(len(x)):
        v = x[i]
        if v == v:
            m = lam * m + (1 - lam) * v
            w = lam * w + (1 - lam)
        out[i] = m / w if w > 0 else np.nan
    return out


def ewma(x, half_life=HALF_LIFE):
    """EWMA of ``x`` up to and including each row (missing values are skipped)."""
    return _ewma(np.asarray(x, "f8"), 0.5 ** (1 / half_life))


def returns(t, c):
    """One-minute log returns; NaN across a hole in the minutes."""
    r = np.r_[np.nan, np.diff(np.log(np.asarray(c, "f8")))]
    r[1:][np.diff(np.asarray(t, "i8")) != MIN] = np.nan
    return r


def sigma_before(r, half_life=HALF_LIFE, warm=240):
    """sigma_{t-1}: the EWMA volatility known BEFORE minute t (NaN for the first ``warm`` minutes)."""
    s = np.sqrt(ewma(r * r, half_life))
    out = np.r_[np.nan, s[:-1]]
    out[:warm] = np.nan
    return out


def daily_blocks(t):
    """First row of each UTC day."""
    day = np.asarray(t, "i8") // DAY
    return np.r_[0, np.flatnonzero(np.diff(day)) + 1]


# ------------------------------------------------------------------ the state and the sphere

def state(t, c, buy, sell, v):
    """(X (n, 6), z, sigma_{t-1}): the state known at the close of minute t."""
    t, c = np.asarray(t, "i8"), np.asarray(c, "f8")
    r = returns(t, c)
    sig = sigma_before(r)
    lp = np.log(c)
    X = np.full((len(c), 6), np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        for j, h in enumerate(LAGS):
            R = np.full(len(c), np.nan)
            R[h:] = lp[h:] - lp[:-h]
            R[~unbroken(t, h + 1)] = np.nan
            X[:, j] = R / (sig * math.sqrt(h))
        b, s = np.asarray(buy, "f8"), np.asarray(sell, "f8")
        tot = last_sum(b + s, 5)
        X[:, 4] = np.where(tot > 0, last_sum(b - s, 5) / tot, np.nan)
        X[:, 5] = robust_z(t, np.log(np.maximum(last_sum(v, 5), 1e-12)))
        z = r / sig
    return X, z, sig


def robust_z(t, x, days=VOLUME_DAYS):
    """(x - median) / (1.4826 MAD) of the ``days`` days before the minute's UTC day."""
    starts = daily_blocks(t)
    out = np.full(len(x), np.nan)
    for k, a in enumerate(starts):
        b = starts[k + 1] if k + 1 < len(starts) else len(x)
        ref = x[starts[max(0, k - days)]:a]
        ref = ref[np.isfinite(ref)]
        if k < days or len(ref) < days * 360:
            continue
        med = np.median(ref)
        mad = 1.4826 * np.median(np.abs(ref - med))
        if mad > 0:
            out[a:b] = (x[a:b] - med) / mad
    return out


def ledoit_wolf(X):
    """Ledoit-Wolf shrinkage of the covariance towards a scaled identity: (mean, covariance)."""
    mu = X.mean(0)
    Y = X - mu
    n, d = Y.shape
    S = Y.T @ Y / n
    m = np.trace(S) / d
    d2 = ((S - m * np.eye(d)) ** 2).sum()
    Z = Y[:: max(1, n // 4000)]
    b2 = ((np.einsum("ni,nj->nij", Z, Z) - S) ** 2).sum((1, 2)).mean() / n
    b2 = min(b2, d2)
    shrink = b2 / d2 if d2 > 0 else 1.0
    return mu, shrink * m * np.eye(d) + (1 - shrink) * S


def sphere(t, X, days=WHITEN_DAYS, least_days=7):
    """{rho, u, e (n, d)}: whitening and the law of rho^2 from the ``days`` days before each UTC day."""
    starts = daily_blocks(t)
    n, d = X.shape
    rho = np.full(n, np.nan)
    u = np.full(n, np.nan)
    E = np.full((n, d), np.nan)
    ok = np.isfinite(X).all(1)
    for k, a in enumerate(starts):
        b = starts[k + 1] if k + 1 < len(starts) else n
        lo = starts[max(0, k - days)]
        ref = X[lo:a][ok[lo:a]]
        if k < least_days or len(ref) < least_days * 1000:
            continue
        mu, C = ledoit_wolf(ref)
        w, V = np.linalg.eigh(C)
        W = V @ np.diag(1 / np.sqrt(np.maximum(w, 1e-12))) @ V.T
        y_ref = (ref - mu) @ W
        law = np.sort((y_ref * y_ref).sum(1))
        y = (X[a:b] - mu) @ W
        q = (y * y).sum(1)
        rho[a:b] = np.sqrt(q)
        u[a:b] = np.where(np.isfinite(q), np.searchsorted(law, q, side="right") / len(law), np.nan)
        with np.errstate(invalid="ignore", divide="ignore"):
            E[a:b] = y / np.sqrt(q)[:, None]
    return {"rho": rho, "u": u, "e": E}


def kappa(R, d=6):
    """Banerjee's approximation of the von Mises-Fisher concentration."""
    with np.errstate(invalid="ignore", divide="ignore"):
        return R * (d - R * R) / (1 - R * R)


def cloud(sp, X, window=CLOUD, spark=SPARK):
    """Measures of the cloud of the last ``window`` minutes, each known at the minute's close."""
    e = sp["e"]
    d = e.shape[1]
    mv = np.column_stack([last_mean(e[:, j], window) for j in range(d)])
    sv = np.column_stack([last_mean(e[:, j], spark) for j in range(d)])
    R = np.sqrt((mv * mv).sum(1))
    Rs = np.sqrt((sv * sv).sum(1))
    E = ewma(sp["rho"] ** 2, 15)
    with np.errstate(invalid="ignore", divide="ignore"):
        vel = np.r_[np.nan, np.diff(np.log(E))]
    return {"u": sp["u"], "rho": sp["rho"], "resultant": R, "kappa": kappa(R, d), "spark_kappa": kappa(Rs, d),
            "energy": E, "radial_velocity": vel, "side": np.sign(np.nan_to_num(X[:, 1]))}


def past_quantile(t, x, q, days=WHITEN_DAYS, least_days=7):
    """The ``q`` quantile of ``x`` over the ``days`` days before each minute's UTC day."""
    starts = daily_blocks(t)
    out = np.full(len(x), np.nan)
    for k, a in enumerate(starts):
        b = starts[k + 1] if k + 1 < len(starts) else len(x)
        ref = x[starts[max(0, k - days)]:a]
        ref = ref[np.isfinite(ref)]
        if k >= least_days and len(ref) > 1000:
            out[a:b] = np.quantile(ref, q)
    return out


@njit(cache=True)
def _explode(low, u, hold, q_hi, declust):
    out = np.empty(len(u), np.int64)
    k, run, armed, last = 0, 0, False, -10 ** 12
    for i in range(len(u)):
        run = run + 1 if low[i] else 0
        if run >= hold:
            armed = True
        if armed and u[i] == u[i] and u[i] > q_hi:
            if i - last >= declust:
                out[k] = i
                k += 1
            last = i
            armed = False
    return out[:k]


def explosions(t, cl, q_lo=.2, q_hi=.995, hold=30, declust=60, limit=None):
    """(rows, side, spark kappa): the first minute after a compression (energy below its past ``q_lo``
    quantile for ``hold`` minutes in a row) with u above ``q_hi``; explosions closer than ``declust`` minutes
    to the previous one are one run. Known at the row's close; the order fills at the next open."""
    E = cl["energy"]
    lim = limit if limit is not None else past_quantile(t, E, q_lo)
    with np.errstate(invalid="ignore"):
        low = E < lim
    rows = _explode(low, np.asarray(cl["u"], "f8"), hold, q_hi, declust)
    side = cl["side"][rows].astype("i8")
    keep = side != 0
    return rows[keep], side[keep], cl["spark_kappa"][rows[keep]]


def effective_count(rows, horizon=240):
    """Events whose following ``horizon`` minutes do not overlap the previous kept one."""
    n, last = 0, -10 ** 12
    for r in rows:
        if r - last >= horizon:
            n += 1
            last = r
    return n


# ------------------------------------------------------------------ mirrors and paths

def mirror(r):
    """M(r)_j = -r_{K+1-j} along the last axis: reverse time, flip the sign. M(M(r)) = r."""
    return -np.asarray(r)[..., ::-1]


def mirror_t(r):
    return np.asarray(r)[..., ::-1]


def mirror_p(r):
    return -np.asarray(r)


def paths(p, sig, rows, k, gap=0):
    """(P, Q): P(h) = (p_{tau+h} - p_tau) / sigma_tau and Q(h) = (p_{tau-g-h} - p_{tau-g}) / sigma_tau,
    h = 1..k, with sigma_tau the one-minute volatility known at tau and g = ``gap``.

    An explosion is seen at the END of its burst; under M the end of a burst becomes its start, so with
    g = the length of the burst Q starts where the opposite burst began (g = 0: the formula of the
    specification, which puts the opposite burst itself at the start of the forecast)."""
    p = np.asarray(p, "f8")
    n = len(p)
    h = np.arange(1, k + 1)
    out = []
    for sgn, base in ((1, rows), (-1, rows - gap)):
        j = base[:, None] + sgn * h[None, :]
        ok = (j >= 0) & (j < n)
        w = np.full(j.shape, np.nan)
        w[ok] = p[j[ok]]
        b = np.where((base >= 0) & (base < n), p[np.clip(base, 0, n - 1)], np.nan)
        out.append((w - b[:, None]) / sig[rows][:, None])
    return out[0], out[1]


def predictors(rows, side, P, Q, k, least=10):
    """Per event, four forecasts of P, each from events tau' with tau' + k < tau only: naive (mean P of
    the same side), p_mirror (-mean P of the other side), m_mirror (mean Q of the other side: the path
    before the opposite explosion read backwards), zero. Also the counts (same, other) used."""
    nT = len(rows)
    out = {name: np.full((nT, k), np.nan) for name in ("naive", "p_mirror", "m_mirror")}
    out["zero"] = np.zeros((nT, k))
    used = np.zeros((nT, 2), "i8")
    fp, fq = np.isfinite(P).all(1), np.isfinite(Q).all(1)
    for i in range(nT):
        past = rows + k < rows[i]
        same, other = past & (side == side[i]), past & (side == -side[i])
        used[i] = same.sum(), other.sum()
        if (same & fp).sum() >= least:
            out["naive"][i] = P[same & fp].mean(0)
        if (other & fp).sum() >= least:
            out["p_mirror"][i] = -P[other & fp].mean(0)
        if (other & fq).sum() >= least:
            out["m_mirror"][i] = Q[other & fq].mean(0)
    return out, used


def analogue(rows, side, Y, P, Q, k, bandwidth=1.0, augmented=True, least=10):
    """Lorenz analogues: the kernel-weighted mean, weights exp(-|y - y'|^2 / 2 h^2) of the states on the
    sphere, of the paths of past events (tau' + k < tau) of the same side; with ``augmented`` the library
    also holds the M-images of past events of the other side (state with returns and delta flipped, path
    Q). James-Stein shrinkage towards zero."""
    nT = len(rows)
    out = np.full((nT, k), np.nan)
    Yp = np.array(Y, "f8", copy=True)
    Yp[:, :RETURN_AXES] *= -1
    fy = np.isfinite(Y).all(1)
    fp, fq = np.isfinite(P).all(1) & fy, np.isfinite(Q).all(1) & fy
    for i in range(nT):
        if not fy[i]:
            continue
        past = rows + k < rows[i]
        a = past & (side == side[i]) & fp
        lib_y, lib_p = [Y[a]], [P[a]]
        if augmented:
            b = past & (side == -side[i]) & fq
            lib_y.append(Yp[b])
            lib_p.append(Q[b])
        ly, lp_ = np.concatenate(lib_y), np.concatenate(lib_p)
        if len(ly) < least:
            continue
        w = np.exp(-((ly - Y[i]) ** 2).sum(1) / (2 * bandwidth ** 2))
        if not w.sum() > 0:
            continue
        w = w / w.sum()
        mean = w @ lp_
        var = (w @ (lp_ - mean) ** 2) * (w * w).sum()
        norm = float((mean * mean).sum())
        out[i] = (max(0.0, 1 - float(var.sum()) / norm) if norm > 0 else 0.0) * mean
    return out


def losses(P, forecast):
    """Per event: mean squared error over the path and whether the sign at the end was right (NaN: none)."""
    ok = np.isfinite(P).all(1) & np.isfinite(forecast).all(1)
    se = np.full(len(P), np.nan)
    hit = np.full(len(P), np.nan)
    se[ok] = ((P[ok] - forecast[ok]) ** 2).mean(1)
    hit[ok] = (np.sign(P[ok, -1]) == np.sign(forecast[ok, -1])).astype("f8")
    return se, hit


def newey_west_var(x, lags=None):
    """Variance of the mean of ``x`` with a Bartlett HAC long-run variance."""
    x = np.asarray(x, "f8")
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 3:
        return math.nan
    lags = lags if lags is not None else int(4 * (n / 100) ** (2 / 9))
    d = x - x.mean()
    v = d @ d / n
    for l in range(1, min(lags, n - 1) + 1):
        v += 2 * (1 - l / (lags + 1)) * (d[l:] @ d[:-l]) / n
    return max(v, 1e-300) / n


def diebold_mariano(loss_a, loss_b, lags=None):
    """(DM, two-sided p, n) of E[loss_a - loss_b] = 0 with HAC variance; DM > 0: ``b`` is better."""
    a, b = np.asarray(loss_a, "f8"), np.asarray(loss_b, "f8")
    d = a - b
    d = d[np.isfinite(d)]
    if len(d) < 10:
        return math.nan, 1.0, len(d)
    s = d.mean() / math.sqrt(newey_west_var(d, lags))
    return float(s), math.erfc(abs(s) / math.sqrt(2)), len(d)


# ------------------------------------------------------------------ symmetry statistics

def gamma_series(z, k):
    """(a, b): summands of gamma(k) = E[z_{t-k} z_t^2] and gamma'(k) = E[z_{t-k}^2 z_t]."""
    z = np.asarray(z, "f8")
    lead, lag = z[k:], z[:-k]
    return lag * lead * lead, lag * lag * lead


def clip_z(z, limit=10.0):
    """Winsorised z: third moments of minute returns are otherwise ruled by a handful of minutes."""
    return np.clip(np.asarray(z, "f8"), -limit, limit)


def symmetry_summands(z, k):
    """{name: summand series} whose means are zero under the named symmetry:
    gamma, gamma_prime (P), TR = gamma' - gamma (T), S = gamma + gamma' (M)."""
    a, b = gamma_series(z, k)
    return {"gamma": a, "gamma_prime": b, "TR": b - a, "S": a + b}


def aggregate(r, scale):
    """Non-overlapping sums of ``scale`` one-minute returns (NaN if any is missing)."""
    r = np.asarray(r, "f8")
    n = len(r) // scale * scale
    return r[:n].reshape(-1, scale).sum(1)


def zumbach_summand(r, horizon=60):
    """Per pair of consecutive non-overlapping windows: cz_past fz_future - fz_past cz_future with
    cz = |sum of returns| and fz = root sum of squares, each standardised. Mean zero under T."""
    r = np.asarray(r, "f8")
    n = len(r) // horizon * horizon
    B = r[:n].reshape(-1, horizon)
    coarse_v = np.abs(B.sum(1))
    fine_v = np.sqrt((B * B).sum(1))
    with np.errstate(invalid="ignore"):
        cz = (coarse_v - np.nanmean(coarse_v)) / np.nanstd(coarse_v)
        fz = (fine_v - np.nanmean(fine_v)) / np.nanstd(fine_v)
    return cz[:-1] * fz[1:] - fz[:-1] * cz[1:]


def omori(absz, rows, span=120, baseline=None):
    """Offsets h = 1..span, mean excess |z| after and before the events over ``baseline`` (default: the
    mean |z|), and the power law exponents p_plus (after) and p_minus (before)."""
    absz = np.asarray(absz, "f8")
    base = np.nanmean(absz) if baseline is None else baseline
    h = np.arange(1, span + 1)
    n = len(absz)
    if not len(rows):
        return h, np.full(span, np.nan), np.full(span, np.nan), math.nan, math.nan
    ja, jb = rows[:, None] + h[None, :], rows[:, None] - h[None, :]
    after = np.where(ja < n, absz[np.minimum(ja, n - 1)], np.nan)
    before = np.where(jb >= 0, absz[np.maximum(jb, 0)], np.nan)
    with np.errstate(invalid="ignore"):
        a, b = np.nanmean(after, 0) - base, np.nanmean(before, 0) - base
    return h, a, b, power_slope(h, a), power_slope(h, b)


def power_slope(h, y):
    """-slope of log y on log h over the positive points (the exponent of y ~ h^-p)."""
    h, y = np.asarray(h, "f8"), np.asarray(y, "f8")
    ok = (y > 0) & np.isfinite(y)
    if ok.sum() < 5:
        return math.nan
    return float(-np.polyfit(np.log(h[ok]), np.log(y[ok]), 1)[0])


def energy_distance(A, B):
    def mean_dist(X, Y):
        return np.sqrt(((X[:, None, :] - Y[None, :, :]) ** 2).sum(2)).mean()
    return float(2 * mean_dist(A, B) - mean_dist(A, A) - mean_dist(B, B))


def block_energy(z, length=10, transform="M", size=400, runs=100, seed=0):
    """Energy distance between blocks (z_t..z_{t+L-1}) and the images of other blocks under ``transform``
    (M, T or P); null: the transform applied to a random half of the pooled blocks before splitting them
    (exchangeable when the law is invariant). Returns (distance, permutation p)."""
    z = np.asarray(z, "f8")
    rng = np.random.default_rng(seed)
    n = len(z) // length * length
    B = z[:n].reshape(-1, length)
    B = B[np.isfinite(B).all(1)]
    if len(B) < 2 * size:
        return math.nan, 1.0
    f = {"M": mirror, "T": mirror_t, "P": mirror_p}[transform]
    pick = B[rng.choice(len(B), 2 * size, replace=False)]
    d0 = energy_distance(pick[:size], f(pick[size:]))
    null = np.empty(runs)
    for k in range(runs):
        flip = rng.random(2 * size) < .5
        W = np.where(flip[:, None], f(pick), pick)
        null[k] = energy_distance(W[:size], W[size:])
    return d0, float((1 + (null >= d0).sum()) / (runs + 1))


# ------------------------------------------------------------------ resampling and tests

def politis_white(x, cap=5000):
    """Block length for the stationary bootstrap (Politis and White 2004, flat-top rule)."""
    x = np.asarray(x, "f8")
    x = x[np.isfinite(x)]
    x = x - x.mean() if len(x) else x
    n = len(x)
    if n < 50:
        return 1.0
    v = x @ x / n
    if v <= 0:
        return 1.0
    kn = max(5, int(math.log10(n)))
    mmax = min(int(math.ceil(math.sqrt(n))) + kn, n - 1, 2000)
    lim = 2 * math.sqrt(math.log10(n) / n)
    acf = np.array([x[k:] @ x[:-k] / n / v for k in range(1, mmax + 1)])
    m = len(acf) // 2
    for k in range(len(acf) - kn):
        if (np.abs(acf[k:k + kn]) < lim).all():
            m = k
            break
    M = max(1, 2 * m)
    ks = np.arange(1, min(M, len(acf)) + 1)
    s = ks / M
    w = np.where(s <= .5, 1.0, 2 * (1 - s))
    g = 2 * (w * ks * acf[:len(ks)] * v).sum()
    D = 2 * (v + 2 * (w * acf[:len(ks)] * v).sum()) ** 2
    if D <= 0 or g == 0:
        return 1.0
    return float(min(max((2 * g * g / D) ** (1 / 3) * n ** (1 / 3), 1.0), cap))


def stationary_bootstrap(x, runs=400, block=None, seed=0):
    """Means of Politis-Romano stationary bootstrap resamples (geometric blocks of mean length ``block``)."""
    x = np.asarray(x, "f8")
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 10:
        return np.full(runs, np.nan)
    block = block or politis_white(x)
    rng = np.random.default_rng(seed)
    cs = np.r_[0.0, np.cumsum(np.r_[x, x])]
    k = int(math.ceil(n / block * 1.5)) + 10
    out = np.empty(runs)
    for j in range(runs):
        L = rng.geometric(1 / block, k)
        s = rng.integers(0, n, k)
        c = np.cumsum(L)
        m = int(np.searchsorted(c, n)) + 1
        L, s = L[:m].copy(), s[:m]
        L[-1] -= c[m - 1] - n if c[m - 1] > n else 0
        L = np.minimum(L, n)
        out[j] = (cs[s + L] - cs[s]).sum() / L.sum()
    return out


def mean_test(x, runs=400, seed=0, block=None):
    """Mean, HAC standard error, two-sided HAC p, stationary bootstrap 95 % interval, n."""
    x = np.asarray(x, "f8")
    x = x[np.isfinite(x)]
    if len(x) < 10:
        return {"mean": math.nan, "se": math.nan, "p": 1.0, "ci": [math.nan, math.nan], "n": int(len(x))}
    se = math.sqrt(newey_west_var(x))
    boot = stationary_bootstrap(x, runs, block, seed)
    m = float(x.mean())
    return {"mean": m, "se": se, "p": math.erfc(abs(m) / se / math.sqrt(2)) if se > 0 else 1.0,
            "ci": [float(np.quantile(boot, .025)), float(np.quantile(boot, .975))], "n": int(len(x))}


def benjamini_yekutieli(p):
    """FDR-adjusted p-values valid under arbitrary dependence."""
    p = np.asarray(p, "f8")
    m = len(p)
    if not m:
        return p
    c = (1 / np.arange(1, m + 1)).sum()
    order = np.argsort(p)
    ranked = p[order] * m * c / np.arange(1, m + 1)
    out = np.empty(m)
    out[order] = np.minimum(np.minimum.accumulate(ranked[::-1])[::-1], 1)
    return out


# ------------------------------------------------------------------ symmetric null models

@njit(cache=True)
def _garch_h(r, omega, alpha, beta):
    out = np.empty(len(r))
    h = 0.0
    for x in r:
        h += x * x
    h /= len(r)
    for i in range(len(r)):
        out[i] = h
        h = omega + alpha * r[i] * r[i] + beta * h
    return out


def fit_garch(r):
    """GARCH(1,1) with variance targeting, Gaussian quasi likelihood on a grid; Student degrees of freedom
    from the kurtosis of the standardised residuals. Symmetric by construction."""
    r = np.asarray(r, "f8")
    r = r[np.isfinite(r)]
    var = float(r.var())
    best = (-np.inf, .05, .9)
    for alpha in (.02, .04, .06, .08, .12, .18, .25):
        for persist in (.8, .9, .95, .98, .99, .995, .999):
            beta = persist - alpha
            if beta <= 0:
                continue
            h = _garch_h(r, var * (1 - persist), alpha, beta)
            ll = float(-0.5 * (np.log(h) + r * r / h).sum())
            if ll > best[0]:
                best = (ll, alpha, beta)
    omega = var * (1 - best[1] - best[2])
    e = r / np.sqrt(_garch_h(r, omega, best[1], best[2]))
    kurt = float(((e - e.mean()) ** 4).mean() / e.var() ** 2)
    nu = 4 + 6 / (kurt - 3) if kurt > 3.05 else 60.0
    return {"omega": omega, "alpha": best[1], "beta": best[2], "nu": float(min(max(nu, 2.5), 60.0)), "var": var}


@njit(cache=True)
def _garch_path(eps, omega, alpha, beta, h0):
    out = np.empty(len(eps))
    h = h0
    for i in range(len(eps)):
        out[i] = math.sqrt(h) * eps[i]
        h = omega + alpha * out[i] * out[i] + beta * h
    return out


def garch_surrogate(fit, n, seed=0):
    rng = np.random.default_rng(seed)
    nu = fit["nu"]
    eps = rng.standard_t(nu, n) * math.sqrt((nu - 2) / nu) if nu > 2 else rng.standard_normal(n)
    return _garch_path(eps, fit["omega"], fit["alpha"], fit["beta"], fit["var"])


def block_flip(r, block=60, seed=0, reverse=False):
    """Shuffled blocks of ``block`` minutes, each sign flipped with probability 1/2 (P-symmetric in law,
    volatility clusters inside blocks kept); with ``reverse`` each is also reversed in time with
    probability 1/2 (then T- and M-symmetric in law as well)."""
    r = np.asarray(r, "f8")
    rng = np.random.default_rng(seed)
    n = len(r) // block * block
    B = r[:n].reshape(-1, block).copy()
    if reverse:
        rev = rng.random(len(B)) < .5
        B[rev] = B[rev, ::-1]
    B *= np.where(rng.random(len(B)) < .5, -1.0, 1.0)[:, None]
    return B[rng.permutation(len(B))].ravel()


def iaaft(r, iterations=20, seed=0):
    """Iterated amplitude adjusted Fourier surrogate: same spectrum and marginal, random phases."""
    x = np.asarray(r, "f8")
    x = np.where(np.isfinite(x), x, 0.0)
    rng = np.random.default_rng(seed)
    amp = np.abs(np.fft.rfft(x))
    sorted_x = np.sort(x)
    y = rng.permutation(x)
    for _ in range(iterations):
        f = np.fft.rfft(y)
        y = np.fft.irfft(amp * np.exp(1j * np.angle(f)), len(x))
        y = sorted_x[np.argsort(np.argsort(y))]
    return y


# ------------------------------------------------------------------ whole-market transforms

def reverse_market(m):
    """The price chart read backwards: the same stamps, the reversed path (open and close swap). Its
    returns are M of the original ones (reversed in time AND of opposite sign)."""
    t = np.asarray(m["t"], "i8")
    out = {k: np.asarray(v)[::-1].copy() for k, v in m.items() if k != "t"}
    out["t"] = t[0] + (t[-1] - t[::-1])
    out["o"], out["c"] = out["c"].copy(), out["o"].copy()
    return out


def flip_market(m):
    """P: log prices change sign about the pivot K = sqrt(first open * last close) (p -> K^2 / p, the
    pivot is the same for the series and its reversal, so P, T and M are involutions); highs and lows swap,
    buyers and sellers swap, the funding a long pays changes sign."""
    k2 = float(m["o"][0]) * float(m["c"][-1])
    out = dict(m)
    for k in ("o", "c", "poc"):
        if k in m:
            out[k] = k2 / np.asarray(m[k], "f8")
    out["h"], out["l"] = k2 / np.asarray(m["l"], "f8"), k2 / np.asarray(m["h"], "f8")
    if "buy" in m and "sell" in m:
        out["buy"], out["sell"] = np.asarray(m["sell"]).copy(), np.asarray(m["buy"]).copy()
    if "funding" in m:
        out["funding"] = -np.asarray(m["funding"], "f8")
    return out


def mirror_market(m):
    """M on the returns of a market = its price chart read backwards (``reverse_market``)."""
    return reverse_market(m)


def time_market(m):
    """T on the returns of a market (reversed in time, same sign): the chart read backwards AND upside down."""
    return flip_market(reverse_market(m))


# ------------------------------------------------------------------ selection statistics

def pbo_cscv(R, blocks=8):
    """Probability of backtest overfitting by combinatorially symmetric cross validation (Bailey,
    Borwein, Lopez de Prado, Zhu). ``R``: (variants, days). Returns (pbo, combinations)."""
    R = np.asarray(R, "f8")
    k, n = R.shape
    if k < 2 or n < 2 * blocks:
        return math.nan, 0

    def sr(x):
        s = x.std(1)
        return np.where(s > 0, x.mean(1) / np.where(s > 0, s, 1), 0.0)
    edges = np.linspace(0, n, blocks + 1).astype(int)
    parts = [np.arange(edges[i], edges[i + 1]) for i in range(blocks)]
    below = total = 0
    for ins in combinations(range(blocks), blocks // 2):
        a = np.concatenate([parts[i] for i in ins])
        b = np.concatenate([parts[i] for i in range(blocks) if i not in ins])
        best = int(np.argmax(sr(R[:, a])))
        oos = sr(R[:, b])
        w = min(max((oos < oos[best]).sum() / (k - 1), 1e-6), 1 - 1e-6)
        below += math.log(w / (1 - w)) <= 0
        total += 1
    return below / total, total


def mde(s, n_eff, alpha=.05, power=.8):
    """Minimal detectable mean of a one-sided test: (z_{1-alpha} + z_power) s / sqrt(n_eff)."""
    if not n_eff or not (s > 0):
        return math.nan
    N = NormalDist()
    return (N.inv_cdf(1 - alpha) + N.inv_cdf(power)) * s / math.sqrt(n_eff)
