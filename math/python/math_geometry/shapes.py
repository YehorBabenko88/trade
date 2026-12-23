"""Simple shapes on the price path: swings, hulls, circles, conics, lines.

Coordinates are normalised to the unit square (time 0..1 over the window,
price 0..1 over its range). Every shape therefore depends on that scaling
choice: a "circle" here is a circle in the chart's aspect, not a market
invariant. A swing point at index i is confirmed only once ``order`` later
closes exist, so the newest ``order`` closes of a window never contain one.
"""
from __future__ import annotations

from math import atan2, cos, degrees, pi, sin, sqrt

from .algebraic import fit_implicit
from .errors import GeometryError
from .linalg import solve


def unit_square(closes):
    n = len(closes)
    lo, hi = min(closes), max(closes)
    span = hi - lo
    if span <= 0:
        raise GeometryError("FLAT_PRICE_WINDOW")
    return [[i / (n - 1), (c - lo) / span] for i, c in enumerate(closes)], lo, span


def swings(closes, order):
    """Confirmed fractal swing highs/lows: (index, kind)."""
    out = []
    n = len(closes)
    for i in range(order, n - order):
        window = closes[i - order:i + order + 1]
        c = closes[i]
        if c == max(window) and window.index(c) == order:
            out.append((i, "high"))
        elif c == min(window) and window.index(c) == order:
            out.append((i, "low"))
    return out


def convex_hull(points):
    """Andrew's monotone chain; counter-clockwise, no repeated end point."""
    pts = sorted(set(map(tuple, points)))
    if len(pts) < 3:
        return [list(p) for p in pts]

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return [list(p) for p in lower[:-1] + upper[:-1]]


def polygon_area(poly):
    return abs(sum(poly[i][0] * poly[(i + 1) % len(poly)][1] - poly[(i + 1) % len(poly)][0] * poly[i][1]
                   for i in range(len(poly)))) / 2.0


def fit_circle(points, iterations=20):
    """Kasa algebraic fit refined by Gauss-Newton on geometric distance."""
    if len(points) < 3:
        raise GeometryError("TOO_FEW_POINTS_FOR_CIRCLE")
    # x^2 + y^2 + D x + E y + F = 0, least squares.
    A = [[0.0] * 3 for _ in range(3)]
    b = [0.0] * 3
    for x, y in points:
        row = (x, y, 1.0)
        rhs = -(x * x + y * y)
        for i in range(3):
            b[i] += row[i] * rhs
            for j in range(3):
                A[i][j] += row[i] * row[j]
    D, E, F = solve(A, b)
    cx, cy = -D / 2, -E / 2
    r = sqrt(max(cx * cx + cy * cy - F, 1e-18))
    for _ in range(iterations):
        J = [[0.0] * 3 for _ in range(3)]
        g = [0.0] * 3
        for x, y in points:
            dx, dy = x - cx, y - cy
            d = sqrt(dx * dx + dy * dy) or 1e-12
            res = d - r
            row = (-dx / d, -dy / d, -1.0)
            for i in range(3):
                g[i] -= row[i] * res
                for j in range(3):
                    J[i][j] += row[i] * row[j]
        for i in range(3):
            J[i][i] *= 1.0 + 1e-9
        try:
            step = solve(J, g)
        except GeometryError:
            break
        cx, cy, r = cx + step[0], cy + step[1], abs(r + step[2])
        if max(abs(s) for s in step) < 1e-12:
            break
    residuals = [sqrt((x - cx) ** 2 + (y - cy) ** 2) - r for x, y in points]
    rms = sqrt(sum(e * e for e in residuals) / len(residuals))
    angles = sorted(atan2(y - cy, x - cx) for x, y in points)
    gaps = [angles[i + 1] - angles[i] for i in range(len(angles) - 1)] + [angles[0] + 2 * pi - angles[-1]]
    return {"centre": [cx, cy], "radius": r, "residual_rms": rms,
            "residual_rel": rms / r if r > 0 else None,
            "arc_degrees": degrees(2 * pi - max(gaps)), "points": len(points)}


def conic_summary(fit):
    """Type and (for ellipses) centre/axes of a degree-2 implicit fit, mapped
    back from normalised to unit-square coordinates."""
    if fit["degree"] != 2:
        return {"type": "NOT_A_CONIC", "degree": fit["degree"]}
    coef = dict(zip((tuple(e) for e in fit["exponents"]), fit["coefficients"]))
    a, b, c = coef.get((2, 0), 0.0), coef.get((1, 1), 0.0), coef.get((0, 2), 0.0)
    d, e, f = coef.get((1, 0), 0.0), coef.get((0, 1), 0.0), coef.get((0, 0), 0.0)
    disc = b * b - 4 * a * c
    scale = max(abs(a), abs(b), abs(c)) or 1.0
    if abs(disc) <= 1e-9 * scale * scale:
        kind = "PARABOLA"
    elif disc < 0:
        kind = "ELLIPSE"
    else:
        kind = "HYPERBOLA"
    out = {"type": kind, "discriminant": disc}
    if kind == "ELLIPSE" and a + c < 0:
        a, b, c, d, e, f = -a, -b, -c, -d, -e, -f  # make the quadratic form positive definite
    if kind == "ELLIPSE":
        det = 4 * a * c - b * b
        x0 = (b * e - 2 * c * d) / det
        y0 = (b * d - 2 * a * e) / det
        value = a * x0 * x0 + b * x0 * y0 + c * y0 * y0 + d * x0 + e * y0 + f
        tr = a + c
        root = sqrt(max((a - c) ** 2 + b * b, 0.0))
        l1, l2 = (tr + root) / 2, (tr - root) / 2
        if value != 0 and -value / l1 > 0 and -value / l2 > 0:
            s = fit["normalisation"]["scale"]
            centre = fit["normalisation"]["centre"]
            axes = sorted((sqrt(-value / l1) * s, sqrt(-value / l2) * s), reverse=True)
            out.update(centre=[x0 * s + centre[0], y0 * s + centre[1]], semi_axes=axes,
                       # The major axis follows the smaller eigenvalue of the form,
                       # perpendicular to 0.5*atan2(b, a-c).
                       angle_degrees=(degrees(0.5 * atan2(b, a - c)) + 90.0) % 180.0,
                       axis_ratio=axes[1] / axes[0] if axes[0] > 0 else None)
        else:
            out["type"] = "IMAGINARY_ELLIPSE"
    return out


