"""Words of the hypothesis language read from the footprint: where inside its bars the volume was bought and sold.

Every other word knows the volume of a minute, none at which price it was traded. The bars are the hours of ``footprint_bars``
(``footprint-1H.npz``, since 2020; the finer ones begin in 2023, too late for the search). An hour is known when it is over.
What is said of an hour (up is always the positive side):

    poc        its largest cluster (POC) lies high, not low, in the bar
    dense      how much of the volume sits in the largest cluster, against an even spread
    stacks     levels where buying was three times the selling one level lower, less those where selling was, per level
    edges      takers sold into the lowest quarter more than they bought into the highest one, as part of the volume: both sides were absorbed below
    shift      the POC moved up against the hour before, in parts of the usual height of a bar
    finish     the highest level traded on one side only while the lowest one on both: an unfinished auction below less one above

A word is the mean over the newest quarter (``late``) or the whole window: 8 hours, 4 days or 16 days, as of all other fields.
Written before any of them was tested. The file is made by ``atoms`` and kept as ``footprint-atoms.npz``.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from . import hypothesis_language as hl
from .engine import njit
from .outside import LATE, SCALES, WHOLE

HOUR, RATIO, USUAL = 3_600_000, 3.0, 50
NAMES = ("poc", "dense", "stacks", "edges", "shift", "finish")


@njit(cache=True)
def _hours(ends, buys, sells):
    """Per bar: place of the POC (0 low, 1 high), its share of the volume times the levels, stacks, edges, level of the POC, finish."""
    n = len(ends)
    out = np.full((n, 6), np.nan)
    a = 0
    for i in range(n):
        e = ends[i]
        k = e - a
        total = 0.0
        for q in range(a, e):
            total += buys[q] + sells[q]
        if k >= 4 and total > 0:
            best, at = -1.0, 0
            up = down = low = high = 0.0
            for q in range(k):
                b, s = buys[a + q], sells[a + q]
                if b + s > best:
                    best, at = b + s, q
                if q > 0 and b > 0 and b >= RATIO * sells[a + q - 1]:
                    up += 1
                if q < k - 1 and s > 0 and s >= RATIO * buys[a + q + 1]:
                    down += 1
                if q < k // 4:
                    low += s - b
                if q >= k - k // 4:
                    high += b - s
            above = buys[e - 1] > 0 and sells[e - 1] > 0
            below = buys[a] > 0 and sells[a] > 0
            out[i, 0], out[i, 1], out[i, 2], out[i, 3], out[i, 4] = at / (k - 1), best / total * k, (up - down) / k, (low - high) / total, at
            out[i, 5] = (1.0 if below else 0.0) - (1.0 if above else 0.0)
        a = e
    return out


def hours(z):
    """{name: value of each bar} and the time at which each is known."""
    r, x = z["rows"], _hours(z["ends"], z["buys"].astype("f8"), z["sells"].astype("f8"))
    known, height = r[:, 1].astype("i8"), r[:, 3] - r[:, 4]
    poc = (x[:, 4] + r[:, 9]) * r[:, 10]                                         # price of the POC
    total = np.r_[0, np.cumsum(height)]
    k = np.arange(len(r))
    usual = np.where(k >= USUAL, (total[k] - total[np.maximum(k - USUAL, 0)]) / USUAL, np.nan)
    near = np.r_[False, np.diff(r[:, 0]) == HOUR]                                # a gap is not a move
    with np.errstate(invalid="ignore", divide="ignore"):
        shift = np.where(near, np.r_[np.nan, np.diff(poc)] / usual, np.nan)
    return known, {"poc": x[:, 0] - .5, "dense": np.log(x[:, 1]), "stacks": x[:, 2], "edges": x[:, 3], "shift": np.clip(shift, -5, 5), "finish": x[:, 5]}


def words(z, moments):
    """{word: value at each moment}: the mean over the bars that were over by then; NaN when less than 80 % of them is there."""
    known, x = hours(z)
    out = {}
    for name in NAMES:
        ok = np.isfinite(x[name])
        total, count, t = np.r_[0, np.cumsum(np.where(ok, x[name], 0))], np.r_[0, np.cumsum(ok)], known
        b = np.searchsorted(t, moments, side="right")
        for width in SCALES:
            for part, bars in (("late", LATE), ("whole", WHOLE)):
                n = width * bars // 60
                a = np.searchsorted(t, moments - n * HOUR, side="right")
                k = count[b] - count[a]
                out[f"LADDER.{name}_{part}@{width}"] = np.where(k >= .8 * n, (total[b] - total[a]) / np.maximum(k, 1), np.nan)
    return out


def atoms(directory, m, fill):
    """{word: places}, computed again only when the bars or the moments changed; empty without the bars."""
    from .run_hypotheses import save
    source, target = Path(directory) / "footprint-1H.npz", Path(directory) / "footprint-atoms.npz"
    if not source.exists():
        return {}
    now = str(source.stat().st_mtime_ns)
    if target.exists():
        with np.load(target) as f:
            if str(f["signature"]) == now and np.array_equal(f["fill"], fill):
                return dict(zip(f["words"].tolist(), f["atoms"]))
    with np.load(source) as z:
        out = {w: hl.places(v) for w, v in words(z, m["t"][fill]).items()}
    save(target, lambda p: np.savez(p, signature=now, fill=fill, words=np.array(list(out)), atoms=np.stack(list(out.values()))))
    return out
