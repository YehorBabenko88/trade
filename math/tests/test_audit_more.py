"""The second suite of known methods on made prices: no look into the future, known pictures."""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "math/scripts"), str(ROOT / "math/tests")]
pytest.importorskip("numba")
from strategy_audit import data, known as kn, more_methods as mm, run_known as rk  # noqa: E402
from test_audit_known import frame, path, walk  # noqa: E402

M = walk(420_000)


@pytest.mark.parametrize("width", [15, 60, 240, 1440])
def test_no_method_uses_the_future(width):
    cut = 300_960                                                                                     # whole days
    whole, early = kn.Frame(M, width), kn.Frame({k: v[:cut] for k, v in M.items()}, width)
    fired = set()
    for name, f in mm.METHODS.items():
        a, b = f(whole), f(early)
        k = a["i"] < early.n
        assert np.array_equal(a["i"][k], b["i"]) and np.array_equal(a["side"][k], b["side"]), name
        for q in ("stop", "goal", "points"):
            np.testing.assert_allclose(a[q][k], b[q], rtol=1e-7, err_msg=name)
        assert set(np.unique(a["side"])) <= {-1, 1}
        assert (np.nan_to_num(a["points"][..., 0], nan=-1).max(1, initial=-1) <= a["i"]).all(), name
        if len(a["i"]):
            fired.add(name)
    silent = set(mm.METHODS) - fired
    print(width, sorted(silent))
    assert len(silent) <= (6 if width < 240 else 20 if width < 1440 else 60), silent


def test_names_fit_the_journal_and_are_new():
    assert not set(mm.METHODS) & set(kn.METHODS)
    assert all(len(f"{rk.title('15M', n, rk.MORE)}_BASE") <= 40 for n in mm.METHODS)
    assert rk.looks(rk.KNOWN) == len(kn.METHODS) * 240 and rk.looks(rk.MORE) == (len(kn.METHODS) + len(mm.METHODS)) * 240


def test_trades_are_read_again():
    x = kn.Frame(M, 60)
    for name in ("TREND_CHANDELIER", "CHART_RENKO", "VOLATILITY_WILLIAMS", "FILTER_CHANNEL"):
        z = mm.METHODS[name](x)
        v = rk.variants(M, x, z)
        assert v, name
        for k, (tr, signal) in v.items():
            assert rk.verify(M, x, z, tr, signal, k) == {}, (name, k)


def test_indicators_against_their_definition():
    x = kn.Frame(M, 60)
    i = 3_000
    w = x.c[i - 19:i + 1]
    assert mm.wma(x.c, 20)[i] == pytest.approx((w * np.arange(1, 21)).sum() / 210)
    line, slope, sd = mm._regression(x.c, 100)
    b, a = np.polyfit(np.arange(100), x.c[i - 99:i + 1], 1)
    assert (line[i], slope[i]) == (pytest.approx(a + 99 * b), pytest.approx(b))
    assert sd[i] == pytest.approx(np.std(x.c[i - 99:i + 1] - a - b * np.arange(100)))
    assert mm._streak(np.array([1, 1, -1, -1, 0, 1])).tolist() == [1, 2, -1, -2, 0, 1]


def test_charts_without_time():
    atr = np.ones(40)
    c = np.r_[np.arange(100, 106.), np.arange(104.5, 100, -1), np.arange(101, 110.)]
    way = mm._renko(c, atr[:len(c)])
    assert way[5] == 1 and way[7] == 1 and way[8] == -1 and way[-1] == 1                               # 1.5 back is not two bricks
    assert mm._three_lines(np.array([10., 11, 12, 13, 12.5, 11.5, 9.9, 9, 10.5, 13.5]))[[3, 5, 6, 8, 9]].tolist() == [1, 1, -1, -1, 1]
    y = mm._columns(np.array([10., 12, 14, 11, 10, 13, 14.5, 15, 16]), np.ones(9), 1.0, 3)
    assert np.flatnonzero(y).tolist() == [7] and y[7] == 1                                             # first close a box over the column before
    assert mm._kagi(np.array([10., 14, 11, 13.5, 15, 12, 10.5]), np.ones(7), 2.0).tolist() == [0, 0, 0, 0, 1, 1, -1]


def test_filters_learn_what_is_there():
    rng = np.random.default_rng(0)
    state = np.repeat(np.arange(40) % 2, 100)
    r = np.where(state, .3, -.3) + rng.normal(0, .5, 4_000)
    mean, var, stay, start = mm._learn(r[:3_000], 60)
    p = mm._filter(r, mean, var, stay, start)[0]
    assert sorted(mean.round(1)) == [-.3, .3] and ((p > .5) == (state == np.argmax(mean)))[3_000:].mean() > .9
    y = np.r_[np.linspace(0, 1, 600), np.linspace(1, 0, 600)]
    k = mm._kalman(y, 1e-4)
    assert k[500] > 0 > k[750]
    # a slot that always rises is found, and only from its own past
    move, slot = rng.normal(0, 1, 2_400), np.arange(2_400) % 24
    move[slot == 5] += 1
    t = mm._slots(move, slot, 24, 50)
    assert (t[slot == 4][60:] > 2).all() and (t[:24 * 50 - 1] == 0).all()


def test_figures():
    x = frame(path(100, 90, 110, 100, 110.2, 100.1, 109.9, 95))
    z = mm.METHODS["FIGURE_TRIPLE"](x)
    assert z["side"].tolist() == [-1] and z["stop"][0] == pytest.approx(110.2)
    x = frame(path(100, 90, 100, 95, 103, 99.5, 104.5, 92))                                            # lows rise faster than tops
    z = mm.METHODS["FIGURE_WEDGE"](x)
    assert z["side"].tolist() == [-1] and z["goal"][0] == pytest.approx(95)


def test_days_and_openings():
    x = kn.Frame(M, 15)
    z = mm.METHODS["VOLATILITY_WILLIAMS"](x)
    for i, s in zip(z["i"][:50], z["side"][:50]):
        a = x.day[i] * data.DAY
        k = np.searchsorted(M["t"], (a - data.DAY, a))
        r = M["h"][k[0]:k[1]].max() - M["l"][k[0]:k[1]].min()
        start = M["o"][k[1]]
        assert (x.c[i] - start) * s > .5 * r
    z = mm.METHODS["CALENDAR_MONTH_TURN"](x)
    d = np.array(x.t[z["i"]] + 900_000 + data.DAY, "datetime64[ms]").astype("datetime64[D]")
    assert len(d) and (d == d.astype("datetime64[M]")).all()


def test_renko_is_asked_the_same_way():
    from strategy_audit import renko_check as rc
    x = kn.Frame(M, 240)
    a, b = rc.signals(x, 1.0), mm.METHODS["CHART_RENKO"](x)
    assert np.array_equal(a["i"], b["i"]) and np.array_equal(a["side"], b["side"])
    late = kn.Frame(rc.later(M, 60), 240)                                                               # bars begin an hour later, the minutes stay where they are
    first = late.b["i0"][10]
    assert M["t"][first] % (240 * data.MIN) == 60 * data.MIN and late.o[10] == M["o"][first]
    tr = rk.variants(M, x, a)["now/own/2r"][0]
    p = rc.chance(M, tr, runs=30)
    assert 0 < p["p"] <= 1 and p["best_random_bps"] >= p["random_bps"]
    assert sum(n for n, _ in (v for k, v in rc.by(M, tr).items() if k in ("long", "short"))) == len(tr)
