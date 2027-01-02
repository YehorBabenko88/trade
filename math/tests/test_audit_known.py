"""Well-known methods on made prices: no look into the future, known pictures, trades that follow from the minutes."""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "math/scripts"))
pytest.importorskip("numba")
from strategy_audit import data, engine, known as kn, run_known as rk  # noqa: E402


def walk(n, seed=1, start="2024-01-01"):
    rng = np.random.default_rng(seed)
    t = int(np.datetime64(start, "ms").astype("i8")) + np.arange(n) * 60_000
    c = np.round(40_000 * np.exp(np.cumsum(rng.standard_t(4, n) * 4e-4)), 1)
    o = np.r_[c[0], c[:-1]]
    m = {"t": t, "o": o, "h": np.round(np.maximum(o, c) * (1 + np.abs(rng.normal(0, 2e-4, n))), 1), "l": np.round(np.minimum(o, c) * (1 - np.abs(rng.normal(0, 2e-4, n))), 1), "c": c,
         "funding": np.full(n, np.nan), "buy": rng.gamma(2, 1, n), "sell": rng.gamma(2, 1, n), "n": np.ones(n), "oi": 5e4 * np.exp(np.cumsum(rng.normal(0, 1e-3, n))),
         "basis": rng.normal(0, 1e-4, n), "lsr": np.full(n, .5)}
    m["v"] = m["buy"] + m["sell"]
    at = t % engine.FUNDING_MS == 0
    m["funding"][at] = rng.normal(1e-4, 1e-4, at.sum())
    return m


def frame(rows):
    """Bars alone: enough for the methods that read only prices."""
    x = object.__new__(kn.Frame)
    x.o, x.h, x.l, x.c = np.array(rows, float).T
    x.n, x.v, x.t, x.width = len(rows), np.ones(len(rows)), np.arange(len(rows)) * 3_600_000, 60
    x.day, x.atr = x.t // data.DAY, np.ones(len(rows))
    return x


def path(*turns, step=.5):
    """Bars that go straight from turn to turn."""
    out = [turns[0]]
    for z in turns[1:]:
        k = max(int(round(abs(z - out[-1]) / step)), 1)
        out += np.linspace(out[-1], z, k + 1)[1:].tolist()
    return [(a, max(a, b), min(a, b), b) for a, b in zip(out[:-1], out[1:])]


M = walk(260_000)


@pytest.mark.parametrize("width", [15, 60])
def test_no_method_uses_the_future(width):
    cut = 201_600                                                                                     # whole days
    whole, early = kn.Frame(M, width), kn.Frame({k: v[:cut] for k, v in M.items()}, width)
    fired = 0
    for name, f in kn.METHODS.items():
        a, b = f(whole), f(early)
        k = a["i"] < early.n
        assert np.array_equal(a["i"][k], b["i"]) and np.array_equal(a["side"][k], b["side"]), name
        for q in ("stop", "goal", "points"):
            np.testing.assert_allclose(a[q][k], b[q], rtol=1e-9, err_msg=name)
        fired += len(b["i"]) > 0
        assert set(np.unique(a["side"])) <= {-1, 1}
        assert (np.nan_to_num(a["points"][..., 0], nan=-1).max(1, initial=-1) <= a["i"]).all(), name         # nothing drawn lies after the signal
    assert fired >= len(kn.METHODS) - 8


def test_retracement_circle_and_extension():
    x = frame(path(100, 90, 110, 97, 120))                                                             # leg 90 -> 110
    for value, level in ((.382, 102.36), (.618, 97.64)):
        z = kn.retracement(x, value)
        k = np.flatnonzero(z["side"] == 1)[0]
        assert z["points"][k, 2, 1] == pytest.approx(level) and z["stop"][k] == 90 and z["goal"][k] == 110
        i = z["i"][k]
        assert x.l[i] <= level < x.l[i - 1]
    z = kn.circle(x, .618)
    k = np.flatnonzero(z["side"] == 1)[0]
    (ia, a), (ib, b), (i, p) = z["points"][k, :3]
    assert ((i - ib) / (ib - ia)) ** 2 + ((b - p) / (b - a)) ** 2 >= .618 ** 2
    assert p > 97.64                                                                                    # time has passed: the circle is met above the level
    y = frame(path(100, 90, 100, 95, 118))                                                              # first leg 10, correction ends at 95
    z = kn.extension(y, 1.618)
    assert z["side"].tolist()[-1] == -1 and z["points"][-1, 3, 1] == pytest.approx(95 + 16.18)


