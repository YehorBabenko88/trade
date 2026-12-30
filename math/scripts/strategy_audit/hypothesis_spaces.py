"""Mathematical spaces a piece of market history is translated into.

Input is always the same: a window of ``LENGTH`` bars (oldest first) with the columns of ``CHANNELS``, all without
units: moves in usual moves, volumes as logarithms of ratios, delta and book as shares. Each space reads the window as
ITS object and returns a few numbers that keep their meaning there:

RIEMANN    covariances as points of the curved space of positive definite matrices: how far, and in which direction
           (logarithmic map), the last quarter is from the whole window; the distance does not depend on units;
FISHER     normal laws as points of the hyperbolic half-plane: signed Fisher-Rao distance of the last quarter;
ROUGH      paths: Levy areas (second level of the signature), i.e. which of two flows goes first;
ALGEBRA    algebraic curves: the conic that fits (price, delta) best; distance of the last point from it along the
           price, how well any conic fits, its kind (discriminant);
TOPOLOGY   persistence of the valleys of the price path; winding of its delay embedding;
OPERATOR   the linear operator that moves the state one bar on (Koopman / dynamic modes): its forecast, largest
           eigenvalue and rotation;
INFORMATION  ordinal patterns: entropy, irreversibility in time; transfer of information between delta and price;
TRANSPORT  optimal transport between the distributions of the last quarter and before: cost, change of shape, tails;
MATRIX     spectrum of the correlation matrix: weight of the leading mode, price and delta in it;
FRACTAL    scaling of the path: Hurst exponent, width between the small and the large moves;
CURVE      the path in (price, delta, volume): straightness, turning, torsion;
SPHERE     directions of the state: the angle between the last quarter and before;
HAWKES     self-exciting events: clustering, more events up than down lately;
TAILS      the law of the moves: asymmetry, weight of the tails, the worst tenth against the best tenth;
SPECTRUM   sums over the additive characters of the cyclic group (Fourier): entropy of the spectrum, share of the slow
           half, where the strongest wave goes next;
ZEROS      the zeros of the path around its line: do neighbouring gaps repel each other like eigenvalues of a random
           matrix (mean ratio .53) or not at all (.39), and how many there are;
ZETA       the operator of transitions between falling, still and rising bars: traces of its first two powers (the numbers of
           closed walks of a dynamical zeta function) and whether rises or falls rather repeat;
MARKET     no geometry: means of the last eighth and of the window.
"""
from __future__ import annotations

import math

import numpy as np
from numba import njit

LENGTH, LATE = 96, 24
MOVE, RANGE, VOLUME, DELTA, SIZE, BOOK, DEPTH, EATEN, OI = range(9)
STREAMS = ("move", "range", "volume", "delta", "trade_size", "imbalance", "depth", "eaten", "oi")
TAPE = (MOVE, RANGE, VOLUME, DELTA)
# name -> (columns it needs, outputs)
SPACES = {
    "RIEMANN": (TAPE, ("distance", "expansion", "along_price", "price_delta")),
    "FISHER": ((MOVE, DELTA), ("price", "delta")),
    "ROUGH": ((MOVE, DELTA, VOLUME), ("price_delta", "price_volume", "delta_volume")),
    "ROUGH_OI": ((MOVE, DELTA, OI), ("price_oi", "delta_oi")),
    "ROUGH_BOOK": ((MOVE, BOOK, EATEN), ("price_book", "price_eaten")),
    "ALGEBRA": ((MOVE, DELTA), ("off_curve", "fits", "kind")),
    "TOPOLOGY": ((MOVE,), ("entropy", "main_valley", "winding")),
    "OPERATOR": (TAPE, ("forecast", "radius", "rotation")),
    "INFORMATION": ((MOVE, DELTA), ("entropy", "irreversible", "delta_leads")),
    "TRANSPORT": ((MOVE,), ("cost", "shape", "tails")),
    "MATRIX": ((MOVE, RANGE, VOLUME, DELTA, SIZE), ("leading", "price_delta")),
    "FRACTAL": ((MOVE,), ("hurst", "width")),
    "CURVE": ((MOVE, DELTA, VOLUME), ("straight", "turning", "torsion")),
    "SPHERE": ((MOVE, RANGE, VOLUME, DELTA, SIZE), ("angle",)),
    "HAWKES": ((MOVE,), ("branching", "up_down")),
    "TAILS": ((MOVE,), ("skewness", "kurtosis", "shortfall")),
    "SPECTRUM": ((MOVE,), ("entropy", "slow", "next")),
    "ZEROS": ((MOVE,), ("repulsion", "count")),
    "ZETA": ((MOVE,), ("stays", "returns", "up_repeats")),
}
MARKET = tuple((c, late) for c in range(9) for late in (True, False))
TINY = 1e-9


