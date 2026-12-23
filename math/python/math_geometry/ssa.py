"""Singular spectrum analysis of the trajectory (Hankel) matrix.

A series satisfies a linear recurrence of order r exactly when its L x K
Hankel trajectory matrices have rank r: such series form an algebraic
variety (the determinantal variety of rank-r Hankel matrices). The singular
spectrum shows how close the window is to it; a sum of k real sinusoids has
rank 2k, a linear trend rank 2, an exponential rank 1.
"""
from __future__ import annotations

from math import log, sqrt

from .errors import GeometryError
from .linalg import symmetric_eigen

MAX_EMBEDDING = 48
ENERGY_LEVELS = (0.90, 0.99)
NOISE_FLOOR = 1e-10


def lagged_covariance(x, L):
    """C = X X^T / K of the L x K trajectory matrix, by the sliding update."""
    n = len(x)
    K = n - L + 1
    C = [[0.0] * L for _ in range(L)]
    for j in range(L):
        C[0][j] = sum(x[k] * x[j + k] for k in range(K))
    for i in range(1, L):
        for j in range(i, L):
            C[i][j] = C[i - 1][j - 1] - x[i - 1] * x[j - 1] + x[i - 1 + K] * x[j - 1 + K]
    for i in range(L):
        for j in range(i, L):
            C[i][j] /= K
            C[j][i] = C[i][j]
    return C


def _rank_gap(singular):
    """Index after the largest relative drop among the leading half."""
    top = singular[0]
    best, rank = 0.0, len(singular)
    for i in range(min(len(singular) - 1, max(2, len(singular) // 2))):
        a, b = singular[i], max(singular[i + 1], top * NOISE_FLOOR)
        if a <= top * NOISE_FLOOR:
            break
        ratio = log(a / b)
        if ratio > best:
            best, rank = ratio, i + 1
    return rank, best


def lrr(vectors, L):
    """Linear recurrence x_t = sum_j a_j x_{t-L+j} from leading eigenvectors."""
    pi = [v[L - 1] for v in vectors]
    nu2 = sum(p * p for p in pi)
    if nu2 >= 1.0 - 1e-9:
        return None
    coeffs = [0.0] * (L - 1)
    for p, v in zip(pi, vectors):
        for j in range(L - 1):
            coeffs[j] += p * v[j]
    return [c / (1.0 - nu2) for c in coeffs]


def _lrr_residual(x, coeffs, start, stop):
    L = len(coeffs) + 1
    err = []
    for t in range(max(start, L - 1), stop):
        pred = sum(coeffs[j] * x[t - L + 1 + j] for j in range(L - 1))
        err.append(x[t] - pred)
    return err


def analyze(x, L=None):
    n = len(x)
    if L is None:
        L = min(n // 2, MAX_EMBEDDING)
    if not 4 <= L <= min(MAX_EMBEDDING, n // 2):
        raise GeometryError("INVALID_SSA_WINDOW")
    values, vectors = symmetric_eigen(lagged_covariance(x, L))
    order = list(range(L - 1, -1, -1))
    eig = [max(values[i], 0.0) for i in order]
    vecs = [vectors[i] for i in order]
    singular = [sqrt(v) for v in eig]
    total = sum(eig) or 1.0
    ranks = {}
    acc = 0.0
    levels = list(ENERGY_LEVELS)
    for i, v in enumerate(eig):
        acc += v
        while levels and acc / total >= levels[0] - 1e-12:
            ranks[f"energy_{int(round(levels.pop(0) * 100))}"] = i + 1
    for level in levels:
        ranks[f"energy_{int(round(level * 100))}"] = L
    gap_rank, gap = _rank_gap(singular)
    rank = gap_rank
    coeffs = lrr(vecs[:rank], L)
    rms = sqrt(sum(v * v for v in x) / n) or 1.0
    recurrence = None
    if coeffs is not None:
        insample = _lrr_residual(x, coeffs, 0, n)
        # Pseudo out-of-sample: refit on the first 75 % and score the rest.
        cut = (3 * n) // 4
        holdout = None
        if cut // 2 >= L and n - cut >= 4:
            v2, w2 = symmetric_eigen(lagged_covariance(x[:cut], L))
            lead = [w2[i] for i in range(L - 1, L - 1 - rank, -1)]
            c2 = lrr(lead, L)
            if c2 is not None:
                err = _lrr_residual(x, c2, cut, n)
                holdout = sqrt(sum(e * e for e in err) / len(err)) / rms if err else None
        recurrence = {"order": L - 1, "rank_used": rank, "coefficients": coeffs,
                      "insample_residual_rel": sqrt(sum(e * e for e in insample) / len(insample)) / rms,
                      "holdout_residual_rel": holdout}
    return {"embedding_window": L, "columns": n - L + 1, "singular_values": singular,
            "energy_share": [v / total for v in eig],
            "rank_gap": gap_rank, "gap_log_ratio": gap, "rank_energy": ranks,
            "recurrence": recurrence}
