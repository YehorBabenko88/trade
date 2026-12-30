"""Trades whose take-profit and stop-loss are set by the program at the entry and moved while the trade lives, on one-minute bars.

``simulate`` follows the rules of ``engine`` (stop first within a minute, a minute that opens beyond the stop fills at its open, a
target only when traded through, real costs and funding, one position at a time) and adds:

* ``limit``: an entry by a resting order at its own price and the maker fee; it can lose, never win, in the minute that fills it;
* ``even``: once the price was ``risk`` (the distance of the first stop) in favour, the stop moves to the entry plus the costs;
* ``trail``: from then on the stop follows ``risk`` behind the best price. Both act from the next minute on, and only when the
  market is still on the right side of the new stop;
* ``cut``: the row at whose open the trade is given up at market (-1: never).
"""
from __future__ import annotations

import numpy as np

from . import engine
from .engine import njit

ROUND = .0015                          # what the moved stop must cover: both market orders


@njit(cache=True)
def _run(t, o, h, l, c, fund, idx, px, rests, side, sl, tp, hold, cut, even, trail, taker, maker, slip):
    n, m = len(t), len(idx)
    out = np.full((m, 10), np.nan)
    free = -1
    for k in range(m):
        i, s, p, stop, goal = idx[k], side[k], px[k], sl[k], tp[k]
        if i >= n or i < free or not (p - stop) * s > 0:
            continue
        risk, paid, best, worst = (p - stop) * s, 0.0, 0.0, 0.0
        j, reason, out_px = i, 0, p
        while True:
            if j > i and t[j] - t[j - 1] != 60000:
                reason, out_px, j = 4, c[j - 1], j - 1
                break
            if j > i and fund[j] == fund[j]:
                paid += s * fund[j] * o[j] / p
            top, low = (h[j], l[j]) if s > 0 else (l[j], h[j])
            if j > i and (o[j] - stop) * s <= 0:
                reason, out_px = 2, o[j]
            elif j > i and j == cut[k]:
                reason, out_px = 3, o[j]
            elif (low - stop) * s <= 0:
                reason, out_px = 2, stop
            elif goal == goal and (top - goal) * s > 0 and not (rests[k] and j == i):
                reason, out_px = 1, goal
            elif j - i + 1 >= hold[k] or j == n - 1:
                reason, out_px = 3, c[j]
            if reason:
                gain = (out_px - p) * s
                best, worst = max(best, gain), min(worst, gain)
                break
            if not (rests[k] and j == i):
                best = max(best, (top - p) * s)
            worst = min(worst, (low - p) * s)
            if (even or trail) and best >= risk:
                new = p * (1 + s * 0.0015)
                if trail:
                    other = p + s * (best - risk)
                    if not even or (other - new) * s > 0:
                        new = other
                if (new - stop) * s > 0 and (c[j] - new) * s > 0:
                    stop = new
            j += 1
        free = j + 1
        gross = (out_px / p - 1) * s
        cost = (maker if rests[k] else taker + slip) + (maker if reason == 1 else taker + slip) * out_px / p + paid
        out[k, 0], out[k, 1], out[k, 2], out[k, 3] = i, j, s, reason
        out[k, 4], out[k, 5], out[k, 6], out[k, 7], out[k, 8], out[k, 9] = gross, gross - cost, paid, best / p, worst / p, stop
    return out


@njit(cache=True)
def fills(h, l, first, until, side, price):
    """The first minute of [first, until) that trades THROUGH a resting order, or -1."""
    out = np.full(len(first), -1)
    for k in range(len(first)):
        for j in range(max(first[k], 0), min(len(h), until[k])):
            if (l[j] < price[k]) if side[k] > 0 else (h[j] > price[k]):
                out[k] = j
                break
    return out


