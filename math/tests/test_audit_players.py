"""The closed market: money is neither made nor lost inside it, a still market stays still, and kinds of players do what their rules say."""
import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import players as p  # noqa: E402

DAYS = 40 * p.DAY


def test_before_fees_the_results_of_all_add_up_to_zero_and_after_them_to_minus_the_fees():
    for how in ({}, {"capital": 1.0}, {"fee": 0.0}, {"monthly": 5 * p.DAY, "capital": .3}):
        g = p.world(DAYS, 1, **how)
        assert g["error"] < 1e-12 and abs(g["gross"].sum()) < 1e-9 * max(1, np.abs(g["gross"]).sum() * 1e3)
        assert (g["fees"] >= 0).all() and (g["fees"].sum() == 0) == (how.get("fee") == 0.0)
        assert (np.delete(g["turned"][:len(p.KINDS)], p.KINDS.index("TAPE")) > 0).all()                   # a small crowd never accelerates the tape


def test_without_a_first_push_only_the_coins_move_the_price():
    quiet = p.world(DAYS, 1, outside=0.0, news=0.0, kinds=range(7), capital=.5)
    assert np.ptp(quiet["price"]) == 0 and quiet["turned"].sum() == 0
    assert np.ptp(p.world(DAYS, 1, outside=0.0, news=0.0, capital=.5)["price"]) > 0


def test_the_same_seed_gives_the_same_history_and_the_crowd_moves_the_price():
    a, b, c = p.world(DAYS, 3), p.world(DAYS, 3), p.world(DAYS, 3, capital=1.0)
    assert np.array_equal(a["price"], b["price"]) and p.looks(c["price"])["daily_volatility"] > p.looks(a["price"])["daily_volatility"] > .01


def test_trend_followers_alone_make_trends_and_the_opposite_players_calm_the_price():
    g = {k: p.world(DAYS, 2, kinds=[p.KINDS.index(k)], capital=.5) for k in ("TREND", "GRID")}
    assert np.abs(np.diff(g["TREND"]["price"][::p.DAY])).mean() > np.abs(np.diff(g["GRID"]["price"][::p.DAY])).mean()


def test_half_life():
    assert p.half_life(1, .001) == pytest.approx(693)