@njit(cache=True)
def covariance(x):
    n, k = x.shape
    mean = np.zeros(k)
    for i in range(n):
        mean += x[i]
    mean /= n
    out = np.zeros((k, k))
    for i in range(n):
        d = x[i] - mean
        for a in range(k):
            for b in range(k):
                out[a, b] += d[a] * d[b] / n
    return out


@njit(cache=True)
def tangent(a, b):
    """log of ``a`` seen from ``b``: the symmetric matrix log(b^-1/2 a b^-1/2). Its norm is the Riemannian distance."""
    w, v = np.linalg.eigh(b)
    root = (v / np.sqrt(np.maximum(w, TINY))) @ v.T
    m = root @ a @ root
    w, v = np.linalg.eigh((m + m.T) / 2)
    return (v * np.log(np.maximum(w, TINY))) @ v.T


@njit(cache=True)
def riemann(x, late):
    k = x.shape[1]
    ridge = np.eye(k) * 1e-3
    s = tangent(covariance(x[-late:]) + ridge, covariance(x) + ridge)
    return np.array([math.sqrt((s * s).sum()), np.trace(s), s[0, 0], s[0, k - 1]])


@njit(cache=True)
def fisher(a, b):
    """Fisher-Rao distance of the normal laws of two samples, with the sign of the difference of their means."""
    sa, sb = max(a.std(), 1e-3), max(b.std(), 1e-3)
    d = a.mean() - b.mean()
    return math.copysign(math.sqrt(2) * math.acosh(1 + (d * d / 2 + (sa - sb) ** 2) / (2 * sa * sb)), d)


@njit(cache=True)
def levy(dx, dy):
    """Levy area of the path with these steps, over the sizes of both: positive when x goes first."""
    x = y = area = xx = yy = 0.0
    for i in range(len(dx)):
        area += (x * dy[i] - y * dx[i]) / 2
        x += dx[i]
        y += dy[i]
        xx += dx[i] ** 2
        yy += dy[i] ** 2
    return area / math.sqrt(xx * yy) if xx * yy > TINY else 0.0


@njit(cache=True)
def standard(v):
    s = v.std()
    return (v - v.mean()) / s if s > TINY else v * 0.0


@njit(cache=True)
def conic(u, v):
    """Conic with the least algebraic error through the points: (signed distance of the last point along u, how badly
    it fits, discriminant). A conic and its negative give the same numbers."""
    n = len(u)
    rows = np.ones((n, 6))
    rows[:, 1], rows[:, 2], rows[:, 3], rows[:, 4], rows[:, 5] = u, v, u * u, u * v, v * v
    w, e = np.linalg.eigh(rows.T @ rows / n)
    c = e[:, 0]
    x, y = u[-1], v[-1]
    f = rows[-1] @ c
    fx, fy = c[1] + 2 * c[3] * x + c[4] * y, c[2] + c[4] * x + 2 * c[5] * y
    size = c[3] ** 2 + c[4] ** 2 + c[5] ** 2
    return np.array([f / (math.sqrt(fx * fx + fy * fy) + 1e-3) * np.sign(fx), math.log(max(w[0], 1e-12) / w.mean()),
                     (c[4] ** 2 - 4 * c[3] * c[5]) / max(size, 1e-12)])


@njit(cache=True)
def valleys(path):
    """Finite persistences (depths) of the valleys of a path: connected parts of {path <= height} that merge."""
    n = len(path)
    order = np.argsort(path)
    parent = np.full(n, -1)
    out = np.empty(n)
    count = 0
    for i in order:
        parent[i] = i
        for j in (i - 1, i + 1):
            if j < 0 or j >= n or parent[j] < 0:
                continue
            a, b = i, j
            while parent[a] != a:
                a = parent[a]
            while parent[b] != b:
                b = parent[b]
            if a == b:
                continue
            if path[a] > path[b]:                                # the younger (higher) valley ends here
                a, b = b, a
            if path[i] - path[b] > 0:
                out[count] = path[i] - path[b]
                count += 1
            parent[b] = a
    return out[:count]


