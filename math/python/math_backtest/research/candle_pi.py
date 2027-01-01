"""Hypothesis "pi": minute candles projected into a broken line, its diagonals and angles (research only).

Price is the vertical axis. A green candle (C > O) steps LEFT by a length l and up or down by its return; a
red candle (C < O) steps in price only (a point in time); C = O is its own group (a doji: no step in x).
Step i: dy = (ln C_i - ln C_{i-1}) / sigma_{i-1} (sigma of ``phase_sphere``, known before the candle),
dx = -l_i for a green candle, 0 otherwise; diagonal d = sqrt(dx^2 + dy^2), angle theta = atan2(dy, dx).
Lengths fixed before any run: ``unit`` 1, ``body`` |ln C - ln O| / sigma, ``volume`` V / median V,
``buy`` buy volume / median (medians of the day before).

Statistics over non-overlapping windows of N candles:
S1 total turning Phi = sum wrap(theta_i - theta_{i-1}) (|Phi| / pi and the phase of Phi mod pi);
S2 sinuosity Lambda = sum d / |P_N - P_0|; S3 the mean resultant of exp(2 i theta) (uniformity of 2 theta);
S4 first passage of |Phi| through pi; S5 E|theta|, E d and the isoperimetric ratio 4 pi area / perimeter^2.

Red candles give theta = +-pi/2 BY CONSTRUCTION and pi appears in any random walk (E|Z| = sqrt(2/pi), a
Cauchy ratio has a uniform angle), so a statistic means something only against the null models:
N1 shuffled candles, N2 shuffled blocks, N3 a random walk with the same sigma, share of green and lengths,
N4 colours (and lengths) permuted with dy kept.
"""
from __future__ import annotations

import math

import numpy as np

VARIANTS = ("unit", "body", "volume", "buy")
WINDOWS = (60, 240, 1440, 10080)
BLOCK = 60                               # candles of a block of N2; windows up to this length cannot tell it from the data
STATS = ("turn_over_pi", "phase_mod_pi", "sinuosity", "rayleigh_2theta", "first_pass_pi", "mean_abs_theta",
         "mean_diagonal", "isoperimetric")


def _median_day_before(x, day):
    out = np.full(len(x), np.nan)
    starts = np.r_[0, np.flatnonzero(np.diff(day)) + 1, len(x)]
    for k in range(1, len(starts) - 1):
        ref = x[starts[k - 1]:starts[k]]
        ref = ref[np.isfinite(ref) & (ref > 0)]
        if len(ref):
            out[starts[k]:starts[k + 1]] = np.median(ref)
    return out


def steps(t, o, c, v, buy, sig, variant="unit"):
    """(dx, dy, colour) per minute: colour +1 green, -1 red, 0 doji; NaN where sigma is unknown."""
    o, c = np.asarray(o, "f8"), np.asarray(c, "f8")
    lc = np.log(c)
    dy = np.r_[np.nan, np.diff(lc)] / sig
    dy[1:][np.diff(np.asarray(t, "i8")) != 60_000] = np.nan
    colour = np.sign(c - o).astype("i8")
    day = np.asarray(t, "i8") // 86_400_000
    if variant == "unit":
        ell = np.ones(len(c))
    elif variant == "body":
        ell = np.abs(np.log(c / o)) / sig
    elif variant == "volume":
        ell = np.asarray(v, "f8") / _median_day_before(np.asarray(v, "f8"), day)
    elif variant == "buy":
        ell = np.asarray(buy, "f8") / _median_day_before(np.asarray(buy, "f8"), day)
    else:
        raise ValueError(variant)
    dx = np.where(colour > 0, -ell, 0.0)
    bad = ~np.isfinite(dy) | ~np.isfinite(dx)
    dx[bad], dy[bad] = np.nan, np.nan
    return dx, dy, colour


def wrap(a):
    return (a + np.pi) % (2 * np.pi) - np.pi


