"""Spectral nodes on the prefix window: periodogram and Welch peaks, Goertzel
power at a chosen period, spectral entropy and a time-varying cycle component.

Every window is demeaned and linearly detrended first. A peak period is only
evidence of a cycle in this window; spectral peaks of short noisy windows are
unstable, which is why the cycle feature is refitted at every bar.
"""
from __future__ import annotations

import math

from .. import typesys as T
from .._num import finite, mean, ols, sd, tail
from ..spec import MethodSpec, Output, Param, port

X = port("x", T.RETURN_SERIES, T.SCALAR_FEATURE, units=T.CONTINUOUS)
PROV = {"module": "math_research_methods.nodes.spectral"}
TAU = 2 * math.pi


def detrend(xs):
    fit = ols(list(range(len(xs))), xs)
    if fit is None:
        m = mean(xs)
        return [v - m for v in xs]
    return fit[2]


def dft_power(xs, k):
    """|X(k/n)|^2 for a (possibly fractional) frequency index k."""
    n = len(xs)
    re = im = 0.0
    w = TAU * k / n
    for t, v in enumerate(xs):
        re += v * math.cos(w * t)
        im -= v * math.sin(w * t)
    return re * re + im * im


def periodogram(xs):
    """[(period_bars, power)] at the Fourier frequencies 1..n//2 (detrended)."""
    d = detrend(xs)
    n = len(d)
    return [(n / k, dft_power(d, k) / n) for k in range(1, n // 2 + 1)]


def welch(xs, segment):
    d = detrend(xs)
    step = max(1, segment // 2)
    hann = [0.5 - 0.5 * math.cos(TAU * t / (segment - 1)) for t in range(segment)]
    acc = None
    count = 0
    for start in range(0, len(d) - segment + 1, step):
        seg = d[start:start + segment]
        m = mean(seg)
        seg = [(v - m) * h for v, h in zip(seg, hann)]
        powers = [dft_power(seg, k) / segment for k in range(1, segment // 2 + 1)]
        acc = powers if acc is None else [a + b for a, b in zip(acc, powers)]
        count += 1
    if not count:
        return []
    return [(segment / (k + 1), v / count) for k, v in enumerate(acc)]


def goertzel(xs, period):
    """Goertzel recurrence for frequency 1/period (cycles per bar); returns |X|^2."""
    w = TAU / period
    coeff = 2 * math.cos(w)
    s1 = s2 = 0.0
    for v in xs:
        s0 = v + coeff * s1 - s2
        s2, s1 = s1, s0
    return max(0.0, s1 * s1 + s2 * s2 - coeff * s1 * s2)


def _peak(spec):
    if not spec:
        return None
    total = math.fsum(p for _, p in spec)
    if not total > 1e-18:
        return None
    return max(spec, key=lambda e: (e[1], -e[0]))[0]


def _periodogram_peak(inputs, p):
    xs = tail(inputs[0], p["window"])
    return None if xs is None else finite(_peak(periodogram(xs)))


def _welch_peak(inputs, p):
    xs = tail(inputs[0], p["window"])
    if xs is None or p["segment"] > p["window"]:
        return None
    return finite(_peak(welch(xs, p["segment"])))


def _entropy(inputs, p):
    xs = tail(inputs[0], p["window"])
    if xs is None:
        return None
    spec = periodogram(xs)
    total = math.fsum(v for _, v in spec)
    if not total > 1e-18 or len(spec) < 2:
        return None
    h = -math.fsum((v / total) * math.log(v / total) for _, v in spec if v > 0)
    return finite(min(1.0, h / math.log(len(spec))))


def _goertzel(inputs, p):
    xs = tail(inputs[0], p["window"])
    if xs is None or p["period"] > p["window"]:
        return None
    d = detrend(xs)
    energy = math.fsum(v * v for v in d)
    if not energy > 1e-18:
        return None
    return finite(2 * goertzel(d, p["period"]) / (len(d) * energy))


def _cycle(inputs, p):
    xs = tail(inputs[0], p["window"])
    if xs is None:
        return None
    d = detrend(xs)
    s = sd(d)
    period = _peak(periodogram(xs))
    if period is None or not s > 1e-12:
        return None
    n = len(d)
    w = TAU / period
    c = [math.cos(w * t) for t in range(n)]
    q = [math.sin(w * t) for t in range(n)]
    scc = math.fsum(v * v for v in c)
    sss = math.fsum(v * v for v in q)
    scs = math.fsum(a * b for a, b in zip(c, q))
    yc = math.fsum(a * b for a, b in zip(d, c))
    ys = math.fsum(a * b for a, b in zip(d, q))
    det = scc * sss - scs * scs
    if abs(det) < 1e-12:
        return None
    a = (yc * sss - ys * scs) / det
    b = (ys * scc - yc * scs) / det
    return finite((a * c[-1] + b * q[-1]) / s)


WINDOW = Param(64, 16, 128)

METHODS = (
    MethodSpec("spec.periodogram_peak", "1.0.0", "spectral", (X,), Output(T.SCALAR_FEATURE, "bars", lo=2),
               _periodogram_peak, {"window": WINDOW}, lookback=lambda p: p["window"],
               description="Period (bars) of the largest raw periodogram ordinate of the detrended window.",
               provenance=PROV),
    MethodSpec("spec.welch_peak", "1.0.0", "spectral", (X,), Output(T.SCALAR_FEATURE, "bars", lo=2),
               _welch_peak, {"window": WINDOW, "segment": Param(32, 8, 64)}, lookback=lambda p: p["window"],
               description="Dominant period of the Welch estimate (Hann, 50% overlap).",
               provenance={**PROV, "reference": "Welch (1967)"}),
    MethodSpec("spec.entropy", "1.0.0", "spectral", (X,), Output(T.SCALAR_FEATURE, "dimensionless", lo=0, hi=1),
               _entropy, {"window": WINDOW}, lookback=lambda p: p["window"],
               description="Normalised spectral (Shannon) entropy: 1 = white, 0 = one pure tone.", provenance=PROV),
    MethodSpec("spec.goertzel_power", "1.0.0", "spectral", (X,), Output(T.SCALAR_FEATURE, "ratio", lo=0),
               _goertzel, {"window": WINDOW, "period": Param(16.0, 2.0, 128.0)}, lookback=lambda p: p["window"],
               description="Share of window energy at the chosen period (Goertzel); 1 for a pure tone.",
               provenance={**PROV, "reference": "Goertzel (1958)"}),
    MethodSpec("spec.cycle_component", "1.0.0", "spectral", (X,), Output(T.SCALAR_FEATURE, "zscore"),
               _cycle, {"window": WINDOW}, lookback=lambda p: p["window"], fitted=True,
               fit_window="rolling window: dominant period, then least-squares sinusoid",
               description="Value at t of the dominant-period sinusoid fitted to the window, in window sds.",
               provenance=PROV),
)
