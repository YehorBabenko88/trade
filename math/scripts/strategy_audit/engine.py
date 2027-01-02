"""Trades of the strategy audit on one-minute bars, with real costs.

One rule set for every strategy, so their results can be compared:

* a signal is known at the close of its bar; the order fills at the OPEN of the
  next stored minute, never at the signal's price;
* inside a minute the stop is looked at first; a minute that opens beyond the
  stop fills at its open. A take-profit is a resting limit: it fills at its own
  price, and only when the minute trades THROUGH it;
* the take-profit nets at least 1 % of the entry notional after the entry fee
  and slippage, the maker fee and the funding expected over the holding time
  (the formula of ``math_backtest.research.exit_policy``); a target that is
  nearer is moved out to that price. When the funding actually paid is higher,
  the order is moved further at that settlement, so a filled target nets 1 %.
  Time exits are market orders;
* entry, stop and time exits pay the taker fee and ``slip_bps``; the take-profit
  pays the maker fee. Funding is the exchange's own rate at every settlement the
  position was open at;
* one position at a time per strategy: signals during a trade are dropped
  (``overlap=True`` keeps them, for event statistics);
* a hole in the minutes ends the trade at the last price before it;
* a signal is dropped when the minute before its fill is missing (the order would
  fill hours after the decision) or, with ``history``, when there is a hole in
  that many minutes before the fill (the decision compared prices across it).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

try:  # optional: the same functions run without it, about 100 times slower
    from numba import njit
except ImportError:  # pragma: no cover - depends on the installation
    def njit(*args, **kw):
        return args[0] if args and callable(args[0]) else (lambda f: f)

MIN = 60_000
FUNDING_MS = 8 * 3_600_000
TP, SL, TIME, GAP = 1, 2, 3, 4
REASONS = {TP: "TP", SL: "SL", TIME: "TIMEOUT", GAP: "TIMEOUT"}


@dataclass(frozen=True)
class Costs:
    taker: float = .00055
    maker: float = .0002
    slip_bps: float = 2.0               # half spread + slippage of every market order
    expected_funding_bps: float = 1.0   # per settlement, for planning the target
    min_net: float = .01


COSTS = Costs()
FEES_ONLY = Costs(slip_bps=0.0)


def min_target(side, fill, stop, hold_min, costs=COSTS):
    """Least favourable take-profit price that nets ``costs.min_net`` (arrays)."""
    phi = costs.expected_funding_bps / 1e4 * (hold_min * MIN // FUNDING_MS + 1)
    up = fill * (1 + costs.taker + costs.min_net) / (1 - costs.maker - phi)
    down = (fill * (1 - costs.taker - costs.min_net) - phi * np.maximum(stop, fill)) / (1 + costs.maker)
    return np.where(side > 0, up, down)


@njit(cache=True)
def _run(t, o, h, l, c, fund, idx, side, sl, tp, hold, exit_at_open, taker, maker, slip, overlap, least):
    n, m = len(t), len(idx)
    out = np.full((m, 9), np.nan)
    free = -1
    for k in range(m):
        i = idx[k]
        if i >= n or (not overlap and i < free):
            continue
        s, stop, goal = side[k], sl[k], tp[k]
        px = o[i]
        if not (stop > 0) or (px - stop) * s <= 0:     # opened beyond its own stop: no trade
            continue
        paid, best, worst = 0.0, 0.0, 0.0
        j, reason, out_px = i, 0, px
        while True:
            if j > i and t[j] - t[j - 1] != 60000:
                reason, out_px, j = 4, c[j - 1], j - 1
                break
            if j > i and fund[j] == fund[j]:
                paid += s * fund[j] * o[j] / px
                if least > 0 and goal == goal:
                    k1 = least + taker + slip + paid
                    need = px * (1 + k1) / (1 - maker) if s > 0 else px * (1 - k1) / (1 + maker)
                    if (goal - need) * s < 0:
                        goal = need
            if j > i and (o[j] - stop) * s <= 0:
                reason, out_px = 2, o[j]
            elif j == exit_at_open[k]:
                reason, out_px = 3, o[j]
            elif ((l[j] if s > 0 else h[j]) - stop) * s <= 0:
                reason, out_px = 2, stop
            elif goal == goal and ((h[j] if s > 0 else l[j]) - goal) * s > 0:
                reason, out_px = 1, goal
            elif j - i + 1 >= hold[k] or j == n - 1:
                reason, out_px = 3, c[j]
            if reason:
                gain = (out_px / px - 1) * s
                best, worst = max(best, gain), min(worst, gain)
                break
            best = max(best, ((h[j] if s > 0 else l[j]) / px - 1) * s)
            worst = min(worst, ((l[j] if s > 0 else h[j]) / px - 1) * s)
            j += 1
        free = j + (j != exit_at_open[k])              # out at the open: the signal that ended the trade may enter at the same open
        gross = (out_px / px - 1) * s
        cost = taker + slip + (maker if reason == 1 else taker + slip) * out_px / px + paid
        out[k, 0], out[k, 1], out[k, 2], out[k, 3] = i, j, s, reason
        out[k, 4], out[k, 5], out[k, 6], out[k, 7], out[k, 8] = gross, gross - cost, paid, best, worst
    return out


@dataclass
class Trades:
    """One row per trade in order of entry; returns are fractions of the entry notional."""
    entry: np.ndarray
    exit: np.ndarray
    side: np.ndarray
    reason: np.ndarray
    gross: np.ndarray
    net: np.ndarray
    funding: np.ndarray
    mfe: np.ndarray
    mae: np.ndarray
    signal: np.ndarray          # row of the signal that opened it
    stop_dist: np.ndarray       # distance to the stop / target at the fill, fractions
    tp_dist: np.ndarray
    hold: np.ndarray

    def __len__(self):
        return len(self.entry)

    def take(self, mask):
        return Trades(**{k: v[mask] for k, v in self.__dict__.items()})


def history(bar_minutes, bars=20):
    """Minutes a decision on bars of ``bar_minutes`` looked at: its own bar and ``bars`` before it."""
    return (bars + 1) * bar_minutes


_STARTS = (None, None)                      # the minutes read last, and the rows after their holes


def unbroken(t, idx, least=1):
    """Whether the ``least`` minutes before each row ``idx`` are stored without a hole (the start of the data is none)."""
    global _STARTS
    of, starts = _STARTS
    if of is not t:
        starts = np.r_[0, np.flatnonzero(np.diff(t) != MIN) + 1]
        _STARTS = t, starts
    start = starts[np.searchsorted(starts, idx, side="right") - 1]
    return (start == 0) | (idx - start >= least)


def simulate(m, idx, side, stop, target, hold_min, costs=COSTS, *, overlap=False, floor=True, max_reach=None, history=1, exit_at_open=None):
    """Trades of signals that may fill at minute rows ``idx`` (ascending).

    ``target`` NaN: the minimum itself. ``floor=False`` leaves targets where they
    are (NaN: none), for event statistics. ``max_reach``: the farthest target
    distance (fraction) that is attainable; a signal whose minimum is beyond it
    is skipped, a level beyond it is replaced by the minimum. ``history``: minutes
    before the fill that must be stored without a hole. An optional exit_at_open
    gives the minute index for a market exit known at that open."""
    idx = np.asarray(idx, "i8")
    k = np.flatnonzero(idx < len(m["t"]))
    if (np.diff(idx) < 0).any():
        raise ValueError("signals must be in order")
    idx = idx[k]
    side = np.broadcast_to(np.asarray(side, "i8"), (max(len(k), k.max() + 1 if len(k) else 0),))[k] if np.ndim(side) == 0 else np.asarray(side, "i8")[k]
    stop, hold = np.asarray(stop, "f8")[k], np.broadcast_to(np.asarray(hold_min, "i8"), np.shape(target))[k]
    open_rows = np.full(len(k), -1, "i8") if exit_at_open is None else np.asarray(exit_at_open, "i8")[k]
    goal = np.asarray(target, "f8")[k].copy()
    raw = m["o"][idx]
    stop = np.where(unbroken(m["t"], idx, max(history, 1)), stop, np.nan)      # a NaN stop opens nothing
    if floor:
        least = min_target(side, raw * (1 + side * costs.slip_bps / 1e4), stop, hold, costs)
        nearer = ~np.isfinite(goal) | ((goal - least) * side < 0)
        goal = np.where(nearer, least, goal)
        if max_reach is not None:
            reach = np.asarray(max_reach, "f8")[k]
            stop = np.where((least / raw - 1) * side > reach, np.nan, stop)
            goal = np.where((goal / raw - 1) * side > reach, least, goal)
    r = _run(m["t"], m["o"], m["h"], m["l"], m["c"], m["funding"], idx, side, stop, goal, hold, open_rows,
             costs.taker, costs.maker, costs.slip_bps / 1e4, overlap, costs.min_net if floor else 0.0)
    ok = np.isfinite(r[:, 0])
    r = r[ok]
    px = raw[ok]
    return Trades(r[:, 0].astype("i8"), r[:, 1].astype("i8"), r[:, 2].astype("i8"), r[:, 3].astype("i8"), r[:, 4], r[:, 5],
                  r[:, 6], r[:, 7], r[:, 8], k[ok], np.abs(stop[ok] / px - 1), np.abs(goal[ok] / px - 1), hold[ok])


def random_control(m, trades, lo, hi, runs, seed=0, costs=COSTS):
    """Mean net and gross of ``runs`` sets of random entries: the same number, sides,
    stop and target distances and holding times, at uniformly drawn minutes of [lo, hi)."""
    rng = np.random.default_rng(seed)
    out = np.empty((runs, 2))
    for r in range(runs):
        idx = np.sort(rng.integers(lo, hi, len(trades)))
        p = rng.permutation(len(trades))
        s, px = trades.side[p], m["o"][idx]
        got = simulate(m, idx, s, px * (1 - s * trades.stop_dist[p]), px * (1 + s * trades.tp_dist[p]), trades.hold[p],
                       costs, overlap=True, floor=False)
        out[r] = got.net.mean(), got.gross.mean()
    return out
