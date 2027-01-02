"""Chance, uncertainty and chaos, read from the last ``LENGTH`` moves (logarithms) of bars: numbers without units, for the words of the engine
(fields ``CHANCE``, ``UNCERTAIN``, ``CHAOS``) and for the rules of ``chaos_methods``. Nothing after the close of the last bar is used.

CHANCE: is this a coin?
    runs        Wald and Wolfowitz: runs of equal signs against those of a coin, in standard errors; above 0 it alternates, below it clusters
    vratio      Lo and MacKinlay: variance of moves of ``Q`` bars over ``Q`` times that of one bar, in standard errors; above 0 it runs on, below it turns back
    arcsine     share of the time the path spent above its start, from -1 to 1 (Levy: a coin stays on one side far more often than one expects)
    records     new highs less new lows of the path over the root of its length
    drift       mean move in its standard errors (a martingale has none)
    tail        Hill: index of the largest tenth of the moves; 1/3 is the usual cubic tail, more is wilder
UNCERTAIN: how badly is it known?
    gabor       spread in time times spread in frequency of the moves (Heisenberg, Gabor), logarithm: low is one packet, known in both
    entropic    the same by entropies (Hirschman): entropy of the energy in time plus that in frequency, as a share of the most possible
    volvol      spread of the logarithm of the volatility between eighths of the window: the risk itself is unknown
    consensus   mean of four forecasts (run on, turn back, one-step regression, like moments of the past) over their spread: models that agree, with sign
CHAOS: is there a rule under the noise?
    zero_one    Gottwald and Melbourne: 0 for regular, 1 for chaotic or random
    dimension   Grassberger and Procaccia: correlation dimension in three coordinates
    sample      sample entropy (two moves, a fifth of a deviation)
    complexity  Rosso and others: statistical complexity of ordinal patterns of four; zero for both full order and full noise
    forbidden   ordinal patterns of four that never came, as a share
    dfa         detrended fluctuation analysis: above 1/2 persistent, below it turns back
    lyapunov    growth per bar of the gap between nearest like moments over three bars
    analog      Sugihara and May: the next move after the four likest moments, in deviations
    nonlinear   logarithm of the error of a straight rule over that of the like moments: above 0 the curved one knows more
    logistic    the moves as a logistic map, x -> r x (1 - x): what it expects next, from the middle
    slowing     critical slowing down: how much the memory of the path around its line grew from the first half to the second
    bubble      Sornette and others: what log-periodic growth towards a critical time explains beyond a parabola, with the sign of the growth
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from .engine import njit

LENGTH, Q, ORDER = 96, 8, 4
FIELDS = {"CHANCE": ("runs", "vratio", "arcsine", "records", "drift", "tail"), "UNCERTAIN": ("gabor", "entropic", "volvol", "consensus"),
          "CHAOS": ("zero_one", "dimension", "sample", "complexity", "forbidden", "dfa", "lyapunov", "analog", "nonlinear", "logistic", "slowing", "bubble")}
NAMES = tuple(n for v in FIELDS.values() for n in v)
_K = np.arange(1, LENGTH // 2 + 1)[:, None] * np.arange(LENGTH) * 2 * np.pi / LENGTH
COS, SIN = np.cos(_K), np.sin(_K)
FREQUENCIES = np.array([.35, .62, .97, 1.31, 1.73, 2.11, 2.48, 2.83])            # of the 0-1 test: not multiples of each other


def _frames():
    """Orthonormal columns: (constant, line, parabola), and per critical time and angular frequency (constant, power, two waves)."""
    n = np.arange(LENGTH, dtype="f8")
    out = [np.linalg.qr(np.column_stack([np.ones(LENGTH), n, n * n, n ** 3 * 0 + np.cos(np.pi * n)]))[0]]
    sign = []
    for ahead in (4, 16, 48):
        for w in (6., 9., 13.):
            left = LENGTH - 1 + ahead - n
            power = np.sqrt(left)
            q, r = np.linalg.qr(np.column_stack([np.ones(LENGTH), power, power * np.cos(w * np.log(left)), power * np.sin(w * np.log(left))]))
            out.append(q)
            sign.append(-np.sign(r[1, 1]))                                        # the power falls with time: growth has a negative weight
    return np.stack(out), np.array([0., *sign])


BASES, GROWTH = _frames()


@njit(cache=True)
def _ordinal(x, seen):
    """Counts of the 24 patterns of four values by the Lehmer code."""
    for i in range(len(x) - 3):
        code = 0
        for a in range(3):
            less = 0
            for b in range(a + 1, 4):
                less += x[i + b] < x[i + a]
            code = code * (4 - a) + less
        seen[code] += 1


@njit(cache=True)
def _dfa(y):
    """Slope of the logarithm of the fluctuation around lines in boxes of 6, 12, 24 and 48."""
    sx = sy = sxx = sxy = 0.0
    for size in (6, 12, 24, 48):
        total, boxes = 0.0, len(y) // size
        for b in range(boxes):
            a = b * size
            mean = slope = 0.0
            for i in range(size):
                mean += y[a + i] / size
                slope += y[a + i] * (i - (size - 1) / 2)
            slope /= size * (size * size - 1) / 12
            for i in range(size):
                total += (y[a + i] - mean - slope * (i - (size - 1) / 2)) ** 2
        u, v = math.log(size), .5 * math.log(total / (boxes * size) + 1e-300)
        sx, sy, sxx, sxy = sx + u, sy + v, sxx + u * u, sxy + u * v
    return (4 * sxy - sx * sy) / (4 * sxx - sx * sx)


@njit(cache=True)
def _memory(y):
    """Lag-one correlation of a path around its line."""
    n = len(y)
    mean, mid, slope = y.mean(), (n - 1) / 2, 0.0
    for i in range(n):
        slope += y[i] * (i - mid)
    slope /= n * (n * n - 1) / 12
    a = b = last = 0.0
    for i in range(n):
        e = y[i] - mean - slope * (i - mid)
        a += e * e
        if i:
            b += e * last
        last = e
    return b / a if a > 0 else 0.0


@njit(cache=True)
def measure(x, cos, sin, frequencies, bases, growth, out):
    """All numbers of one window of moves, in the order of ``NAMES``."""
    n = len(x)
    mean, sd = x.mean(), x.std()
    if not sd > 0:
        out[:] = np.nan
        return
    z = (x - mean) / sd
    y = np.cumsum(x)
    # chance
    up = runs = 0
    for i in range(n):
        up += x[i] > 0
        runs += i == 0 or (x[i] > 0) != (x[i - 1] > 0)
    dn = n - up
    if up and dn:
        want = 2 * up * dn / n + 1
        out[0] = (runs - want) / math.sqrt(max((want - 1) * (want - 2) / (n - 1), 1e-9))
    else:
        out[0] = -math.sqrt(n)
    many = 0.0
    for i in range(n - Q + 1):
        s = y[i + Q - 1] - (y[i - 1] if i else 0.0) - Q * mean
        many += s * s
    ratio = many / ((n - Q + 1) * Q * (1 - Q / n) * sd * sd)
    out[1] = (ratio - 1) / math.sqrt(2 * (2 * Q - 1) * (Q - 1) / (3 * Q * n))
    above, top, low, records = 0, 0.0, 0.0, 0
    for i in range(n):
        above += y[i] > 0
        if y[i] > top:
            top, records = y[i], records + 1
        elif y[i] < low:
            low, records = y[i], records - 1
    out[2], out[3], out[4] = 2 * above / n - 1, records / math.sqrt(n), mean / sd * math.sqrt(n)
    size = np.sort(np.abs(x))
    k = n // 10
    out[5] = np.log(size[-k:] / max(size[-k - 1], 1e-12)).mean()
    # uncertainty
    energy = z * z
    weight = energy / energy.sum()
    centre = spread = turn = 0.0
    for i in range(n):
        centre += i * weight[i]
    for i in range(n):
        spread += (i - centre) ** 2 * weight[i]
        d = z[i] - (z[i - 1] if i else z[n - 1])
        turn += d * d
    out[6] = .5 * math.log(spread * turn / energy.sum() + 1e-12)
    h = 0.0
    for w in weight:
        if w > 0:
            h -= w * math.log(w)
    power, waves = np.empty(len(cos)), 0.0
    for f in range(len(cos)):
        a = b = 0.0
        for i in range(n):
            a += cos[f, i] * z[i]
            b += sin[f, i] * z[i]
        power[f] = a * a + b * b
        waves += power[f]
    for p in power:
        if p > 0:
            h -= p / waves * math.log(p / waves)
    out[7] = h / (math.log(n) + math.log(len(cos)))
    part, logs = n // 8, np.empty(8)
    for b in range(8):
        logs[b] = .5 * math.log((x[b * part:(b + 1) * part] ** 2).mean() + 1e-16)
    out[8] = logs.std()
    # like moments: every pair of triples once
    m = n - 2
    near2 = near3 = 0
    small = large = 0
    gap, other = np.full(m, np.inf), np.zeros(m, np.int64)
    four, them = np.full((m, 4), np.inf), np.zeros((m, 4), np.int64)
    for i in range(m):
        for j in range(i):
            a, b, c = abs(z[i] - z[j]), abs(z[i + 1] - z[j + 1]), abs(z[i + 2] - z[j + 2])
            two = max(a, b)
            three = max(two, c)
            near2 += two <= .2
            near3 += three <= .2
            small += three <= .5
            large += three <= 1.
            if i - j > 3:
                if three < gap[i]:
                    gap[i], other[i] = three, j
                if three < gap[j]:
                    gap[j], other[j] = three, i
            if three < four[i, 3]:                                                # only earlier moments: a forecast as it could have been made
                at = 3
                while at and four[i, at - 1] > three:
                    four[i, at], them[i, at] = four[i, at - 1], them[i, at - 1]
                    at -= 1
                four[i, at], them[i, at] = three, j
    last = m - 1
    told = 0.0
    for q in range(4):
        told += z[them[last, q] + 3] / 4
    cov = 0.0
    for i in range(n - 1):
        cov += z[i] * z[i + 1]
    beta = cov / n
    straight = curved = 0.0
    for i in range(m // 2, m - 1):
        guess = 0.0
        for q in range(4):
            guess += z[them[i, q] + 3] / 4
        curved += (z[i + 3] - guess) ** 2
        straight += (z[i + 3] - beta * z[i + 2]) ** 2
    move = (y[-1] - y[-1 - n // 4]) / (sd * math.sqrt(n // 4))
    away = (y.mean() - y[-1]) / (sd * math.sqrt(n))
    views = np.array([move, away, beta * z[-1], told])
    out[9] = views.mean() / (views.std() + .05)
    # chaos
    tests = np.empty(len(frequencies))
    lags = n // 10
    for f in range(len(frequencies)):
        w = frequencies[f]
        p, q = np.empty(n), np.empty(n)
        a = b = 0.0
        for i in range(n):
            a += z[i] * math.cos(w * (i + 1))
            b += z[i] * math.sin(w * (i + 1))
            p[i], q[i] = a, b
        s1 = s2 = s12 = t1 = t2 = 0.0
        for lag in range(1, lags + 1):
            d = 0.0
            for i in range(n - lags):
                d += (p[i + lag] - p[i]) ** 2 + (q[i + lag] - q[i]) ** 2
            d /= n - lags
            s1, t1, s2, t2, s12 = s1 + lag, t1 + d, s2 + lag * lag, t2 + d * d, s12 + lag * d
        below = (lags * s2 - s1 * s1) * (lags * t2 - t1 * t1)
        tests[f] = (lags * s12 - s1 * t1) / math.sqrt(below) if below > 0 else 0.0
    out[10] = np.median(tests)
    out[11] = math.log(max(large, 1) / max(small, 1)) / math.log(2.)
    out[12] = -math.log(max(near3, .5) / max(near2, 1))
    seen = np.zeros(24)
    _ordinal(x, seen)
    total = seen.sum()
    h, mixed, missing = 0.0, 0.0, 0
    for c in seen:
        p = c / total
        missing += c == 0
        if p > 0:
            h -= p * math.log(p)
        r = (p + 1 / 24) / 2
        mixed -= r * math.log(r)
    most = -.5 * (25 / 24 * math.log(25.) - 2 * math.log(48.) + math.log(24.))
    out[13] = (mixed - h / 2 - math.log(24.) / 2) / most * h / math.log(24.)
    out[14] = missing / 24
    out[15] = _dfa(y - mean * np.arange(1, n + 1))
    grow, count = 0.0, 0
    for i in range(m - 3):
        j = other[i]
        if j < m - 3 and gap[i] > 1e-9:
            far = max(abs(z[i + 3] - z[j + 3]), abs(z[i + 4] - z[j + 4]))
            if far > 1e-9:
                grow += math.log(far / gap[i])
                count += 1
    out[16] = grow / count / 3 if count else np.nan
    out[17] = told
    out[18] = .5 * math.log((straight + 1e-9) / (curved + 1e-9))
    a = b = 0.0
    was = 0.0
    for i in range(n):
        u = min(max((z[i] + 3) / 6, 0.), 1.)
        if i:
            v = was * (1 - was)
            a += v * u
            b += v * v
        was = u
    out[19] = a / b * was * (1 - was) - .5 if b > 0 else np.nan
    out[20] = _memory(y[n // 2:]) - _memory(y[:n // 2])
    level = y - y.mean()
    whole = (level * level).sum()
    best, sign, usual = -1.0, 0.0, 0.0
    for c in range(len(bases)):
        fit, second = 0.0, 0.0
        for q in range(4):
            s = 0.0
            for i in range(n):
                s += bases[c, i, q] * y[i]
            if q == 1:
                second = s
            fit += s * s
        fit = (fit - n * y.mean() ** 2) / whole
        if c == 0:
            usual = fit
        elif fit > best:
            best, sign = fit, (1.0 if second * growth[c] > 0 else -1.0)
    out[21] = sign * max(best - usual, 0.0)


@njit(cache=True)
def _all(r, ends, length, cos, sin, frequencies, bases, growth, count):
    out = np.full((len(ends), count), np.nan)
    for k in range(len(ends)):
        e = ends[k]
        if e + 1 >= length:
            w = r[e + 1 - length:e + 1]
            if np.isfinite(w).all():
                measure(w, cos, sin, frequencies, bases, growth, out[k])
    return out


def measures(c, ends=None):
    """{name: its value at the close of every bar (or of the bars ``ends``)} of closing prices."""
    r = np.r_[np.nan, np.diff(np.log(c))]
    got = _all(r, np.arange(len(c)) if ends is None else np.asarray(ends, "i8"), LENGTH, COS, SIN, FREQUENCIES, BASES, GROWTH, len(NAMES))
    return dict(zip(NAMES, got.T))


# ------------------------------------------------------------------ words

def words(m, fill):
    """{word: value at each decision}: of the last bar that was over, on the three widths of the language."""
    from . import data
    from .outside import SCALES
    out = {}
    for width in SCALES:
        b = data.resample(m, width)
        k = np.searchsorted(b["i1"], fill, side="right") - 1                          # i1: the first minute after the bar
        ok = k >= 0
        got = measures(b["c"], np.maximum(k, 0))
        out.update({f"{field}.{n}_whole@{width}": np.where(ok, got[n], np.nan) for field, names in FIELDS.items() for n in names})
    return out


def atoms(directory, m, fill):
    """{word: places}, computed again only when the minutes or the moments changed."""
    from . import hypothesis_language as hl
    from .run_hypotheses import save
    target, now = Path(directory) / "chaos-atoms.npz", f"1|{len(m['t'])}|{int(m['t'][-1])}"
    if target.exists():
        with np.load(target) as f:
            if str(f["signature"]) == now and np.array_equal(f["fill"], fill):
                return dict(zip(f["words"].tolist(), f["atoms"]))
    out = {w: hl.places(v) for w, v in words(m, fill).items()}
    save(target, lambda p: np.savez(p, signature=now, fill=fill, words=np.array(list(out)), atoms=np.stack(list(out.values()))))
    return out
