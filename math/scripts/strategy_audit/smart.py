"""Smart money structure of closed bars: swings, breaks, sweeps, order blocks, imbalances. No trades, no results.

Everything about bar ``i`` is known at its close and uses bars up to ``i`` only:

* SWING: extreme of a bar above (below) two bars on each side; known two bars later;
* BREAK of the last known swing by a close: ``BOS`` with the trend, ``CHOCH`` when it turns it. A swing breaks once;
* SWEEP: the wick passes the last known swing, the close does not; once per swing. ``equal``: one of the four swings
  before it on the same side lies within ``EQUAL`` ATR (equal highs or lows, a pool of stops);
* ORDER BLOCK: on a break whose body is at least ``IMPULSE`` ATR, the last opposite bar between the swing and the break,
  whole range. ``fvg``: the move left an imbalance; ``swept``: the other side was swept at most ``RECENT`` bars before;
* FVG (imbalance, price gap): the wicks of bars ``i-2`` and ``i`` do not meet, at least ``GAP`` ATR apart.

ATR is the mean true range of the 20 bars before ``i``. terminan/static/smart_money.js follows the same rules on the
candles of a chart; ``tests/fixtures/smart_money.json`` holds both to the same answer.
"""
from __future__ import annotations

import numpy as np

from . import levels as lv
from .engine import njit

IMPULSE, EQUAL, RECENT, GAP = .8, .1, 24, .1
SWING_HIGH, SWING_LOW, BOS, CHOCH, SWEEP, OB, FVG = range(7)
KINDS = ("SWING_HIGH", "SWING_LOW", "BOS", "CHOCH", "SWEEP", "OB", "FVG")
FIELDS = ("bar", "kind", "side", "low", "high", "origin", "fvg", "swept", "equal", "stop")


@njit(cache=True)
def _put(out, k, bar, kind, side, low, high, origin, fvg, swept, equal, stop):
    out[k, 0], out[k, 1], out[k, 2], out[k, 3], out[k, 4] = bar, kind, side, low, high
    out[k, 5], out[k, 6], out[k, 7], out[k, 8], out[k, 9] = origin, fvg, swept, equal, stop
    return k + 1


@njit(cache=True)
def _scan(o, h, l, c, atr, out, trend, top, low):
    n, k = len(c), 0
    P = np.full((2, 5), np.nan)                 # prices of the last five swings, newest first; [high, low]
    at = np.full(2, -1)
    broken, swept = np.ones(2, np.bool_), np.ones(2, np.bool_)
    last_sweep = np.full(2, -10 ** 9)            # by the side of the trade it suggests: [long, short]
    now = 0
    for i in range(n):
        a = atr[i - 1] if i else np.nan
        for d in range(2):                       # 0: the high, a break is long; 1: the low
            s = 1 if d == 0 else -1
            p = P[d, 0]
            if at[d] < 0 or broken[d] or not a > 0:
                continue
            far = h[i] if s > 0 else l[i]
            if (c[i] - p) * s > 0:
                broken[d] = True
                kind = CHOCH if now == -s else BOS
                now = s
                stop = P[1 - d, 0]
                k = _put(out, k, i, kind, s, p, p, at[d], 0, 0, 0, stop)
                if (c[i] - o[i]) * s >= IMPULSE * a:
                    q = i - 1
                    while q >= at[d] and (c[q] - o[q]) * s >= 0:
                        q -= 1
                    if q >= at[d]:
                        gap = 0
                        for j in range(max(q + 1, 2), i + 1):
                            if ((l[j] - h[j - 2]) if s > 0 else (l[j - 2] - h[j])) >= GAP * a:
                                gap = 1
                        k = _put(out, k, i, OB, s, l[q], h[q], q, gap, 1 if i - last_sweep[d] <= RECENT else 0, 0, l[q] if s > 0 else h[q])
            elif not swept[d] and (far - p) * s > 0:
                swept[d] = True
                same = 0
                for j in range(1, 5):
                    if abs(P[d, j] - p) <= EQUAL * a:
                        same = 1
                last_sweep[1 - d] = i
                k = _put(out, k, i, SWEEP, -s, p, p, at[d], 0, 0, same, far)
        if i >= 2 and a > 0:
            if l[i] - h[i - 2] >= GAP * a:
                k = _put(out, k, i, FVG, 1, h[i - 2], l[i], i - 2, 1, 0, 0, l[i - 2])
            elif l[i - 2] - h[i] >= GAP * a:
                k = _put(out, k, i, FVG, -1, h[i], l[i - 2], i - 2, 1, 0, 0, h[i - 2])
        if i >= 4:
            j = i - 2
            if h[j] > h[j - 1] and h[j] > h[j - 2] and h[j] > h[i - 1] and h[j] > h[i]:
                P[0, 1:] = P[0, :-1].copy()
                P[0, 0], at[0], broken[0], swept[0] = h[j], j, False, False
                k = _put(out, k, i, SWING_HIGH, 1, h[j], h[j], j, 0, 0, 0, h[j])
            if l[j] < l[j - 1] and l[j] < l[j - 2] and l[j] < l[i - 1] and l[j] < l[i]:
                P[1, 1:] = P[1, :-1].copy()
                P[1, 0], at[1], broken[1], swept[1] = l[j], j, False, False
                k = _put(out, k, i, SWING_LOW, -1, l[j], l[j], j, 0, 0, 0, l[j])
        trend[i], top[i], low[i] = now, P[0, 0], P[1, 0]
    return k


def structure(b):
    """(events as a dict of columns ``FIELDS``, per bar: trend, last swing high, last swing low, ATR)."""
    n = len(b["c"])
    if n < 25:
        raise ValueError("at least 25 bars")
    atr = lv.atr(b)
    out = np.empty((7 * n, len(FIELDS)))
    trend, top, low = np.zeros(n, "i1"), np.full(n, np.nan), np.full(n, np.nan)
    k = _scan(b["o"], b["h"], b["l"], b["c"], atr, out, trend, top, low)
    ev = {f: out[:k, j] if f in ("low", "high", "stop") else out[:k, j].astype("i8") for j, f in enumerate(FIELDS)}
    return ev, {"trend": trend, "top": top, "bottom": low, "atr": atr}