def line_fit(points):
    n = len(points)
    if n < 2:
        return None
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    sxx = sum((p[0] - mx) ** 2 for p in points)
    if sxx <= 0:
        return None
    slope = sum((p[0] - mx) * (p[1] - my) for p in points) / sxx
    intercept = my - slope * mx
    ss = sum((p[1] - my) ** 2 for p in points)
    res = sum((p[1] - (slope * p[0] + intercept)) ** 2 for p in points)
    return {"slope": slope, "intercept": intercept, "points": n,
            "r2": 1 - res / ss if ss > 0 else None, "residual_rms": sqrt(res / n)}


def pencil(anchor, others, cloud, tolerance):
    """Lines from the newest swing ``anchor`` to each earlier swing, with how
    many swing points each line touches (|distance| <= tolerance)."""
    lines = []
    for other in others:
        dx = anchor[0] - other[0]
        if dx <= 0:
            continue
        slope = (anchor[1] - other[1]) / dx
        norm = sqrt(1 + slope * slope)
        touches = sum(1 for p in cloud
                      if abs(p[1] - (anchor[1] + slope * (p[0] - anchor[0]))) / norm <= tolerance)
        lines.append({"from": other, "to": anchor, "slope": slope, "touches": touches})
    lines.sort(key=lambda line: (-line["touches"], abs(line["slope"])))
    return lines


def analyze(closes, order=None):
    n = len(closes)
    order = order or max(2, n // 30)
    pts, lo, span = unit_square(closes)
    marks = swings(closes, order)
    highs = [pts[i] for i, kind in marks if kind == "high"]
    lows = [pts[i] for i, kind in marks if kind == "low"]
    swing_pts = [pts[i] for i, _ in marks]
    hull = convex_hull(pts)
    out = {"coordinates": "UNIT_SQUARE", "price_low": lo, "price_span": span, "swing_order": order,
           "confirmed_until_index": n - 1 - order, "path": pts,
           "swings": [{"index": i, "kind": kind, "x": pts[i][0], "y": pts[i][1]} for i, kind in marks],
           "hull": {"vertices": hull, "area": polygon_area(hull) if len(hull) >= 3 else 0.0},
           "swing_hull": None, "circle": None, "conic": None,
           "support": line_fit(lows), "resistance": line_fit(highs), "pencil": None}
    if len(swing_pts) >= 3:
        sh = convex_hull(swing_pts)
        out["swing_hull"] = {"vertices": sh, "area": polygon_area(sh) if len(sh) >= 3 else 0.0}
        try:
            out["circle"] = fit_circle(swing_pts)
        except GeometryError:
            out["circle"] = None
    if len(swing_pts) >= 6:
        try:
            fit = fit_implicit(swing_pts, 2) if len(swing_pts) >= 24 else _conic_only(swing_pts)
            out["conic"] = {"coefficients": fit["coefficients"], "exponents": fit["exponents"],
                            "normalisation": fit["normalisation"], "sampson_rms": fit["sampson_rms"],
                            **conic_summary(fit)}
        except GeometryError:
            out["conic"] = None
    tolerance = 0.02
    if len(highs) >= 2:
        out["pencil"] = {"kind": "highs", "tolerance": tolerance,
                         "lines": pencil(highs[-1], highs[:-1], swing_pts, tolerance)[:6]}
    return out


def _conic_only(points):
    """Degree-2 implicit fit without the held-out degree search (few points)."""
    from .algebraic import exponents, normalise, sampson, veronese, _rms
    from .linalg import gram, symmetric_eigen
    norm, centre, scale = normalise(points)
    exps = exponents(2, 2)
    values, vectors = symmetric_eigen(gram([veronese(p, exps, 2) for p in norm]))
    coeffs = vectors[0]
    return {"degree": 2, "exponents": [list(e) for e in exps], "coefficients": coeffs,
            "normalisation": {"centre": centre, "scale": scale},
            "sampson_rms": _rms(sampson(coeffs, exps, norm, 2))}


def ellipse_points(conic, count=96):
    """Sample an ellipse summary as a closed polyline (unit-square coords)."""
    if not conic or conic.get("type") != "ELLIPSE":
        return []
    (cx, cy), (a, b), ang = conic["centre"], conic["semi_axes"], conic["angle_degrees"] * pi / 180
    return [[cx + a * cos(t) * cos(ang) - b * sin(t) * sin(ang),
             cy + a * cos(t) * sin(ang) + b * sin(t) * cos(ang)]
            for t in (2 * pi * k / count for k in range(count + 1))]