def test_figures():
    x = frame(path(100, 90, 110, 97.64, 105, 80))                                                       # X 90 A 110 B .618 C 105: Gartley's D at 94.28
    z = kn.METHODS["HARMONIC_GARTLEY"](x)
    assert z["side"].tolist() == [1] and z["points"][0, 4, 1] == pytest.approx(110 - .786 * 20) and z["stop"][0] == 90
    x = frame(path(100, 90, 110, 100, 110.2, 95))
    z = kn.METHODS["FIGURE_DOUBLE"](x)
    assert z["side"].tolist() == [-1] and z["stop"][0] == pytest.approx(110.2) and x.c[z["i"][0]] < 100 <= x.c[z["i"][0] - 1]
    x = frame(path(100, 90, 110, 100, 115, 100, 110, 92))
    z = kn.METHODS["FIGURE_HEAD"](x)
    assert z["side"].tolist() == [-1] and z["goal"][0] == pytest.approx(85)
    x = frame(path(100, 90, 100, 94, 112))
    z = kn.METHODS["ELLIOTT_WAVE3"](x)
    assert 1 in z["side"] and z["goal"][z["side"] == 1][0] == pytest.approx(94 + 16.18)


def test_delta_says_what_it_should():
    rows = path(100, 90, 95, 88, 96)
    x = frame(rows)
    d = np.where(x.c > x.o, 1.0, -1.0)
    low = int(np.argmin(x.l))
    x.l[[19, low]] -= .01                                                                               # the turn is one bar deep
    d[low - 13:low + 1] = .1                                                                            # the second fall without sellers
    x.delta = d
    x.cvd = np.cumsum(d)
    z = kn.METHODS["DELTA_DIVERGENCE"](x)
    assert z["side"].tolist() == [1] and z["i"][0] == low + 3 and z["stop"][0] == pytest.approx(87.99) and z["goal"][0] == 95


def test_trades_follow_from_the_minutes():
    x = kn.Frame(M, 60)
    seen = set()
    for name in ("FIB_618", "DELTA_FLIP", "OI_NEW", "TREND_SUPERTREND", "DAY_PIVOT_BOUNCE"):
        z = kn.METHODS[name](x)
        v = rk.variants(M, x, z)
        for k, (tr, signal) in v.items():
            seen.add(k)
            assert rk.verify(M, x, z, tr, signal, k) == {}, (name, k)
            again = tr.entry[1:] == tr.exit[:-1]                                                # only a reversal: out and in at one open
            assert (tr.entry[1:] >= tr.exit[:-1]).all() and (k.endswith("/flip") or not again.any())
            assert (tr.side[1:][again] == -tr.side[:-1][again]).all()
    assert len(seen) == 30
    tr, signal = v["now/own/2r"]
    tr.gross[0] += 1e-3
    assert "exit_matches_prices" in rk.verify(M, x, z, tr, signal, "now/own/2r")


def test_the_opposite_signal_ends_a_trade():
    x = kn.Frame(M, 60)
    z = kn.METHODS["TREND_EMA9_21"](x)
    tr, signal = rk.variants(M, x, z)["now/atr/flip"]
    timed = np.flatnonzero((tr.reason == engine.TIME) & (tr.exit < len(M["t"]) - 1))
    assert len(timed)
    for k in timed:
        q = signal[k]
        later = np.flatnonzero((z["i"] > z["i"][q]) & (z["side"] != z["side"][q]))[0]
        opening = x.close_row[z["i"][later]] + 1
        deadline = tr.entry[k] + rk.LONG * 60 - 1
        assert tr.exit[k] == min(opening, deadline)
        price = M["o"][opening] if opening <= deadline else M["c"][deadline]
        assert tr.gross[k] == pytest.approx((price / M["o"][tr.entry[k]] - 1) * tr.side[k])


def test_the_opposite_signal_opens_its_own_trade():
    """The signal that ends a trade is a signal too: out and in at the same open."""
    x = kn.Frame(M, 60)
    tr, _ = rk.variants(M, x, kn.METHODS["TREND_EMA9_21"](x))["now/atr/flip"]
    ended = np.flatnonzero((tr.reason[:-1] == engine.TIME) & (tr.exit[:-1] - tr.entry[:-1] + 1 < rk.LONG * 60))
    assert len(ended) and (tr.entry[ended + 1] == tr.exit[ended]).all() and (tr.side[ended + 1] == -tr.side[ended]).all()


def test_numbers_of_chance_are_not_special():
    r = rk.numbers([kn.Frame(M, 15)])
    assert all(abs(v["difference"]) < 5 * v["error"] + .02 for v in r.values())
    x = kn.Frame(M, 15)
    assert rk._race(x.h, x.l, x.c, x.atr, np.array([100]), np.array([1]), 24)[0] in (-1, 0, 1)