@njit(cache=True)
def topology(path, lag=8):
    p = valleys(path)
    entropy, main = 0.0, 0.0
    if len(p) > 1 and p.sum() > 0:
        q = p / p.sum()
        entropy, main = -(q * np.log(q)).sum() / math.log(len(p)), q.max()
    n = len(path)
    line = path - (path[0] + (path[-1] - path[0]) * np.arange(n) / (n - 1))
    line = line - line.mean()
    turned = 0.0
    for i in range(lag, n - 1):
        a, b, c, d = line[i - lag], line[i], line[i + 1 - lag], line[i + 1]
        turned += math.atan2(a * d - b * c, a * c + b * d)
    return np.array([entropy, main, turned / (2 * math.pi)])


@njit(cache=True)
def operator(x):
    """Least squares operator of one step: its forecast of the first column, spectral radius, angle of the leading mode."""
    k = x.shape[1]
    z = np.empty(x.shape)
    for c in range(k):
        z[:, c] = standard(x[:, c])
    a, b = z[:-1].copy(), z[1:].copy()
    step = np.linalg.solve(a.T @ a + .05 * len(a) * np.eye(k), a.T @ b).T
    values = np.linalg.eigvals(step.astype(np.complex128))
    lead = values[np.argmax(np.abs(values))]
    return np.array([(step @ z[-1].copy())[0], np.abs(lead), abs(math.atan2(lead.imag, lead.real)) / math.pi])


@njit(cache=True)
def transfer(a, b):
    """Information the sign of ``a`` gives about the next sign of ``b`` beyond b's own last sign (nats)."""
    n = np.full((2, 2, 2), .5)                                   # [next b, b, a]
    for i in range(len(a) - 1):
        n[int(b[i + 1] > 0), int(b[i] > 0), int(a[i] > 0)] += 1
    p = n / n.sum()
    out = 0.0
    for y in range(2):
        for s in range(2):
            for x in range(2):
                out += p[y, s, x] * math.log(p[y, s, x] * p[:, s, :].sum() / (p[:, s, x].sum() * p[y, s, :].sum()))
    return out


@njit(cache=True)
def information(move, delta):
    counts = np.zeros(27)
    path = np.cumsum(move)
    for i in range(len(path) - 2):
        a, b, c = path[i], path[i + 1], path[i + 2]
        ra, rb, rc = int(a > b) + int(a > c), int(b >= a) + int(b > c), int(c >= a) + int(c >= b)
        counts[ra * 9 + rb * 3 + rc] += 1
    p = counts / counts.sum()
    entropy = 0.0
    for v in p:
        if v > 0:
            entropy -= v * math.log(v)
    backwards = (p[5] - p[21]) + (p[7] - p[15]) + (p[11] - p[19])  # ranks 012-210, 021-120, 102-201: a pattern less its reverse
    return np.array([entropy / math.log(6), backwards, transfer(delta, move) - transfer(move, delta)])


