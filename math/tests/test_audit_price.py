"""Price action on made prices: no look into the future, both sides the same, known pictures."""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "math/scripts"), str(ROOT / "math/tests")]
pytest.importorskip("numba")
from strategy_audit import known as kn, price_action as pa, price_check as pc, run_known as rk  # noqa: E402
from test_audit_known import frame, walk  # noqa: E402

M = walk(420_000)
FLAT = [(100, 100.5, 99.5, 100)] * 60


def fires(name, bars, where="ANY"):
    """Sides of the signals on the last bar, after sixty quiet ones."""
    x = frame(FLAT + bars)
    z = pa.signals(x, name, where)
    last = z["i"] == x.n - 1
    return list(zip(z["side"][last].tolist(), z["stop"][last].tolist()))


def turned(bars):
    return [(200 - o, 200 - l, 200 - h, 200 - c) for o, h, l, c in bars]


@pytest.mark.parametrize("width", [15, 60, 240, 1440])
def test_no_method_uses_the_future(width):
    cut = 300_960
    whole, early = kn.Frame(M, width), kn.Frame({k: v[:cut] for k, v in M.items()}, width)
    fired = set()
    for name, f in pa.METHODS.items():
        a, b = f(whole), f(early)
        k = a["i"] < early.n
        assert np.array_equal(a["i"][k], b["i"]) and np.array_equal(a["side"][k], b["side"]), name
        for q in ("stop", "goal", "points"):
            np.testing.assert_allclose(a[q][k], b[q], rtol=1e-7, err_msg=name)
        assert (np.nan_to_num(a["points"][..., 0], nan=-1).max(1, initial=-1) <= a["i"]).all(), name
        assert ((whole.c[a["i"]] - a["stop"]) * a["side"] >= 0).all() and ((a["goal"] - whole.c[a["i"]]) * a["side"] > 0).all(), name
        if len(a["i"]):
            fired.add(name)
    silent = set(pa.METHODS) - fired
    print(width, len(silent), sorted(silent))
    assert len(silent) <= (30 if width < 60 else 120 if width < 1440 else 400)


def test_both_sides_are_one_rule():
    x = kn.Frame(M, 60)
    y = object.__new__(kn.Frame)
    y.__dict__.update({k: v for k, v in x.__dict__.items() if k != "_price_action"})
    y.o, y.h, y.l, y.c = 90_000 - x.o, 90_000 - x.l, 90_000 - x.h, 90_000 - x.c
    for k in ("zigzag", "yesterday"):
        y.__dict__.pop(k, None)
    top, low, close = x.yesterday
    y.__dict__["yesterday"] = 90_000 - low, 90_000 - top, 90_000 - close
    for name, f in pa.METHODS.items():
        a, b = f(x), f(y)
        assert np.array_equal(a["i"], b["i"]) and np.array_equal(a["side"], -b["side"]), name


def test_names_fit_the_journal_and_are_counted():
    assert len(pa.METHODS) == len(pa.TRIGGERS) * len(pa.CONTEXTS) == 500
    assert not set(pa.METHODS) & {*kn.METHODS, *rk.MORE.methods}
    assert all(len(f"{rk.title('15M', n, rk.PRICE)}_BASE") <= 40 and n.count("_") == 1 for n in pa.METHODS)
    assert rk.looks(rk.PRICE) == rk.looks(rk.MORE) + 500 * 240


PICTURES = {
    "PIN": [(100, 100.4, 98, 100.3)],
    "ENGULF": [(100, 100.1, 99, 99.2), (99.2, 100.6, 99.1, 100.5)],
    "OUTSIDE": [(100, 100.2, 99.4, 99.6), (99.6, 100.6, 99.2, 100.4)],
    "RAILS": [(100, 100.1, 98.9, 99), (99, 100.1, 98.9, 100)],
    "STAR": [(100, 100.1, 98.9, 99), (99, 99.2, 98.7, 99.1), (99.1, 99.8, 99, 99.7)],
    "THREEBAR": [(100, 100.1, 99.3, 99.4), (99.4, 99.6, 98.8, 99.2), (99.2, 100.4, 99, 100.3)],
    "HARAMI": [(100, 100.1, 98.5, 98.7), (98.9, 99.5, 98.8, 99.4)],
    "INSIDE": [(100, 101, 99, 100.2), (100.2, 100.6, 99.6, 100.3), (100.3, 101.4, 100, 101.3)],
    "FAKEY": [(100, 101, 99, 100.2), (100.2, 100.6, 99.6, 100.3), (100.3, 100.4, 99.3, 99.5), (99.5, 100.9, 99.4, 100.8)],
    "TWEEZER": [(100, 100.1, 99, 99.2), (99.2, 100, 99.05, 99.9)],
    "SOLDIERS": [(100, 100.6, 99.9, 100.5), (100.5, 101.1, 100.4, 101), (101, 101.6, 100.9, 101.5)],
    "MARUBOZU": [(100, 101.8, 99.9, 101.7)],
    "KEY": [(100, 100.1, 99.6, 99.8), (99.8, 100.4, 99.1, 100.2)],
    "DOJI": [(99.5, 99.8, 99, 99.52), (99.52, 100.2, 99.4, 100.1)],
    "PIERCE": [(100, 100.1, 98.9, 99), (99, 99.8, 98.7, 99.7)],
    "TWOTAILS": [(100, 100.2, 99, 100.1), (100.1, 100.3, 99.1, 100.2)],
    "EXHAUST": [(100, 100, 98.5, 98.6), (98.6, 98.6, 97.5, 97.6), (97.6, 97.6, 96.5, 96.6), (96.6, 97.4, 96.4, 97.3)],
    "BREAKRETEST": [(100, 101.3, 100, 101.2), (101.2, 101.6, 101.1, 101.5), (100.6, 101, 100.4, 100.9)],
    "FAILBREAK": [(100, 100, 98.9, 99), (99, 100.1, 98.9, 100)],
    "MICRO": [(100 + k / 2, 101 + k / 2, 99.6 + k / 2, 100.5 + k / 2) for k in range(6)] + [(102.6, 103.2, 101.9, 103.1)],
    "NARROW": [(100, 100.9, 99.9, 100.8)],
    "PAUSE": [(100, 101.3, 99.9, 101.2), (101.2, 101.3, 100.9, 101.1), (101.1, 101.8, 101, 101.7)],
}


