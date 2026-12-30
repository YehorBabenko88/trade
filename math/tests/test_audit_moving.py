"""Moving stop and take-profit: against a plain second implementation, and by hand."""
import math

import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import run_moving as M                                      # noqa: E402

COST = .00055 + .0002


def market(n=6000, seed=1):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 8e-4, n)))
    o = np.r_[100, c[:-1]] * (1 + rng.normal(0, 1e-4, n))
    h, l = np.maximum(o, c) * (1 + abs(rng.normal(0, 4e-4, n))), np.minimum(o, c) * (1 - abs(rng.normal(0, 4e-4, n)))
    t = 1_600_000_020_000 // 60_000 * 60_000 + np.arange(n) * 60_000
    f = np.where(t % 28_800_000 == 0, 1e-4, np.nan)
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "funding": f} | {k: np.ones(n) for k in ("v", "buy", "sell", "n")}


def plain(m, i, s, px, opened, d, mode, hold):
    """The rules of the module's text, written a second time without its helpers."""
    stop, goal = px * (1 - s * d), {"FIXED": px * (1 + s * 2 * d), "LADDER": px * (1 + s * 2 * d), "MELT": px * (1 + s * 3 * d)}.get(mode)
    extreme, paid = px, 0.0
    for j in range(i, len(m["t"])):
        o, h, l, c = (m[k][j] for k in "ohlc")
        if j > i and math.isfinite(m["funding"][j]):
            paid += s * m["funding"][j] * o / px
        out = None
        if j > i and s * (o - stop) <= 0:
            out, fee = o, COST
        elif s * ((l if s > 0 else h) - stop) <= 0:
            out, fee = stop, COST
        elif j > i and mode == "MELT" and s * (o - goal) >= 0:
            out, fee = o, COST
        elif goal is not None and (j > i or opened) and s * ((h if s > 0 else l) - goal) > 0:
            out, fee = goal, .0002
        elif j - i + 1 >= hold or j == len(m["t"]) - 1:
            out, fee = c, COST
        if out is not None:
            return j, s * (out / px - 1), s * (out / px - 1) - COST - fee * out / px - paid
        seen = (h if s > 0 else l) if j > i or opened else c
        extreme = max(extreme, seen) if s > 0 else min(extreme, seen)
        gain = s * (extreme / px - 1)
        behind = lambda k: px * (1 + s * (gain - k * d))                         # noqa: E731
        better = max if s > 0 else min
        if mode in ("TRAIL", "MELT"):
            stop = better(stop, behind(1))
        if mode == "TIGHT" and gain >= d:
            stop = better(stop, behind(.5))
        if mode == "LADDER":
            while gain >= s * (goal / px - 1) - .4 * d:
                goal += s * d * px
                stop = better(stop, behind(1))
        if mode == "MELT":
            goal = px * (1 + s * max(.5 * d, 3 * d - 2.5 * d * (j - i + 1) / hold))


def test_every_setting_equals_a_second_implementation():
    m, rng = market(), np.random.default_rng(3)
    entry = np.sort(rng.integers(1500, 5900, 60))
    side, opened = rng.choice([-1, 1], 60), rng.random(60) < .5
    price = np.where(opened, m["o"][entry], (m["h"][entry] + m["l"][entry]) / 2)
    unit = rng.uniform(.002, .006, 60)
    got = M.simulate(m, entry, side, price, opened, unit, hold=700, chunk=17)
    for q in range(60):
        for z, (mode, u) in enumerate(M.SETTINGS):
            j, gross, net = plain(m, entry[q], side[q], price[q], opened[q], unit[q] * M.UNITS[u], M.MODES[mode], 700)
            assert got["leave"][q, z] == j, (q, z)
            assert got["gross"][q, z] == pytest.approx(gross, abs=1e-6) and got["net"][q, z] == pytest.approx(net, abs=1e-6)
    assert set(np.unique(got["why"])) >= {M.TP, M.SL} and (got["moved"][:, [z for z, s in enumerate(M.SETTINGS) if s[0] == M.FIXED]] == 0).all()