def simulate(m, idx, price, rests, side, stop, target, hold, cut=None, even=False, trail=False, costs=engine.COSTS):
    """(Trades, last stop of each). ``idx`` ascending; a NaN ``stop`` opens nothing, a NaN ``target`` is none."""
    idx = np.asarray(idx, "i8")
    if (np.diff(idx) < 0).any():
        raise ValueError("signals must be in order")
    n = len(idx)
    stop = np.where(engine.unbroken(m["t"], np.minimum(idx, len(m["t"]) - 1)), stop, np.nan)
    hold = np.broadcast_to(np.asarray(hold, "i8"), n)
    r = _run(m["t"], m["o"], m["h"], m["l"], m["c"], m["funding"], idx, np.asarray(price, "f8"), np.broadcast_to(np.asarray(rests, "?"), n), np.asarray(side, "i8"), stop, np.asarray(target, "f8"), hold,
             np.full(n, -1) if cut is None else np.asarray(cut, "i8"), even, trail, costs.taker, costs.maker, costs.slip_bps / 1e4)
    ok = np.isfinite(r[:, 0])
    r, k = r[ok], np.flatnonzero(ok)
    p = np.asarray(price, "f8")[k]
    return engine.Trades(r[:, 0].astype("i8"), r[:, 1].astype("i8"), r[:, 2].astype("i8"), r[:, 3].astype("i8"), r[:, 4], r[:, 5], r[:, 6], r[:, 7], r[:, 8], k,
                         np.abs(stop[k] / p - 1), np.abs(np.asarray(target, "f8")[k] / p - 1), hold[k]), r[:, 9]


def reread(m, i, price, rests, s, stop, goal, hold, cut, even, trail, costs=engine.COSTS):
    """(exit row, reason, exit price, net) of one trade, read from the minutes as lists: another way to the same answer."""
    first, end = i, min(len(m["t"]) - 1, i + hold - 1)
    risk = abs(price - stop)
    gone = np.flatnonzero(np.diff(m["t"][i:end + 1]) != 60_000)
    hole = i + int(gone[0]) if len(gone) else None
    last = end if hole is None else hole
    fav, adv = (m["h"], m["l"]) if s > 0 else (-m["l"], -m["h"])
    O, C, P, S, G = m["o"][i:last + 1] * s, m["c"][i:last + 1] * s, price * s, stop * s, goal * s
    fav, adv = fav[i:last + 1], adv[i:last + 1]
    peak = np.maximum.accumulate(np.r_[P if rests else fav[0], fav[1:]])
    level = np.full(len(O), S)                                                   # the stop at the start of each minute
    if even or trail:
        wish = np.full(len(O), -np.inf)
        if even:
            wish = np.maximum(wish, P + abs(price) * ROUND)
        if trail:
            wish = np.maximum(wish, peak - risk)
        wish = np.where((np.maximum(peak, P) - P >= risk) & (C > wish), wish, -np.inf)
        level = np.maximum(S, np.r_[S, np.maximum.accumulate(wish)[:-1]])
    lost = adv <= level
    lost[1:] |= O[1:] <= level[1:]
    won = fav > G
    if rests:
        won[0] = False
    events = [(int(np.argmax(lost)), 0)] if lost.any() else []
    if won.any():
        events.append((int(np.argmax(won)), 2))
    if cut > i and cut <= last:
        events.append((cut - i, 1))
    if events:
        q, kind = min(events)
        if kind == 0 and cut == i + q and not O[q] <= level[q]:                  # given up at the open, before the low of that minute
            kind = 1
        out = {0: min(level[q], O[q]) if q else level[q], 1: O[q], 2: G}[kind] * s
        reason = {0: engine.SL, 1: engine.TIME, 2: engine.TP}[kind]
    else:
        q, out, reason = last - i, m["c"][last], engine.TIME if hole is None else engine.GAP
    f = m["funding"][first + 1:i + q + 1]
    paid = s * float(np.nansum(f * m["o"][first + 1:i + q + 1])) / price
    slip = costs.slip_bps / 1e4
    fee = (costs.maker if rests else costs.taker + slip) + (costs.maker if reason == engine.TP else costs.taker + slip) * out / price
    return i + q, reason, out, (out / price - 1) * s - fee - paid
