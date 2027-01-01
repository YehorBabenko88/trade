"""From 1,000 to 1,000,000 in at most ten trades: how often would it have worked?

    python -m strategy_audit.million <directory>        (million.json)

Written before any result was looked at. Simulation only.

The whole account is the margin of every trade (isolated). A trade ends when the account, after the fees of both orders and the
funding paid, is ``M`` times as large, or when the position is liquidated: then the margin is gone and the attempt is over.
``k`` wins in a row are needed, M = 1000 ** (1 / k), for k = 10, 5, 3, 2, 1.

Without an edge the chance cannot exceed 1 in 1000, whatever the leverage, the order or the size of the trades: a fair game does
not change the mean of the account. Costs make it smaller, an edge larger. So the question is which plan has the largest chance,
and whether that holds in years that the choice did not see.

LEVERAGES 2 to 100; DIRECTIONS: long, short, a coin, with the move of the last 30 days, with that of the last 24 hours, against a
burst after a calm (``phase_sphere.explosions``, the strongest directional regularity found so far). A new attempt starts every four
hours (bursts: at each burst); the next trade of an attempt opens at the first such moment after the last one closed.
CHOICE: the plan with the most successes, then the most wins per trade, among attempts whose trades all began before 2024 and
ended before it; it is then looked at on attempts that began in 2024 or later. An attempt that the data cut short counts as neither.
Attempts overlap, so thousands of starts are only a few independent ones: ``independent`` counts those that follow each other.
Order sizes at the end (a million times the leverage) would move the market; that is not charged.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

from . import data, engine, evaluate

try:
    from numba import njit
except ImportError:                                                     # pragma: no cover
    def njit(*args, **kw):
        return args[0] if args and callable(args[0]) else (lambda f: f)

LEVERAGES, WINS = (2, 3, 5, 10, 20, 50, 100), (10, 5, 3, 2, 1)
DIRECTIONS = ("LONG", "SHORT", "COIN", "MONTH", "DAY", "BURST")
GOAL, STEP, MAINTENANCE, SPLIT, BLOCK = 1000.0, 240, .005, "2024-01-01", 480


@njit(cache=True)
def outcomes(o, h, l, fund, idx, side, lev, goal, taker, maker, slip, mm, high=None, low=None, first=0):
    """Per entry: (won 1 / liquidated 0 / cut short by the data -1, row of the end). Inside a minute the liquidation comes first.
    ``high``, ``low``: extremes of blocks of ``BLOCK`` minutes from row ``first``, funding only at their first minutes; a block that
    touches nothing is passed at once."""
    won, end = np.full(len(idx), -1, np.int64), np.full(len(idx), len(o) - 1, np.int64)
    for a in range(len(idx)):
        i, s = idx[a], side[a]
        if s == 0:
            continue
        px, paid = o[i], 0.0                                            # account per unit of margin: 1 + lev * (move - costs - paid)
        j = i - 1
        while j + 1 < len(o):
            j += 1
            if j > i and fund[j] == fund[j]:
                paid += s * fund[j] * o[j] / px
            # liquidated where what is left covers only the maintenance margin; won where the account nets the goal
            lose = -(1 / lev - mm - taker - slip - paid)
            win = (goal - 1) / lev + taker + slip + maker * (1 + (goal - 1) / lev) + paid
            if high is not None and low is not None and j >= first and (j - first) % BLOCK == 0 and (j - first) // BLOCK < len(high):
                b = (j - first) // BLOCK
                if (((low[b] if s > 0 else high[b]) / px - 1) * s > lose) and (((high[b] if s > 0 else low[b]) / px - 1) * s <= win):
                    j += BLOCK - 1
                    continue
            worst = ((l[j] if s > 0 else h[j]) / px - 1) * s
            best = ((h[j] if s > 0 else l[j]) / px - 1) * s
            if worst <= lose:
                won[a], end[a] = 0, j
                break
            if best > win:
                won[a], end[a] = 1, j
                break
    return won, end


def attempts(idx, won, end, k):
    """Per start: (1 reached, 0 ruined, -1 cut short; wins made; row of the end)."""
    after = np.searchsorted(idx, end, side="right")                    # the first entry after the end of each trade
    n = len(idx)
    state, wins, last = np.full(n, -1), np.zeros(n, "i8"), np.full(n, -1, "i8")
    at, alive = np.arange(n), np.ones(n, bool)
    for step in range(k):
        live = np.flatnonzero(alive)
        w = won[at[live]]
        last[live] = end[at[live]]
        state[live[w == 0]] = 0
        good = live[w == 1]
        wins[good] += 1
        alive[:] = False
        if step == k - 1:
            state[good] = 1
            break
        nxt = after[at[good]]
        ok = nxt < n
        at[good[ok]] = nxt[ok]
        alive[good[ok]] = True
    return state, wins, last


def independent(idx, state, last):
    """Attempts that follow each other without overlap: (their number, successes)."""
    free, n, good = -1, 0, 0
    for i, s, e in zip(idx, state, last):
        if i > free and s >= 0:
            n, good, free = n + 1, good + int(s == 1), e
    return n, good


def entries(m):
    """{direction: (rows of the fills, sides)}; a side is known at the close of the minute before."""
    c, n = m["c"], len(m["t"])
    grid = np.arange(43_200 + 1, n - 1, STEP)
    ahead = lambda w: np.sign(c[grid - 1] - c[grid - 1 - w]).astype("i8")                     # noqa: E731
    out = {"LONG": (grid, np.ones(len(grid), "i8")), "SHORT": (grid, -np.ones(len(grid), "i8")),
           "COIN": (grid, np.random.default_rng(0).choice([-1, 1], len(grid)).astype("i8")), "MONTH": (grid, ahead(43_200)), "DAY": (grid, ahead(1440))}
    from math_backtest.research import phase_sphere as ps
    X, _, _ = ps.state(m["t"], c, m["buy"], m["sell"], m["v"])
    rows, side, _ = ps.explosions(m["t"], ps.cloud(ps.sphere(m["t"], X), X))
    keep = (rows + 1 > grid[0]) & (rows + 1 < n)
    return {**out, "BURST": (rows[keep] + 1, -side[keep])}


def span(m, idx, won, end, state, wins, last, lo, hi):
    t = m["t"]
    k = (t[idx] >= lo) & (t[idx] < hi) & (t[last] < hi)
    done = k & (won >= 0)
    n, good = independent(idx[k], state[k], last[k])
    return {"attempts": int((k & (state >= 0)).sum()), "reached": int((k & (state == 1)).sum()), "trades": int(done.sum()),
            "won": float((won[done] == 1).mean()) if done.any() else None, "most_wins": int(wins[k].max()) if k.any() else 0,
            "independent": n, "independent_reached": good, "days_per_trade": float(np.median((end - idx)[done]) / 1440) if done.any() else None}


def blocks(m, fund):
    """(high, low, first row) of the whole blocks between two settlements of the funding."""
    t = m["t"]
    if (np.diff(t) != data.MIN).any() or (t[np.isfinite(fund)] % (BLOCK * data.MIN)).any():
        raise ValueError("a hole in the minutes, or funding between the blocks")
    first = int(-(t[0] // data.MIN) % BLOCK)
    n = (len(t) - first) // BLOCK
    return m["h"][first:first + n * BLOCK].reshape(n, BLOCK).max(1), m["l"][first:first + n * BLOCK].reshape(n, BLOCK).min(1), first


def plans(m, found):
    C, out = engine.COSTS, []
    fund = np.asarray(m["funding"], "f8")
    fast = blocks(m, fund)
    marks = {"before": (0, evaluate.ms(SPLIT)), "after": (evaluate.ms(SPLIT), int(m["t"][-1]) + 1)}
    for name, (idx, side) in found.items():
        for lev in LEVERAGES:
            for k in WINS:
                goal = GOAL ** (1 / k)
                won, end = outcomes(m["o"], m["h"], m["l"], fund, idx, side, float(lev), goal, C.taker, C.maker, C.slip_bps / 1e4, MAINTENANCE, *fast)
                state, wins, last = attempts(idx, won, end, k)
                out.append({"direction": name, "leverage": lev, "wins_needed": k, "times": round(goal, 2),
                            **{w: span(m, idx, won, end, state, wins, last, *x) for w, x in marks.items()}})
        print(name, "done", flush=True)
    return out


def choose(rows):
    ok = [r for r in rows if r["before"]["attempts"] >= 100]
    return max(ok, key=lambda r: (r["before"]["reached"] / r["before"]["attempts"], r["before"]["won"] ** r["wins_needed"])) if ok else None


def main(directory):
    m = data.load(directory)
    rows = plans(m, entries(m))
    (Path(directory) / "million.json").write_text(json.dumps({"rows": rows, "chosen": choose(rows)}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(choose(rows)))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    from .books import low_priority
    low_priority()
    main(sys.argv[1])