@pytest.mark.parametrize("name", PICTURES)
def test_pictures(name):
    bars = PICTURES[name]
    low = min(b[2] for b in (FLAT + bars)[-pa.LENGTH[name]:])
    assert fires(name, bars) == [(1, pytest.approx(low))]
    assert fires(name, turned(bars)) == [(-1, pytest.approx(200 - low))]


def test_attempts_of_a_pullback_are_counted():
    h = np.array([10, 11, 12, 11.5, 11, 11.2, 11.1, 10.9, 11.3, 12.5, 12, 12.2])
    top = np.maximum.accumulate(h)
    assert pa._attempts(h, top).tolist() == [0, 0, 0, 0, 0, 1, 0, 0, 2, 0, 0, 1]


def test_levels():
    n = 60
    c, touch, a = np.full(n, 102.), np.full(n, 101.), np.ones(n)
    touch[40], touch[50] = 100.2, 100.2
    c[45] = 99                                                                                        # a close under the low breaks it
    lows = np.array([10, 20]), np.array([100., 100.1]), np.array([13, 23])
    tops = np.array([15]), np.array([100.3]), np.array([17])
    at, count, flip = pa._levels(c, touch, a, lows, tops)
    assert at[40] == 1 and count[40] == 2 and at[50] == -1 and flip[40] == 0
    at, count, flip = pa._levels(c, touch, a, (lows[0], lows[1], np.array([41, 42])), tops)           # not known yet
    assert at[40] == -1


def test_contexts_say_what_they_mean():
    x = kn.Frame(M, 60)
    for s, (v, _) in zip((1, -1), pa._sides(x, 1.0)):
        both = pa._mask(v, "TREND") & pa._mask(v, "AGAINST")
        assert not both.any()
        ok, level, _ = pa.round_price(v)
        assert ok.any() and (np.abs(level[ok]) % 1_000 == 0).all()
        ok, level, _ = pa.yesterday(v)
        want = x.yesterday[1] if s > 0 else -x.yesterday[0]
        assert ok.any() and np.array_equal(level[ok], want[ok])
        assert (pa._mask(v, "ZONE2") <= pa._mask(v, "ZONE")).all() and (pa._mask(v, "CONFLUENCE") <= pa._mask(v, "TREND")).all()
        hours = {int(h) for h in (x.t[pa._mask(v, "SESSION")] // 3_600_000 + 1) % 24}
        assert hours == {13, 14, 15, 16, 17}
    z = pa.signals(x, "REVERSE123", "ANY")
    assert len(z["i"]) and ((x.c[z["i"]] - z["stop"]) * z["side"] > 0).all()


def test_trades_are_read_again():
    x = kn.Frame(M, 60)
    for name in ("PIN_ZONE", "H2_TREND", "REVERSE123_ANY", "FAILBREAK_SCORE3"):
        z = pa.METHODS[name](x)
        v = rk.variants(M, x, z)
        assert v, name
        for k, (tr, signal) in v.items():
            assert rk.verify(M, x, z, tr, signal, k) == {}, (name, k)


def test_neighbours():
    x = kn.Frame(M, 240)
    a, b = pa.signals(x, "MARUBOZU", "ANY"), pa.signals(x, "MARUBOZU", "ANY", 1.25)
    assert 0 < len(b["i"]) < len(a["i"])                                                              # a larger bar is rarer
    wf, none = pc.measure(M, x, "EXHAUST", "ZONE2")
    assert wf is None and none["net_bps"] is None
    good = {"net_bps": 1.0, "in_2026": [5, 1.0]}
    row = {"itself": good, "sizes": {"a": good}, "shifts": {"b": good}, "parts": {"long": [3, 1.0], "short": [3, 1.0]}, "chance": {"p": .01}}
    assert pc.holds(row) and not pc.holds({**row, "shifts": {"b": {**good, "net_bps": -1.0}}}) and not pc.holds({**row, "sizes": {"a": none}}) and not pc.holds({**row, "chance": {"p": .2}})