@njit(cache=True)
def transport(a, b):
    """Cost of moving the law of ``b`` into that of ``a``; the same after both are standardised; gain of the tails."""
    n, many = len(a), len(b) // len(a)
    x, y = np.sort(a), np.sort(b[:n * many])
    y = np.array([y[i * many:(i + 1) * many].mean() for i in range(n)])
    edge = max(1, n // 8)
    return np.array([np.abs(x - y).mean(), np.abs(standard(x) - standard(y)).mean(), (x - y)[:edge].mean() + (x - y)[-edge:].mean()])


@njit(cache=True)
def matrix(x):
    k = x.shape[1]
    c = covariance(x) + np.eye(k) * 1e-6
    d = np.sqrt(np.diag(c))
    w, v = np.linalg.eigh(c / np.outer(d, d))
    return np.array([w[-1] / k, v[0, -1] * v[3, -1] * k])


@njit(cache=True)
def fractal(path):
    size = np.zeros((2, 2))
    for j, q in enumerate((1.0, 4.0)):
        for i, lag in enumerate((1, 16)):
            size[j, i] = (np.abs(path[lag:] - path[:-lag]) ** q).mean() ** (1 / q)
    h = np.log(np.maximum(size[:, 1], TINY) / np.maximum(size[:, 0], TINY)) / math.log(16)
    return np.array([h[0], h[0] - h[1]])


@njit(cache=True)
def curve(x, step=4):
    """Steps of ``step`` bars, each axis over its own size."""
    n = len(x) // step
    e = np.empty((n, 3))
    for i in range(n):
        for c in range(3):
            e[i, c] = x[i * step:(i + 1) * step, c].sum()
    for c in range(3):
        e[:, c] /= math.sqrt((e[:, c] ** 2).mean()) + TINY
    long = np.sqrt((e ** 2).sum(1)) + TINY
    total = np.array([e[:, 0].sum(), e[:, 1].sum(), e[:, 2].sum()])
    turning = torsion = 0.0
    for i in range(n - 1):
        turning += math.acos(min(1.0, max(-1.0, (e[i] * e[i + 1]).sum() / (long[i] * long[i + 1]))))
        if i < n - 2:
            a, b, c = e[i], e[i + 1], e[i + 2]
            det = (a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0]) + a[2] * (b[0] * c[1] - b[1] * c[0]))
            torsion += det / (long[i] * long[i + 1] * long[i + 2])
    return np.array([math.copysign(math.sqrt((total ** 2).sum()) / long.sum(), total[0]), turning / (n - 1) / math.pi, torsion / (n - 2)])


@njit(cache=True)
def sphere(x, late):
    k = x.shape[1]
    a, b = np.zeros(k), np.zeros(k)
    for c in range(k):
        s = x[:, c].std() + TINY
        a[c], b[c] = x[-late:, c].mean() / s, x[:-late, c].mean() / s
    size = math.sqrt((a * a).sum() * (b * b).sum())
    return math.acos(min(1.0, max(-1.0, (a * b).sum() / size))) / math.pi if size > TINY else .5


