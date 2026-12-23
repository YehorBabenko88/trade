"""Small dense linear algebra in pure Python (stdlib only).

Math's core distribution has no numerical dependencies, so the geometry
module ships its own symmetric eigensolver: Householder tridiagonalisation
followed by the implicit QL algorithm (the EISPACK ``tred2``/``tql2`` pair as
published in JAMA). Matrices are lists of row lists. Sizes are bounded by the
callers (at most ~64x64), so the O(n^3) cost stays in milliseconds.
"""
from __future__ import annotations

from math import hypot, sqrt

from .errors import GeometryError

EPS = 2.0 ** -52


def symmetric_eigen(matrix):
    """Eigenvalues (ascending) and eigenvectors of a real symmetric matrix.

    Returns ``(values, vectors)`` where ``vectors[k]`` is the unit eigenvector
    of ``values[k]``. Raises :class:`GeometryError` if QL does not converge.
    """
    n = len(matrix)
    if n == 0:
        return [], []
    v = [[float(matrix[i][j]) for j in range(n)] for i in range(n)]
    d = [0.0] * n
    e = [0.0] * n
    _tred2(v, d, e, n)
    _tql2(v, d, e, n)
    vectors = [[v[i][k] for i in range(n)] for k in range(n)]
    return d, vectors


def _tred2(V, d, e, n):
    for j in range(n):
        d[j] = V[n - 1][j]
    for i in range(n - 1, 0, -1):
        scale = 0.0
        h = 0.0
        for k in range(i):
            scale += abs(d[k])
        if scale == 0.0:
            e[i] = d[i - 1]
            for j in range(i):
                d[j] = V[i - 1][j]
                V[i][j] = 0.0
                V[j][i] = 0.0
        else:
            for k in range(i):
                d[k] /= scale
                h += d[k] * d[k]
            f = d[i - 1]
            g = sqrt(h)
            if f > 0:
                g = -g
            e[i] = scale * g
            h -= f * g
            d[i - 1] = f - g
            for j in range(i):
                e[j] = 0.0
            for j in range(i):
                f = d[j]
                V[j][i] = f
                g = e[j] + V[j][j] * f
                for k in range(j + 1, i):
                    g += V[k][j] * d[k]
                    e[k] += V[k][j] * f
                e[j] = g
            f = 0.0
            for j in range(i):
                e[j] /= h
                f += e[j] * d[j]
            hh = f / (h + h)
            for j in range(i):
                e[j] -= hh * d[j]
            for j in range(i):
                f = d[j]
                g = e[j]
                for k in range(j, i):
                    V[k][j] -= f * e[k] + g * d[k]
                d[j] = V[i - 1][j]
                V[i][j] = 0.0
        d[i] = h
    for i in range(n - 1):
        V[n - 1][i] = V[i][i]
        V[i][i] = 1.0
        h = d[i + 1]
        if h != 0.0:
            for k in range(i + 1):
                d[k] = V[k][i + 1] / h
            for j in range(i + 1):
                g = 0.0
                for k in range(i + 1):
                    g += V[k][i + 1] * V[k][j]
                for k in range(i + 1):
                    V[k][j] -= g * d[k]
        for k in range(i + 1):
            V[k][i + 1] = 0.0
    for j in range(n):
        d[j] = V[n - 1][j]
        V[n - 1][j] = 0.0
    V[n - 1][n - 1] = 1.0
    e[0] = 0.0


def _tql2(V, d, e, n):
    for i in range(1, n):
        e[i - 1] = e[i]
    e[n - 1] = 0.0
    f = 0.0
    tst1 = 0.0
    budget = 60 * n + 60
    for l in range(n):
        tst1 = max(tst1, abs(d[l]) + abs(e[l]))
        m = l
        while m < n - 1 and abs(e[m]) > EPS * tst1:
            m += 1
        if m > l:
            while True:
                budget -= 1
                if budget < 0:
                    raise GeometryError("EIGEN_NOT_CONVERGED")
                g = d[l]
                p = (d[l + 1] - g) / (2.0 * e[l])
                r = hypot(p, 1.0)
                if p < 0:
                    r = -r
                d[l] = e[l] / (p + r)
                d[l + 1] = e[l] * (p + r)
                dl1 = d[l + 1]
                h = g - d[l]
                for i in range(l + 2, n):
                    d[i] -= h
                f += h
                p = d[m]
                c = c2 = c3 = 1.0
                el1 = e[l + 1]
                s = s2 = 0.0
                for i in range(m - 1, l - 1, -1):
                    c3 = c2
                    c2 = c
                    s2 = s
                    g = c * e[i]
                    h = c * p
                    r = hypot(p, e[i])
                    e[i + 1] = s * r
                    s = e[i] / r
                    c = p / r
                    p = c * d[i] - s * g
                    d[i + 1] = h + s * (c * g + s * d[i])
                    for k in range(n):
                        row = V[k]
                        h = row[i + 1]
                        row[i + 1] = s * row[i] + c * h
                        row[i] = c * row[i] - s * h
                p = -s * s2 * c3 * el1 * e[l] / dl1
                e[l] = s * p
                d[l] = c * p
                if abs(e[l]) <= EPS * tst1:
                    break
        d[l] += f
        e[l] = 0.0
    for i in range(n - 1):
        k = i
        p = d[i]
        for j in range(i + 1, n):
            if d[j] < p:
                k = j
                p = d[j]
        if k != i:
            d[k] = d[i]
            d[i] = p
            for row in V:
                row[i], row[k] = row[k], row[i]


def gram(rows):
    """``R^T R / len(rows)`` of a list of equal-length feature rows."""
    m = len(rows[0])
    acc = [[0.0] * m for _ in range(m)]
    for row in rows:
        for i in range(m):
            ri = row[i]
            if ri == 0.0:
                continue
            target = acc[i]
            for j in range(i, m):
                target[j] += ri * row[j]
    n = float(len(rows))
    for i in range(m):
        for j in range(i, m):
            acc[i][j] /= n
            acc[j][i] = acc[i][j]
    return acc


def solve(matrix, rhs):
    """Gaussian elimination with partial pivoting; GeometryError if singular."""
    n = len(matrix)
    a = [list(map(float, matrix[i])) + [float(rhs[i])] for i in range(n)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[pivot][col]) < 1e-300:
            raise GeometryError("SINGULAR_SYSTEM")
        a[col], a[pivot] = a[pivot], a[col]
        inv = 1.0 / a[col][col]
        for r in range(col + 1, n):
            factor = a[r][col] * inv
            if factor:
                row, top = a[r], a[col]
                for c in range(col, n + 1):
                    row[c] -= factor * top[c]
    out = [0.0] * n
    for r in range(n - 1, -1, -1):
        s = a[r][n] - sum(a[r][c] * out[c] for c in range(r + 1, n))
        out[r] = s / a[r][r]
    return out
