import numpy as np

from test_audit_monte_carlo import mc  # noqa: F401  (sets the path)
from strategy_audit import million as mi


def run(path, side=1, lev=10., goal=2., fund=None, idx=(0,)):
    p = np.array(path, "f8")
    f = np.full(len(p), np.nan) if fund is None else np.array(fund, "f8")
    return mi.outcomes(p, p, p, f, np.array(idx), np.full(len(idx), side), lev, goal, .0, .0, .0, .0)


def test_a_trade_doubles_or_is_liquidated():
    assert [int(x[0]) for x in run([100, 105, 110.1])] == [1, 2]
    assert [int(x[0]) for x in run([100, 95, 89.9, 120])] == [0, 2]
    assert [int(x[0]) for x in run([100, 95, 89.9], side=-1)] == [1, 2]
    assert run([100, 105, 109])[0][0] == -1                              # the data ended first
    assert run([100, 101, 110.1, 110.1], fund=[np.nan, .01, np.nan, np.nan])[0][0] == -1       # funding moves the goal away


def test_an_attempt_needs_every_win_and_the_next_trade_waits_for_the_last():
    idx, won, end = np.array([0, 10, 20, 30]), np.array([1, 0, 1, 1]), np.array([15, 12, 25, 40])
    state, wins, last = mi.attempts(idx, won, end, 2)
    assert state.tolist() == [1, 0, 1, -1] and wins.tolist() == [2, 0, 2, 1]                     # 0 -> 20 (10 began while 0 was open)
    assert last.tolist() == [25, 12, 40, 40]
    assert mi.independent(idx, state, last) == (1, 1)


def test_without_an_edge_the_chance_is_the_share_of_the_goal():
    rng = np.random.default_rng(1)
    p = 100 * np.exp(np.cumsum(rng.standard_normal(600_000) * 1e-3 - 5e-7))
    idx = np.arange(0, 590_000, 50)
    won, _ = run(p, lev=50., goal=4., idx=idx)
    assert abs((won[won >= 0] == 1).mean() - .25) < .03


def test_passing_whole_blocks_changes_nothing():
    rng = np.random.default_rng(2)
    n = 60_000
    c = 100 * np.exp(np.cumsum(rng.standard_normal(n) * 1e-3))
    t = (np.arange(n) + 100) * 60_000
    fund = np.where(t % (480 * 60_000) == 0, rng.normal(1e-4, 3e-4, n), np.nan)
    m = {"t": t, "h": c * 1.0005, "l": c * .9995}
    idx = np.arange(7, n - 1, 97)
    side = rng.choice([-1, 1], len(idx))
    for lev, goal in ((3., 2.), (10., 2.), (50., 4.)):
        args = (c, m["h"], m["l"], fund, idx, side, lev, goal, .0005, .0002, .0002, .005)
        a, b = mi.outcomes(*args), mi.outcomes(*args, *mi.blocks(m, fund))
        assert (a[0] == b[0]).all() and (a[1] == b[1]).all() and (a[0] >= 0).any()