@njit(cache=True)
def hawkes(move, block=8):
    """Branching ratio from the dispersion of the counts of large moves; excited intensity up less down."""
    n = len(move) // block
    counts = np.zeros(n)
    now = 0.0
    for i in range(len(move)):
        big = abs(move[i]) > 1.0
        now *= math.exp(-1 / block)
        if big:
            now += math.copysign(1.0, move[i])
            if i < n * block:
                counts[i // block] += 1
    mean = counts.mean()
    spread = counts.var() / mean if mean > 0 else 1.0
    return np.array([1 - 1 / math.sqrt(max(spread, 1.0)), now])


@njit(cache=True)
def tails(move):
    z, n = standard(move), max(1, len(move) // 10)
    y = np.sort(z)
    return np.array([(z ** 3).mean(), (z ** 4).mean() - 3 if move.std() > TINY else 0.0, y[:n].mean() + y[-n:].mean()])


@njit(cache=True)
def spectrum(move):
    z, n = standard(move), len(move)
    half = n // 2
    power = np.zeros(half)
    best, ahead = 0.0, 0.0
    for k in range(1, half + 1):
        a = b = 0.0
        for i in range(n):
            a += z[i] * math.cos(2 * math.pi * k * i / n)
            b += z[i] * math.sin(2 * math.pi * k * i / n)
        power[k - 1] = a * a + b * b
        if k < half and power[k - 1] > best:
            best = power[k - 1]
            ahead = 2 / n * a                                    # the wave has a whole number of periods: bar n is bar 0
    total = power.sum()
    if total < TINY:
        return np.array([1.0, .5, 0.0])
    q = power / total
    entropy = 0.0
    for v in q:
        if v > 0:
            entropy -= v * math.log(v)
    return np.array([entropy / math.log(half), q[:half // 2].sum(), ahead])


@njit(cache=True)
def zeros(path):
    n = len(path)
    line = path - (path[0] + (path[-1] - path[0]) * np.arange(n) / (n - 1))
    line = line - line.mean()
    at = np.empty(n)
    count = 0
    for i in range(n - 1):
        if line[i] * line[i + 1] < 0:
            at[count] = i + line[i] / (line[i] - line[i + 1])
            count += 1
    ratio, pairs = 0.0, 0
    for i in range(count - 2):
        a, b = at[i + 1] - at[i], at[i + 2] - at[i + 1]
        ratio += min(a, b) / max(a, b)
        pairs += 1
    return np.array([ratio / pairs if pairs else 2 * math.log(2) - 1, count / n])


@njit(cache=True)
def zeta(move):
    p = np.full((3, 3), .5)
    for i in range(len(move) - 1):
        a = int(move[i] > .5) - int(move[i] < -.5) + 1
        b = int(move[i + 1] > .5) - int(move[i + 1] < -.5) + 1
        p[a, b] += 1
    for a in range(3):
        p[a] /= p[a].sum()
    return np.array([np.trace(p), np.trace(p @ p), p[2, 2] - p[0, 0]])


def outputs():
    """[(space, output, columns it needs)] in the order of ``read``."""
    out = [(s, o, need) for s, (need, names) in SPACES.items() for o in names]
    return out + [("MARKET", f"{STREAMS[c]}_{'late' if late else 'whole'}", (c,)) for c, late in MARKET]


@njit(cache=True)
def _pick(x, columns):
    out = np.empty((len(x), len(columns)))
    for j, c in enumerate(columns):
        out[:, j] = x[:, c]
    return out


@njit(cache=True)
def read(x):
    """All numbers of one window (LENGTH, 9)."""
    late = LATE
    move, volume, delta = x[:, MOVE].copy(), x[:, VOLUME].copy(), x[:, DELTA].copy()
    volume_, book = volume - volume.mean(), x[:, BOOK] - x[:, BOOK].mean()
    tape, five = _pick(x, (MOVE, RANGE, VOLUME, DELTA)), _pick(x, (MOVE, RANGE, VOLUME, DELTA, SIZE))
    path = np.cumsum(move)
    from_zero = np.zeros(len(path) + 1)
    from_zero[1:] = path
    oi, eaten = x[:, OI].copy(), x[:, EATEN].copy()
    three = np.empty((len(x), 3))
    three[:, 0], three[:, 1], three[:, 2] = move, delta, volume_
    out = np.empty(49)
    out[0:4] = riemann(tape, late)
    out[4], out[5] = fisher(move[-late:], move[:-late]), fisher(delta[-late:], delta[:-late])
    out[6], out[7], out[8] = levy(move, delta), levy(move, volume_), levy(delta, volume_)
    out[9], out[10] = levy(move, oi), levy(delta, oi)
    out[11], out[12] = levy(move, book), levy(move, eaten)
    out[13:16] = conic(standard(path), standard(np.cumsum(delta)))
    out[16:19] = topology(from_zero)
    out[19:22] = operator(tape)
    out[22:25] = information(move, delta)
    out[25:28] = transport(move[-late:], move[:-late])
    out[28:30] = matrix(five)
    out[30:32] = fractal(from_zero)
    out[32:35] = curve(three)
    out[35] = sphere(five, late)
    out[36:38] = hawkes(move)
    out[38:41] = tails(move)
    out[41:44] = spectrum(move)
    out[44:46] = zeros(from_zero)
    out[46:49] = zeta(move)
    return out


COUNT = sum(len(names) for _, names in SPACES.values())


@njit(cache=True)
def translate(rows, fill, width, needs, count, out):
    """``rows``: (minutes, 9) as ``run_neural.channels``: row i describes the ``width`` minutes before i. Fills
    ``out[k]`` for the window that ends just before minute ``fill[k]``; NaN where a needed column is mostly missing."""
    window = np.empty((LENGTH, 9))
    for k in range(len(fill)):
        first = fill[k] - (LENGTH - 1) * width
        if first < 0:
            out[k] = np.nan
            continue
        there = np.zeros(9)
        for b in range(LENGTH):
            for c in range(9):
                v = rows[first + b * width, c]
                window[b, c] = v
                there[c] += v != 0
        got = read(window)
        for j in range(count):
            out[k, j] = got[j]
        for j in range(18):
            c, late = j // 2, j % 2 == 0
            out[k, count + j] = window[-(LENGTH // 8):, c].mean() if late else window[:, c].mean()
        for j in range(out.shape[1]):
            for c in range(9):
                if needs[j, c] and there[c] < .8 * LENGTH:
                    out[k, j] = np.nan
