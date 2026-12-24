"""Small pure-Python numerics shared by the research nodes (bounded inputs)."""
from __future__ import annotations

import math


def tail(xs, n):
    """The last ``n`` values, or None when fewer exist or one is missing."""
    if n <= 0 or len(xs) < n:
        return None
    out = xs[-n:]
    return None if any(v is None for v in out) else list(out)


def finite(value):
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def mean(xs):
    return math.fsum(xs) / len(xs)


def var(xs, ddof=0):
    if len(xs) <= ddof:
        return 0.0
    m = mean(xs)
    return math.fsum((v - m) ** 2 for v in xs) / (len(xs) - ddof)


def sd(xs, ddof=0):
    return math.sqrt(max(0.0, var(xs, ddof)))


def corr(a, b):
    if len(a) < 3 or len(a) != len(b):
        return None
    ma, mb = mean(a), mean(b)
    da = [v - ma for v in a]
    db = [v - mb for v in b]
    den = math.sqrt(math.fsum(v * v for v in da) * math.fsum(v * v for v in db))
    if not den > 1e-300:
        return 0.0
    return max(-1.0, min(1.0, math.fsum(x * y for x, y in zip(da, db)) / den))


def ols(x, y):
    """(intercept, slope, residuals, slope standard error) of y = a + b x."""
    n = len(x)
    mx, my = mean(x), mean(y)
    sxx = math.fsum((v - mx) ** 2 for v in x)
    if not sxx > 1e-300 or n < 3:
        return None
    b = math.fsum((u - mx) * (v - my) for u, v in zip(x, y)) / sxx
    a = my - b * mx
    res = [v - a - b * u for u, v in zip(x, y)]
    s2 = math.fsum(r * r for r in res) / max(1, n - 2)
    return a, b, res, math.sqrt(s2 / sxx)


def autocov(xs, max_lag):
    n = len(xs)
    m = mean(xs)
    c = [v - m for v in xs]
    return [math.fsum(c[i] * c[i + k] for i in range(n - k)) / n for k in range(max_lag + 1)]


def levinson(r, p):
    """Durbin-Levinson recursion. Returns (phi[1..p], pacf[1..p], innovation variance)
    or None when the autocovariance is degenerate."""
    if not r[0] > 1e-300:
        return None
    phi = []
    pacf = []
    v = r[0]
    for k in range(1, p + 1):
        acc = r[k] - math.fsum(phi[j] * r[k - 1 - j] for j in range(k - 1))
        if not v > 1e-300:
            return None
        a = acc / v
        a = max(-0.999999, min(0.999999, a))
        phi = [phi[j] - a * phi[k - 2 - j] for j in range(k - 1)] + [a]
        pacf.append(a)
        v *= (1 - a * a)
    return phi, pacf, v


def clip(v, lo, hi):
    return lo if v < lo else hi if v > hi else v