def window_stats(dx, dy, N):
    """{statistic: value per complete non-overlapping window of N steps}."""
    n = len(dx) // N * N
    X, Y = dx[:n].reshape(-1, N), dy[:n].reshape(-1, N)
    ok = np.isfinite(X).all(1) & np.isfinite(Y).all(1)
    X, Y = X[ok], Y[ok]
    if not len(X):
        return {k: np.zeros(0) for k in STATS}
    th = np.arctan2(Y, X)
    turn = wrap(np.diff(th, axis=1))
    cum = np.cumsum(turn, 1)
    phi = cum[:, -1]
    d = np.sqrt(X * X + Y * Y)
    px, py = np.cumsum(X, 1), np.cumsum(Y, 1)
    chord = np.sqrt(px[:, -1] ** 2 + py[:, -1] ** 2)
    per = d.sum(1)
    qx, qy = np.c_[np.zeros(len(X)), px], np.c_[np.zeros(len(X)), py]       # closed by the chord
    area = .5 * np.abs((qx * np.roll(qy, -1, 1) - np.roll(qx, -1, 1) * qy).sum(1))
    passed = np.abs(cum) >= np.pi
    first = np.where(passed.any(1), passed.argmax(1) + 2, np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        return {"turn_over_pi": np.abs(phi) / np.pi, "phase_mod_pi": np.mod(phi, np.pi) / np.pi,
                "sinuosity": np.log(per / chord), "rayleigh_2theta": np.abs(np.exp(2j * th).mean(1)),
                "first_pass_pi": first, "mean_abs_theta": np.abs(th).mean(1), "mean_diagonal": d.mean(1),
                "isoperimetric": 4 * np.pi * area / (per + chord) ** 2}


def summary(ws):
    """One number per statistic: the mean over windows (phase: resultant length of exp(2 pi i phase))."""
    out = {}
    for k, v in ws.items():
        v = v[np.isfinite(v)]
        if not len(v):
            out[k] = math.nan
        elif k == "phase_mod_pi":
            out[k] = float(np.abs(np.exp(2j * np.pi * v).mean()))
        else:
            out[k] = float(v.mean())
    return out


def null_steps(dx, dy, colour, kind, rng, block=BLOCK):
    """Steps of a null model: N1 shuffled candles, N2 shuffled blocks, N3 random walk (same sigma of dy,
    share of green, lengths of green drawn from the data), N4 colours and lengths permuted, dy kept."""
    ok = np.isfinite(dx) & np.isfinite(dy)
    X, Y = dx[ok], dy[ok]
    n = len(X)
    if kind == "N1":
        p = rng.permutation(n)
        return X[p], Y[p]
    if kind == "N2":
        m = n // block * block
        p = rng.permutation(m // block)
        return X[:m].reshape(-1, block)[p].ravel(), Y[:m].reshape(-1, block)[p].ravel()
    if kind == "N3":
        green = X < 0
        ell = -X[green]
        g = rng.random(n) < green.mean()
        x = np.where(g, -rng.choice(ell, n) if len(ell) else 0.0, 0.0)
        return x, rng.standard_normal(n) * Y.std()
    if kind == "N4":
        p = rng.permutation(n)
        return X[p], Y
    raise ValueError(kind)


def rolling(dx, dy, N):
    """Causal features at each minute (its own candle included): Phi_N / pi, Phi_N mod pi (as a share of
    pi), log sinuosity, the resultant of exp(2 i theta) over the last N candles."""
    th = np.arctan2(dy, dx)
    turn = np.r_[np.nan, wrap(np.diff(th))]
    d = np.sqrt(dx * dx + dy * dy)

    def roll(x):
        ok = np.isfinite(x)
        s = np.r_[0.0, np.cumsum(np.where(ok, x, 0.0))]
        c = np.r_[0, np.cumsum(ok)]
        i = np.arange(1, len(x) + 1)
        lo = np.maximum(i - N, 0)
        return np.where((c[i] - c[lo] == N), s[i] - s[lo], np.nan)
    phi = roll(turn)
    per = roll(d)
    chord = np.sqrt(roll(dx) ** 2 + roll(dy) ** 2)
    cs, sn = roll(np.cos(2 * th)), roll(np.sin(2 * th))
    with np.errstate(invalid="ignore", divide="ignore"):
        return {"phi_over_pi": phi / np.pi, "phi_mod_pi": np.mod(phi, np.pi) / np.pi, "sinuosity": np.log(per / chord),
                "rayleigh_2theta": np.sqrt(cs * cs + sn * sn) / N}
