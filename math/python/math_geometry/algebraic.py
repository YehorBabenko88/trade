"""Implicit algebraic curves and surfaces fitted to point clouds.

The Veronese map sends a point to all monomials of degree <= d. A polynomial
p(x) = c . v(x) vanishes on the cloud exactly when V c = 0 for the
Vandermonde matrix V. With noise, the unit vector c minimising |V c| is the
eigenvector of the moment matrix V^T V / n with the smallest eigenvalue (the
smallest right singular vector of V). Its zero set is the fitted variety.

Points are centred and scaled to unit RMS radius first, so the moment matrix
is reasonably conditioned; coefficients are reported in those normalised
coordinates together with the centre and scale.

The degree is chosen by held-out RMS Sampson distance (first-order geometric
distance |p| / |grad p|): the cloud is split into interleaved time blocks,
each degree is fitted on the training blocks and scored on the held-out
ones. The smallest degree within 10 % of the best held-out score wins.
"""
from __future__ import annotations

from itertools import combinations_with_replacement
from math import sqrt

from .errors import GeometryError
from .linalg import gram, symmetric_eigen

RANK_TOLERANCE = 1e-6
HOLDOUT_BLOCK = 8
HOLDOUT_EVERY = 4
DEGREE_SLACK = 1.10


def exponents(dim, degree):
    """Exponent tuples of every monomial of total degree <= ``degree``, graded."""
    out = []
    for total in range(degree + 1):
        for combo in combinations_with_replacement(range(dim), total):
            e = [0] * dim
            for axis in combo:
                e[axis] += 1
            out.append(tuple(e))
    # combinations_with_replacement gives each multiset once: already unique.
    return out


def _powers(point, degree):
    return [[1.0] + [v ** k for k in range(1, degree + 1)] for v in point]


def veronese(point, exps, degree):
    pw = _powers(point, degree)
    row = []
    for e in exps:
        value = 1.0
        for axis, k in enumerate(e):
            if k:
                value *= pw[axis][k]
        row.append(value)
    return row


def evaluate(coefficients, exps, point, degree):
    """(p(x), grad p(x)) for a polynomial in normalised coordinates."""
    pw = _powers(point, degree)
    dim = len(point)
    value = 0.0
    grad = [0.0] * dim
    for c, e in zip(coefficients, exps):
        if c == 0.0:
            continue
        term = 1.0
        for axis, k in enumerate(e):
            if k:
                term *= pw[axis][k]
        value += c * term
        for axis in range(dim):
            k = e[axis]
            if k:
                part = c * k
                for other, ko in enumerate(e):
                    if other == axis:
                        if k > 1:
                            part *= pw[axis][k - 1]
                    elif ko:
                        part *= pw[other][ko]
                grad[axis] += part
    return value, grad


def normalise(points):
    dim = len(points[0])
    n = len(points)
    centre = [sum(p[k] for p in points) / n for k in range(dim)]
    scale = sqrt(sum(sum((p[k] - centre[k]) ** 2 for k in range(dim)) for p in points) / n)
    if not scale > 0:
        raise GeometryError("DEGENERATE_POINT_CLOUD")
    return [[(p[k] - centre[k]) / scale for k in range(dim)] for p in points], centre, scale


def _fit(rows):
    values, vectors = symmetric_eigen(gram(rows))
    return values, vectors


def sampson(coefficients, exps, points, degree):
    out = []
    for p in points:
        value, grad = evaluate(coefficients, exps, p, degree)
        g = sqrt(sum(v * v for v in grad))
        out.append(abs(value) / g if g > 1e-12 else abs(value) / 1e-12)
    return out


def _median(values):
    s = sorted(values)
    n = len(s)
    if not n:
        return None
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def _rms(values):
    return sqrt(sum(v * v for v in values) / len(values)) if values else None


