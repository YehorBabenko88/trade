"""A long and a short at once: small markets by hand, and the unhedged pair against the older simulation of single legs."""
import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import data, run_pairs as P, run_situations as rs  # noqa: E402


def market(path, spread=0.0, start=0):
    """Minutes that go through the prices of ``path``: each opens where the last one closed."""
    c = np.asarray(path, "f8")
    o = np.r_[c[0], c[:-1]]
    return {"t": start + np.arange(len(c)) * data.MIN, "o": o, "h": np.maximum(o, c) + spread, "l": np.minimum(o, c) - spread, "c": c, "funding": np.full(len(c), np.nan)}


def go(path, config, cap=P.CAP):
    m = market(path)
    out, legs = P.run(m, [0], config, True, cap)
    return m, out[0], legs


def test_one_leg_takes_the_profit_the_other_the_stop():
    _, out, legs = go([100, 100.6, 101.2, 101.3], ("MARKET", 0.0, .01, .005, 0, "BOTH"))
    assert legs[:, 6].tolist() == [P.SL, P.TP] and legs[:, 1].tolist() == [-1, 1]
    assert out[1] == pytest.approx(.005) and out[2] == pytest.approx(.005 - 2 * P.MARKET - P.MARKET * 1.005 - P.MAKER * 1.01)


def test_both_legs_can_lose():
    _, out, legs = go([100, 100.6, 99.4, 99.4], ("MARKET", 0.0, .01, .005, 0, "BOTH"))
    assert (legs[:, 6] == P.SL).all() and out[5] == 2 and out[1] == pytest.approx(-.01)


def test_without_a_stop_the_margin_is_all_that_is_lost():
    _, out, legs = go([100, 102, 109.4, 109.6, 130], ("MARKET", 0.0, .01, 0.0, 10, "BOTH"))
    assert legs[:, 6].tolist() == [P.TP, P.LIQ] and legs[1, 7] == pytest.approx(-.1) and out[1] == pytest.approx(-.09)


def test_hedges():
    up_and_back = [100, 101.5, 100.7, 100.2, 99.7, 99.7]
    _, out, legs = go(up_and_back, ("MARKET", 0.0, .01, 0.0, 10, "EVEN"))
    assert legs[1, 8] == pytest.approx(0, abs=1e-12) and out[2] == pytest.approx(legs[0, 8])
    _, out, legs = go(up_and_back, ("MARKET", 0.0, .01, 0.0, 10, "HALF"))
    assert out[2] == pytest.approx(legs[0, 8] / 2) and legs[1, 4] < 4
    _, _, legs = go([100, 101.5, 103, 103], ("MARKET", 0.0, .01, 0.0, 10, "TRAIL"))
    assert legs[1, 1] == -1 and legs[1, 6] == P.SL and legs[1, 5] == pytest.approx(101.5 * 1.01)
    m, out, legs = go([100, 101.2, 102.6, 102, 100.5, 100.5, 100.5], ("MARKET", 0.0, .01, 0.0, 10, "REOPEN"))
    assert out[3] >= 3 and out[2] == pytest.approx(legs[:, 8].sum()) and (legs[legs[:, 6] == P.CLOSED, 5] == m["o"][legs[legs[:, 6] == P.CLOSED, 4].astype(int)]).all()
    _, out, legs = go([100, 100.6, 100.7, 101.1, 101.8, 101.8], ("MARKET", 0.0, .01, .005, 0, "ADD"))
    assert out[3] == 3 and legs[:, 1].tolist() == [-1, 1, 1] and legs[2, 3] == 100.6


def test_waiting_orders():
    c = ("STOP", .005, .01, .005, 0, "BOTH")
    _, out, legs = go([100, 100.2, 100.8, 101.6, 101.6], c)
    assert len(legs) == 1 and legs[0, 3] == pytest.approx(100.5) and legs[0, 6] == P.TP
    _, out, legs = go([100, 100.2, 99.4, 99.9, 100.6, 100.6], ("LIMIT", .005, .01, .02, 0, "BOTH"))
    assert legs[0, 3] == pytest.approx(99.5) and legs[0, 6] == P.TP and not legs[0, 9]
    _, out, legs = go([100] * 300, c)
    assert np.isnan(out[2]) and not len(legs)


def world(n=30_000, seed=2):
    rng = np.random.default_rng(seed)
    m = market(np.round(20_000 * np.exp(np.cumsum(rng.normal(0, 1e-3, n))), 1), 3.0, 1_600_000_000_000 // data.DAY * data.DAY)
    m["funding"][m["t"] % data.FUNDING_MS == 0] = 1e-4
    return m


def test_an_unhedged_pair_is_a_long_and_a_short_of_the_older_simulation():
    m = world()
    i = np.arange(100, 20_000, 240)
    old = rs.Market(m)
    for tp, sl in ((.01, .005), (.005, .02)):
        out, _ = P.run(m, i, ("MARKET", 0.0, tp, sl, 0, "BOTH"))
        both = 0
        for s in (1, -1):
            q = {"fill": i, "side": np.full(len(i), s), "px": m["o"][i], "rests": False}
            j, why, price = old.exits(q, ((tp, sl, 0),))
            both = both + old.result(q, j[:, 0], why[:, 0], price[:, 0])[1]
        assert np.allclose(out[:, 2], both, atol=1e-5)                            # the older one rounds the stop to a tick


def test_every_setting_survives_the_second_reading_and_the_future_changes_nothing():
    m = world()
    i = np.arange(100, 20_000, 960)
    for k, c in enumerate(P.configs()):
        if k % 7:
            continue
        out, legs = P.run(m, i, c, True, 5000)
        assert P.verify(m, legs, c, i, out) == {}, c
        cut = {q: v[:25_000] for q, v in m.items()}
        assert np.array_equal(P.run(cut, i[:10], c, False, 5000)[0], out[:10], equal_nan=True) and (out[:10, 0] < 24_999).sum() + np.isnan(out[:10, 0]).sum() == 10


def test_the_choice_uses_only_weeks_that_are_over():
    rng = np.random.default_rng(1)
    s = np.stack([np.stack([rng.normal(0, 1, 50), np.full(50, 5.0)]) for _ in range(6)])
    s[3, 0, :30] += 1
    s[5, 0, 30:] += 9
    assert P.best_before(s, 30) == 3 and P.best_before(s, 50) == 5 and P.best_before(s, 10) is None