def test_the_ladder_moves_both_orders_and_keeps_the_gain():
    n = 400
    path = np.r_[np.full(10, 100.0), np.linspace(100, 110, 200), np.linspace(110, 100, 190)]
    m = {"t": np.arange(n) * 60_000 + 60_000, "o": path, "h": path + .01, "l": path - .01, "c": path, "funding": np.full(n, np.nan)}
    got = M.simulate(m, np.array([10]), np.array([1]), np.array([100.0]), np.array([True]), np.array([.01]))
    z = M.SETTINGS.index((M.LADDER, 0))
    fixed = M.SETTINGS.index((M.FIXED, 0))
    assert got["gross"][0, fixed] == pytest.approx(.02) and got["why"][0, fixed] == M.TP
    assert got["why"][0, z] == M.SL and .085 < got["gross"][0, z] < .10 and got["moved"][0, z] >= 7


def test_a_result_does_not_depend_on_what_follows_the_exit():
    m = market(seed=5)
    a = M.simulate(m, np.array([2000]), np.array([1]), m["o"][[2000]], np.array([True]), np.array([.003]), hold=500)
    end = int(a["leave"].max()) + 1
    later = {k: v.copy() for k, v in m.items()}
    for k in "ohlc":
        later[k][end:] *= 3
    b = M.simulate(later, np.array([2000]), np.array([1]), m["o"][[2000]], np.array([True]), np.array([.003]), hold=500)
    assert all((a[k] == b[k]).all() for k in a)


def test_the_width_uses_closed_hours_only():
    m = market(12_000)
    later = {k: v.copy() for k, v in m.items()}
    at = np.array([9_000, 9_017, 9_059])
    for k in "ohlcv":
        later[k][9_000:] *= 2
    assert (M.unit_of(m, at)[:1] == M.unit_of(later, at)[:1]).all() and np.isfinite(M.unit_of(m, at)).all()


def test_entries_are_shared_and_unknown_minutes_are_left_out():
    m = market()
    ms, p = m["t"][[100, 100, 200]], m["o"][[100, 100, 200]]
    a = {"entry_ms": np.r_[ms, 5], "side": np.array([1, 1, -1, 1]), "price": np.r_[p, 100.0], "net": np.zeros(4)}
    b = {"entry_ms": ms[:1] + 30_000, "side": np.array([1]), "price": p[:1] * 1.5, "net": np.zeros(1)}
    entry, side, price, back = M.entries(m, {("a", "1"): a, ("b", "1"): b})
    x = back["a", "1"]
    assert x[0] == x[1] != x[2] and x[3] == -1 and back["b", "1"][0] == -1
    assert entry[x[0]] == 100 and side[x[2]] == -1


def test_seconds_long_and_mirrored_short_give_the_same():
    rng, n = np.random.default_rng(2), 4000
    bid = 20_000 * np.exp(np.cumsum(rng.normal(0, 3e-5, n)))
    x = {"ok": np.ones(n, "?"), "bid": bid, "bid_lo": bid - .3, "bid_in": bid + .1, "ask_in": bid + .6, "hi": bid + 1}
    z = len(M.SETTINGS)

    def run(s):
        row = np.empty(z, "i4"), np.empty(z), np.empty(z), np.empty(z, "i1"), np.empty(z, "i2")
        assert M._seconds(*(x[k] for k in ("ok", "bid", "bid_lo", "bid_in", "ask_in", "hi")), s, np.array([a for a, _ in M.SETTINGS]),
                          np.array([M.BPS[b] for _, b in M.SETTINGS]), 1800, 5.5e-4, 2e-4, .5e-4, *row)
        return row
    leave, gross, net, why, moved = run(500)
    assert (leave > 500).all() and (gross - net >= 7.9e-4 - 1e-12).all() and (gross - net <= 12e-4 + 1e-12).all()
    x["ok"][501 + 5:] = False
    assert (run(500)[0] <= 506).all()
    x["ok"][501] = False
    row = np.empty(z, "i4"), np.empty(z), np.empty(z), np.empty(z, "i1"), np.empty(z, "i2")
    assert not M._seconds(*(x[k] for k in ("ok", "bid", "bid_lo", "bid_in", "ask_in", "hi")), 500, np.array([a for a, _ in M.SETTINGS]),
                          np.array([M.BPS[b] for _, b in M.SETTINGS]), 1800, 5.5e-4, 2e-4, .5e-4, *row)
