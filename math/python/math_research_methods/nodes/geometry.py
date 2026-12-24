"""Geometry / dynamics nodes on a delay embedding of the prefix window.

Adapted from ``math_geometry`` (delay embedding, implicit algebraic surfaces)
and ``math_backtest.research.scientific_geometry`` (turning, tortuosity),
plus recurrence quantification (Zbilut & Webber; Marwan et al. 2007).
Windows are bounded (RQA: at most 128 points, O(n^2) pairs).
"""
from __future__ import annotations

import math

from math_geometry.algebraic import fit_implicit, sampson
from math_geometry.embedding import delay_points
from math_geometry.errors import GeometryError

from .. import typesys as T
from .._num import finite, sd, tail
from ..spec import MethodSpec, Output, Param, port

X = port("x", T.RETURN_SERIES, T.SCALAR_FEATURE, units=T.CONTINUOUS)
PROV = {"module": "math_research_methods.nodes.geometry", "adapted_from": "math_geometry.embedding"}


def _embed(inputs, p, extra=0):
    need = p["window"] + (p["dim"] - 1) * p["tau"] + extra
    xs = tail(inputs[0], need)
    if xs is None:
        return None
    return delay_points(xs, p["tau"], p["dim"])[0]


def _norm(v):
    return math.sqrt(sum(c * c for c in v))


def _turning(inputs, p):
    pts = _embed(inputs, p)
    if pts is None:
        return None
    cos = []
    for a, b, c in zip(pts, pts[1:], pts[2:]):
        u = [y - x for x, y in zip(a, b)]
        v = [y - x for x, y in zip(b, c)]
        nu, nv = _norm(u), _norm(v)
        cos.append(0.0 if nu * nv <= 1e-18 else max(-1.0, min(1.0, sum(x * y for x, y in zip(u, v)) / (nu * nv))))
    return finite(sum(cos) / len(cos)) if cos else None


def _tortuosity(inputs, p):
    pts = _embed(inputs, p)
    if pts is None or len(pts) < 2:
        return None
    path = sum(_norm([y - x for x, y in zip(a, b)]) for a, b in zip(pts, pts[1:]))
    chord = _norm([y - x for x, y in zip(pts[0], pts[-1])])
    if not path > 1e-12:
        return None
    return finite(min(1e6, path / max(chord, path * 1e-6)))


def _curvature(inputs, p):
    """Mean Menger curvature of consecutive point triples, times the cloud's
    RMS radius (dimensionless, scale-free)."""
    pts = _embed(inputs, p)
    if pts is None or len(pts) < 3:
        return None
    dim = len(pts[0])
    centre = [sum(q[k] for q in pts) / len(pts) for k in range(dim)]
    radius = math.sqrt(sum(sum((q[k] - centre[k]) ** 2 for k in range(dim)) for q in pts) / len(pts))
    if not radius > 1e-12:
        return None
    values = []
    for a, b, c in zip(pts, pts[1:], pts[2:]):
        ab = _norm([y - x for x, y in zip(a, b)])
        bc = _norm([y - x for x, y in zip(b, c)])
        ca = _norm([y - x for x, y in zip(c, a)])
        if ab * bc * ca <= 1e-18:
            continue
        s = (ab + bc + ca) / 2
        area = math.sqrt(max(0.0, s * (s - ab) * (s - bc) * (s - ca)))
        values.append(4 * area / (ab * bc * ca))
    return finite(radius * sum(values) / len(values)) if values else None


def _surface_residual(inputs, p):
    """Sampson distance of the newest delay vector to an implicit quadric
    fitted only to earlier vectors, relative to their median distance."""
    pts = _embed(inputs, p)
    if pts is None or len(pts) < 24:
        return None
    try:
        fit = fit_implicit(pts[:-1], p["max_degree"])
    except GeometryError:
        return None
    centre, scale = fit["normalisation"]["centre"], fit["normalisation"]["scale"]
    last = [(v - c) / scale for v, c in zip(pts[-1], centre)]
    exps = [tuple(e) for e in fit["exponents"]]
    distance = sampson(fit["coefficients"], exps, [last], fit["degree"])[0]
    base = fit["sampson_median"]
    if base is None or not base > 1e-12:
        return None
    return finite(min(1e6, distance / base))


