"""One strategy out of many traders: every trader weighs the same, signals take the clearer side, trades survive a second reading, luck is measured."""
import numpy as np
import pytest

pytest.importorskip("sklearn")
pytest.importorskip("numba")
from strategy_audit import data, engine, run_traders as rt, trader_rules as R     # noqa: E402

MIN = data.MIN


def positions(n, side=1, move=.01, hold=60, start=1000, net=50.):
    p = np.zeros((n, 10))
    p[:, rt.SIDE], p[:, rt.ENTER] = side, (start + 200 * np.arange(n)) * MIN
    p[:, rt.LEAVE], p[:, rt.PX] = p[:, rt.ENTER] + hold * MIN, 100
    p[:, rt.OUT], p[:, rt.NET], p[:, rt.USD] = 100 * (1 + side * move * np.where(np.arange(n) % 4, 1, -2)), net + np.arange(n) % 3, 1000
    return p


def market(n=30_000, seed=1):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 5e-4, n)))
    o = np.r_[100, c[:-1]]
    return dict(t=np.arange(n) * MIN, o=o, c=c, h=np.maximum(o, c) * 1.0002, l=np.minimum(o, c) * .9998, funding=np.where(np.arange(n) % 480 == 0, 1e-4, np.nan))


def test_groups_and_exits_come_from_the_people():
    who = {"a": ("lead", 0, positions(30, hold=30)), "b": ("other", 0, positions(30, side=-1, hold=300, net=-50)), "c": ("top", 0, positions(30, hold=3000))}
    assert R.groups(who) == {"ALL": ["a", "b", "c"], "LEAD": ["a"], "EARN": ["a", "c"], "SCALP": ["a"], "DAY": ["b"], "SWING": ["c"]}
    x = R.exits([who["a"][2], who["b"][2]])
    assert x["median"][:2] == pytest.approx((.01, .02)) and x["time"][2] == 165 and np.isnan(x["time"][0]) and np.isnan(x["patient"][1])


def test_every_trader_weighs_the_same():
    owner, real = np.repeat([0, 1], [100, 10]), np.r_[np.arange(100) < 20, np.arange(10) < 5]
    w = R.weights(owner, real)
    assert w[owner == 0].sum() == pytest.approx(w[owner == 1].sum()) and w[real].sum() == pytest.approx(w[~real].sum())


def test_a_signal_takes_the_clearer_side():
    rows, side = R.signals(np.array([10, 20, 30, 40]), {1: np.array([.9, .7, .8, .2]), -1: np.array([.1, .8, .8, .3])}, .6)
    assert rows.tolist() == [10, 20] and side.tolist() == [1, -1]


@pytest.mark.parametrize("way", [(.004, .006, 300), (np.nan, np.nan, 90), (.004, np.nan, 2000)])
def test_trades_survive_the_second_reading_and_a_changed_one_does_not(way):
    m, grid = market(), np.arange(300, 29_000, 30)
    tr = R.traded(m, grid, np.where(grid % 60, 1, -1), way)
    assert len(tr) > 10 and not R.verify(m, tr, grid)
    if way[1] != way[1]:
        assert not (tr.reason == engine.SL).any()
    tr.gross = tr.gross + 1e-4
    assert {"exit_matches_prices", "result_adds_up"} <= set(R.verify(m, tr, grid))


def test_luck_knows_the_costs_and_the_skill():
    m, rng = market(), np.random.default_rng(2)
    c = m["c"]
    i = np.sort(rng.integers(500, 29_000, 80))
    p = np.zeros((80, 10))
    p[:, rt.SIDE] = np.sign(c[i + 60] / c[i] - 1)                                 # he knows the next hour
    p[:, rt.ENTER], p[:, rt.LEAVE], p[:, rt.PX], p[:, rt.OUT] = m["t"][i], m["t"][i + 60], c[i], c[i + 60]
    p[:, rt.NET] = (R.moves(p) - .001) * 1e4
    x = R.careers(m, p, rng)
    assert (x >= p[:, rt.NET].mean() / 1e4).mean() == 0 and abs(x.mean() + .001) < 5e-4
