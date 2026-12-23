"""A small Vietoris-Rips persistence summary (H0 and H1) of a point cloud.

The cloud is first reduced to at most ``MAX_LANDMARKS`` landmarks by
deterministic farthest-point sampling (starting from the newest point), so
the full 2-skeleton stays small (40 points: 780 edges, 9880 triangles).
Columns are reduced over Z/2 with Python integers as bit sets.

H0 bars say at which scale the landmarks join into one cluster; an H1 bar
(birth, death) is a loop in the cloud that exists between those scales. Long
H1 bars relative to the cloud diameter suggest a cyclic trajectory; on 40
landmarks this is a coarse, descriptive summary only.
"""
from __future__ import annotations

from itertools import combinations
from math import sqrt

MAX_LANDMARKS = 40


def farthest_point_sample(points, count):
    n = len(points)
    if n <= count:
        return list(range(n))
    chosen = [n - 1]
    best = [sum((a - b) ** 2 for a, b in zip(p, points[n - 1])) for p in points]
    while len(chosen) < count:
        nxt = max(range(n), key=lambda i: (best[i], -i))
        chosen.append(nxt)
        q = points[nxt]
        for i, p in enumerate(points):
            d = sum((a - b) ** 2 for a, b in zip(p, q))
            if d < best[i]:
                best[i] = d
    return sorted(chosen)


def rips(points, max_landmarks=MAX_LANDMARKS, top=6):
    picks = farthest_point_sample(points, max_landmarks)
    pts = [points[i] for i in picks]
    n = len(pts)
    if n < 3:
        return {"landmarks": n, "h0": [], "h1": [], "diameter": 0.0}
    dist = [[0.0] * n for _ in range(n)]
    for i, j in combinations(range(n), 2):
        dist[i][j] = dist[j][i] = sqrt(sum((a - b) ** 2 for a, b in zip(pts[i], pts[j])))
    edges = sorted(((dist[i][j], i, j) for i, j in combinations(range(n), 2)))
    edge_index = {(i, j): k for k, (_, i, j) in enumerate(edges)}
    diameter = edges[-1][0]
    # H0 by union-find in filtration order; edges that merge nothing create H1.
    parent = list(range(n))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    h0, creators = [], set()
    for k, (w, i, j) in enumerate(edges):
        a, b = find(i), find(j)
        if a == b:
            creators.add(k)
        else:
            parent[max(a, b)] = min(a, b)
            h0.append(w)
    triangles = sorted((max(dist[i][j], dist[i][k], dist[j][k]), i, j, k)
                       for i, j, k in combinations(range(n), 3))
    pivots = {}
    h1 = []
    for w, i, j, k in triangles:
        col = (1 << edge_index[i, j]) | (1 << edge_index[i, k]) | (1 << edge_index[j, k])
        while col:
            low = col.bit_length() - 1
            other = pivots.get(low)
            if other is None:
                pivots[low] = col
                birth = edges[low][0]
                if low in creators and w > birth:
                    h1.append((birth, w))
                break
            col ^= other
    h1.sort(key=lambda bar: (-(bar[1] - bar[0]), bar[0]))
    longest = h1[0][1] - h1[0][0] if h1 else 0.0
    return {"landmarks": n, "diameter": diameter,
            "h0_deaths": sorted(h0, reverse=True)[:top],
            "h1": [{"birth": b, "death": d, "persistence": d - b} for b, d in h1[:top]],
            "h1_count": len(h1),
            "h1_max_persistence_rel": longest / diameter if diameter > 0 else 0.0}
