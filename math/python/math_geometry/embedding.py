"""Delay embedding (Takens): lag by mutual information, dimension by FNN.

All functions take one finite series that already ends at the window end, so
they cannot see later data. Costs are bounded by the callers' limits.
"""
from __future__ import annotations

from math import exp, log, sqrt

from .errors import GeometryError

FNN_MAX_POINTS = 200
FNN_RTOL = 10.0
FNN_THRESHOLD = 0.10


def autocorrelation(x, max_lag):
    n = len(x)
    mean = sum(x) / n
    c = [v - mean for v in x]
    var = sum(v * v for v in c)
    if var <= 0.0:
        return [1.0] + [0.0] * max_lag
    return [1.0] + [sum(c[i] * c[i + k] for i in range(n - k)) / var for k in range(1, max_lag + 1)]


def _bin_index(x, bins):
    lo, hi = min(x), max(x)
    if hi <= lo:
        return [0] * len(x)
    scale = bins / (hi - lo)
    return [min(bins - 1, int((v - lo) * scale)) for v in x]


def mutual_information(x, max_lag, bins=None):
    """Average mutual information I(x_t; x_{t-k}) in nats for k = 0..max_lag
    (equal-width histogram over the window's own range)."""
    n = len(x)
    if bins is None:
        bins = max(4, min(16, int(sqrt(n / 2.0))))
    idx = _bin_index(x, bins)
    out = []
    for k in range(max_lag + 1):
        m = n - k
        joint = {}
        pa = [0] * bins
        pb = [0] * bins
        for i in range(m):
            a, b = idx[i + k], idx[i]
            joint[(a, b)] = joint.get((a, b), 0) + 1
            pa[a] += 1
            pb[b] += 1
        total = 0.0
        for (a, b), count in joint.items():
            total += count * log(count * m / (pa[a] * pb[b]))
        out.append(total / m)
    return out


def choose_lag(x, max_lag, rule="acf"):
    """(tau, method, ami, acf).

    ``rule="acf"`` (default): the first lag where the autocorrelation drops
    below 1/e (decorrelation time), else its first zero crossing.
    ``rule="ami"``: the first local minimum of the average mutual
    information. On short windows binned AMI is noisy (a pure sine of
    period 40 shows spurious minima at lags 2-4), which is why it is not the
    default; both curves are always returned. Without any such lag the
    result falls back to ``max_lag``.
    """
    ami = mutual_information(x, max_lag)
    acf = autocorrelation(x, max_lag)
    if rule == "ami":
        for k in range(2, max_lag):
            if ami[k] < ami[k - 1] and ami[k] <= ami[k + 1]:
                return k, "AMI_FIRST_MINIMUM", ami, acf
    for k in range(1, max_lag + 1):
        if acf[k] < exp(-1.0):
            return k, "ACF_BELOW_1_OVER_E", ami, acf
    for k in range(1, max_lag + 1):
        if acf[k] <= 0.0:
            return k, "ACF_ZERO_CROSSING", ami, acf
    return max_lag, "MAX_LAG_FALLBACK", ami, acf


def false_nearest_neighbours(x, tau, max_dim, theiler=None):
    """False-nearest-neighbour fractions for d = 1..max_dim (Kennel et al.
    distance-ratio criterion, R_tol = 10).

    Kennel's second (attractor-size) criterion is not used: on a few hundred
    points it marks most neighbours false in higher dimensions just because
    the cloud is sparse. Short noisy windows can still look low-dimensional;
    a low FNN dimension is not evidence of determinism.

    Uses the newest ``FNN_MAX_POINTS`` reference points that have every
    coordinate up to ``max_dim``; neighbours closer in time than the Theiler
    window are excluded. Returns ``(fractions, reference_points)``.
    """
    n = len(x)
    first = max_dim * tau
    idx = list(range(max(first, n - FNN_MAX_POINTS), n))
    m = len(idx)
    if m < 12:
        raise GeometryError("FNN_TOO_FEW_POINTS")
    theiler = tau if theiler is None else theiler
    dist2 = [[0.0] * m for _ in range(m)]
    fractions = []
    for d in range(1, max_dim + 1):
        shift = (d - 1) * tau
        coord = [x[i - shift] for i in idx]
        for a in range(m):
            ca = coord[a]
            row = dist2[a]
            for b in range(a + 1, m):
                diff = ca - coord[b]
                row[b] += diff * diff
        nxt = [x[i - d * tau] for i in idx]
        false = 0
        counted = 0
        for a in range(m):
            best, best_b = None, -1
            for b in range(m):
                if abs(idx[a] - idx[b]) <= theiler:
                    continue
                value = dist2[a][b] if a < b else dist2[b][a]
                if best is None or value < best:
                    best, best_b = value, b
            if best_b < 0:
                continue
            counted += 1
            gap = abs(nxt[a] - nxt[best_b])
            r = sqrt(best)
            if (r > 0 and gap / r > FNN_RTOL) or (r == 0 and gap > 0):
                false += 1
        fractions.append(false / counted if counted else 1.0)
    return fractions, m


def choose_dimension(fractions):
    for d, fraction in enumerate(fractions, start=1):
        if fraction <= FNN_THRESHOLD:
            return d, "FNN_BELOW_10_PERCENT"
    best = min(range(len(fractions)), key=lambda i: (fractions[i], i))
    return best + 1, "FNN_MINIMUM"


def delay_points(x, tau, dim):
    """Delay vectors (x_t, x_{t-tau}, ..., x_{t-(dim-1)tau}) for every t that
    has all coordinates, oldest first, with their series indices."""
    start = (dim - 1) * tau
    return ([[x[t - k * tau] for k in range(dim)] for t in range(start, len(x))],
            list(range(start, len(x))))