def split_holdout(count):
    """Interleaved time blocks: every HOLDOUT_EVERY-th block is held out."""
    train, test = [], []
    for i in range(count):
        (test if (i // HOLDOUT_BLOCK) % HOLDOUT_EVERY == HOLDOUT_EVERY - 1 else train).append(i)
    return train, test


def fit_implicit(points, max_degree):
    """Fit implicit polynomials of degree 1..max_degree, choose by held-out
    Sampson distance and refit the chosen degree on every point."""
    if not points or max_degree < 1:
        raise GeometryError("INVALID_FIT_REQUEST")
    dim = len(points[0])
    norm, centre, scale = normalise(points)
    train, test = split_holdout(len(norm))
    candidates = []
    for degree in range(1, max_degree + 1):
        exps = exponents(dim, degree)
        if len(train) < 2 * len(exps) or not test:
            break
        rows = [veronese(norm[i], exps, degree) for i in train]
        values, vectors = _fit(rows)
        coeffs = vectors[0]
        held = sampson(coeffs, exps, [norm[i] for i in test], degree)
        fitted = sampson(coeffs, exps, [norm[i] for i in train], degree)
        candidates.append({"degree": degree, "monomials": len(exps),
                           "holdout_sampson_median": _median(held),
                           "holdout_sampson_rms": _rms(held),
                           "train_sampson_median": _median(fitted)})
    if not candidates:
        raise GeometryError("TOO_FEW_POINTS_FOR_FIT")
    best = min(c["holdout_sampson_rms"] for c in candidates)
    chosen = next(c for c in candidates if c["holdout_sampson_rms"] <= best * DEGREE_SLACK + 1e-15)
    degree = chosen["degree"]
    exps = exponents(dim, degree)
    rows = [veronese(p, exps, degree) for p in norm]
    values, vectors = _fit(rows)
    coeffs = vectors[0]
    # Fix the sign so results are deterministic: largest |coefficient| > 0.
    lead = max(range(len(coeffs)), key=lambda i: (abs(coeffs[i]), -i))
    if coeffs[lead] < 0:
        coeffs = [-c for c in coeffs]
    singular = [sqrt(max(v, 0.0)) for v in values]
    top = singular[-1] or 1.0
    rank = sum(1 for s in singular if s > RANK_TOLERANCE * top)
    distances = sampson(coeffs, exps, norm, degree)
    return {
        "dimension": dim, "degree": degree, "degree_selection": "HOLDOUT_SAMPSON_RMS",
        "candidates": candidates,
        "exponents": [list(e) for e in exps], "coefficients": coeffs,
        "normalisation": {"centre": centre, "scale": scale},
        "algebraic_residual_rms": singular[0],
        "singular_values": singular,
        "numerical_rank": rank, "nullity": len(singular) - rank,
        "spectral_gap": (singular[1] / singular[0]) if len(singular) > 1 and singular[0] > 0 else None,
        "sampson_median": _median(distances), "sampson_rms": _rms(distances),
        "points": len(norm), "holdout_points": len(test),
    }


def _bounds(points, pad):
    dim = len(points[0])
    lo = [min(p[k] for p in points) for k in range(dim)]
    hi = [max(p[k] for p in points) for k in range(dim)]
    for k in range(dim):
        span = (hi[k] - lo[k]) or 1.0
        lo[k] -= pad * span
        hi[k] += pad * span
    return lo, hi


def _value(fit, point):
    c, s = fit["normalisation"]["centre"], fit["normalisation"]["scale"]
    q = [(point[k] - c[k]) / s for k in range(len(point))]
    return evaluate(fit["coefficients"], [tuple(e) for e in fit["exponents"]], q, fit["degree"])[0]


def _cut(a, b, fa, fb):
    t = fa / (fa - fb)
    return [a[k] + t * (b[k] - a[k]) for k in range(len(a))]


def zero_set_2d(fit, points, cells=40, pad=0.1):
    """Marching squares: zero-set segments of a planar fit, in data coordinates."""
    lo, hi = _bounds(points, pad)
    step = [(hi[k] - lo[k]) / cells for k in range(2)]
    grid = [[_value(fit, [lo[0] + i * step[0], lo[1] + j * step[1]]) for j in range(cells + 1)]
            for i in range(cells + 1)]
    segments = []
    for i in range(cells):
        for j in range(cells):
            corners = [(i, j), (i + 1, j), (i + 1, j + 1), (i, j + 1)]
            crossings = []
            for k in range(4):
                (ai, aj), (bi, bj) = corners[k], corners[(k + 1) % 4]
                fa, fb = grid[ai][aj], grid[bi][bj]
                if (fa < 0) != (fb < 0):
                    crossings.append(_cut([lo[0] + ai * step[0], lo[1] + aj * step[1]],
                                          [lo[0] + bi * step[0], lo[1] + bj * step[1]], fa, fb))
            if len(crossings) == 2:
                segments.append(crossings[0] + crossings[1])
            elif len(crossings) == 4:
                segments.append(crossings[0] + crossings[1])
                segments.append(crossings[2] + crossings[3])
    return segments


_TETS = ((0, 5, 1, 6), (0, 1, 2, 6), (0, 2, 3, 6), (0, 3, 7, 6), (0, 7, 4, 6), (0, 4, 5, 6))
_CUBE = ((0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1))


def zero_set_3d(fit, points, cells=14, pad=0.08, max_triangles=6000):
    """Marching tetrahedra: an indexed triangle mesh of a fitted surface.

    Vertices sit on grid edges and are shared between triangles (keyed by
    edge), so the client can compute smooth normals.
    """
    lo, hi = _bounds(points, pad)
    step = [(hi[k] - lo[k]) / cells for k in range(3)]
    n1 = cells + 1

    def pos(i, j, k):
        return [lo[0] + i * step[0], lo[1] + j * step[1], lo[2] + k * step[2]]

    field = [_value(fit, pos(i, j, k)) for i in range(n1) for j in range(n1) for k in range(n1)]

    def gid(i, j, k):
        return (i * n1 + j) * n1 + k

    vertices, index, triangles = [], {}, []

    def vertex(a, b):
        key = (a, b) if a < b else (b, a)
        found = index.get(key)
        if found is None:
            ai, aj, ak = a // (n1 * n1), (a // n1) % n1, a % n1
            bi, bj, bk = b // (n1 * n1), (b // n1) % n1, b % n1
            p = _cut(pos(ai, aj, ak), pos(bi, bj, bk), field[a], field[b])
            found = index[key] = len(vertices)
            vertices.append(p)
        return found

    for i in range(cells):
        for j in range(cells):
            for k in range(cells):
                ids = [gid(i + dx, j + dy, k + dz) for dx, dy, dz in _CUBE]
                signs = [field[g] < 0 for g in ids]
                if all(signs) or not any(signs):
                    continue
                for tet in _TETS:
                    t = [ids[v] for v in tet]
                    inside = [g for g in t if field[g] < 0]
                    outside = [g for g in t if field[g] >= 0]
                    if not inside or not outside:
                        continue
                    if len(inside) == 1 or len(outside) == 1:
                        lone, rest = (inside[0], outside) if len(inside) == 1 else (outside[0], inside)
                        triangles.append([vertex(lone, r) for r in rest])
                    else:
                        a, b = inside
                        c, d = outside
                        q = [vertex(a, c), vertex(a, d), vertex(b, d), vertex(b, c)]
                        triangles.append([q[0], q[1], q[2]])
                        triangles.append([q[0], q[2], q[3]])
                    if len(triangles) > max_triangles:
                        return {"vertices": vertices, "triangles": triangles[:max_triangles], "truncated": True}
    return {"vertices": vertices, "triangles": triangles, "truncated": False}