def _rqa(inputs, p):
    pts = _embed(inputs, {**p, "dim": p["dim"]})
    if pts is None:
        return None
    flat = tail(inputs[0], p["window"])
    scale = sd(flat) * math.sqrt(p["dim"])
    if not scale > 1e-12:
        return None
    eps2 = (p["eps"] * scale) ** 2
    n = len(pts)
    rec = [[False] * n for _ in range(n)]
    total = 0
    for i in range(n):
        for j in range(i + 1, n):
            if sum((x - y) ** 2 for x, y in zip(pts[i], pts[j])) <= eps2:
                rec[i][j] = True
                total += 1
    pairs = n * (n - 1) // 2
    rr = total / pairs if pairs else 0.0
    # Points on diagonal lines (offset k >= 1) of length >= lmin.
    on_lines = 0
    for k in range(1, n):
        run = 0
        for i in range(n - k + 1):
            hit = i < n - k and rec[i][i + k]
            if hit:
                run += 1
            else:
                if run >= p["lmin"]:
                    on_lines += run
                run = 0
    det = on_lines / total if total else 0.0
    return rr, det


def _rqa_rr(inputs, p):
    out = _rqa(inputs, p)
    return None if out is None else finite(out[0])


def _rqa_det(inputs, p):
    out = _rqa(inputs, p)
    return None if out is None else finite(out[1])


def _emb(window=32, hi=128):
    return {"window": Param(window, 8, hi), "tau": Param(1, 1, 16), "dim": Param(3, 2, 5)}


def _lb(p):
    return p["window"] + (p["dim"] - 1) * p["tau"]


METHODS = (
    MethodSpec("geo.turning", "1.0.0", "geometry", (X,), Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1),
               _turning, _emb(), lookback=_lb,
               description="Mean cosine between consecutive displacement vectors of the delay embedding.",
               provenance=PROV),
    MethodSpec("geo.tortuosity", "1.0.0", "geometry", (X,), Output(T.SCALAR_FEATURE, "ratio", lo=1), _tortuosity,
               _emb(), lookback=_lb, description="Path length / end-to-end chord of the embedded trajectory.",
               provenance=PROV),
    MethodSpec("geo.curvature", "1.0.0", "geometry", (X,), Output(T.SCALAR_FEATURE, "dimensionless", lo=0),
               _curvature, _emb(), lookback=_lb,
               description="Mean Menger curvature of consecutive embedded triples x RMS radius.", provenance=PROV),
    MethodSpec("geo.surface_residual", "1.0.0", "algebraic_geometry", (X,),
               Output(T.SCALAR_FEATURE, "ratio", lo=0), _surface_residual,
               {**_emb(48), "max_degree": Param(2, 1, 2)}, lookback=_lb, fitted=True,
               fit_window="implicit surface fitted to earlier delay vectors of the window only",
               description="Sampson distance of the newest delay vector to the fitted implicit surface / median.",
               provenance={**PROV, "adapted_from": "math_geometry.algebraic.fit_implicit"}),
    MethodSpec("geo.rqa_rr", "1.0.0", "dynamics", (X,), Output(T.SCALAR_FEATURE, "ratio", lo=0, hi=1), _rqa_rr,
               {**_emb(64), "eps": Param(0.5, 0.05, 2.0), "lmin": Param(2, 2, 8)}, lookback=_lb,
               description="Recurrence rate of the embedded window (threshold eps x sd x sqrt(dim)).",
               provenance={**PROV, "reference": "Marwan et al. (2007)"}),
    MethodSpec("geo.rqa_det", "1.0.0", "dynamics", (X,), Output(T.SCALAR_FEATURE, "ratio", lo=0, hi=1), _rqa_det,
               {**_emb(64), "eps": Param(0.5, 0.05, 2.0), "lmin": Param(2, 2, 8)}, lookback=_lb,
               description="Determinism: share of recurrences on diagonal lines of length >= lmin.",
               provenance={**PROV, "reference": "Marwan et al. (2007)"}),
)
