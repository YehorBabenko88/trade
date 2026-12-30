"""Analysis of other traders: a planted habit is recognised, chance is not, and a copy never enters before the one it copies."""
import numpy as np
import pytest

pytest.importorskip("sklearn")
from strategy_audit import data, run_traders as R                                # noqa: E402

DAY = 86_400_000


def test_controls_are_other_days_at_the_same_hour_inside_the_bounds():
    enter = np.array([100, 103, 120]) * DAY + 5 * 3_600_000
    at, of = R.controls(enter, np.random.default_rng(1), 95 * DAY, 125 * DAY)
    away = at - enter[of]
    assert len(at) == 9 and at.min() >= 95 * DAY and at.max() < 125 * DAY and (np.abs(away) >= DAY - 1_800_000).all()
    assert (np.abs((away + DAY // 2) % DAY - DAY // 2) <= 1_800_000).all() and (np.abs(at[:, None] - enter).min(1) > 3_600_000).all()


def test_a_habit_is_recognised_and_chance_is_not():
    rng, n = np.random.default_rng(2), 200
    enter, at = np.sort(rng.integers(0, 100, n)), rng.integers(0, 100, 3 * n)
    real, other = rng.normal(size=(n, 4)), rng.normal(size=(3 * n, 4))
    *_, auc, p, examined, _ = R.examine(real, other, enter, at, 70)
    assert p > .01 and abs(auc - .5) < .15 and examined == (enter >= 70).sum()
    real[:, 2] += 1.5
    tree, _, auc, p, *_ = R.examine(real, other, enter, at, 70)
    assert auc > .7 and p < 1e-6 and R.says(tree, list("abcd"))[1][0][0] == "c"
    assert R.recognised([1e-6, .4, .9]).tolist() == [True, False, False] and not R.recognised([.2, .4]).any()


def test_preferences_are_judged_over_traders():
    rng = np.random.default_rng(3)
    table = np.column_stack([.5 + rng.normal(0, .05, 40), .6 + rng.normal(0, .05, 40)])
    first, second = R.together(["none", "clear"], table)
    assert first["name"] == "clear" and first["p"] < 1e-4 and second["p"] > .01
    assert R.preference(np.array([[2.]] * 30)[:, 0], np.ones(30), np.arange(30)) == 1
    assert R.holm([.01, .04, .5]).tolist() == pytest.approx([.03, .08, .5])


def test_a_copy_enters_after_and_pays():
    t = np.arange(1000) * data.MIN
    price = 100 + np.arange(1000) * .1
    m = {"t": t, "o": price, "c": price + .1, "funding": np.full(1000, np.nan)}
    p = np.array([[1, 10.5 * data.MIN, 20.5 * data.MIN, 100, 101, 1, 0, 0, 0, 0]])
    one, five = R.copied(m, p, 1)[0], R.copied(m, p, 5)[0]
    assert one == pytest.approx(price[21] / price[11] - 1 - R.COST * (1 + price[21] / price[11])) and five != one
    assert R.one_at_a_time([1, 2, 5, 12], 5).tolist() == [1, 12]


def test_our_signals_must_come_before_the_entry():
    times = np.array([100, 200]) * data.MIN
    assert R.share(times, np.array([99, 100, 115, 116, 200]) * data.MIN).tolist() == [False, True, True, False, True]
