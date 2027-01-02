"""The model of all trades: it finds a planted law, never sees results that were not over, and takes one offer at a time."""
import numpy as np
import pytest

pytest.importorskip("lightgbm")
from strategy_audit import run_learning as L                                    # noqa: E402

DAY = 86_400_000
FOLDS = [100 * DAY, 200 * DAY]


def world(n=24_000, seed=1):
    rng = np.random.default_rng(seed)
    enter = np.sort(rng.integers(0, 300 * DAY, n))
    features, at = rng.normal(size=(n // 2, 3)).astype("f4"), rng.integers(0, n // 2, n)
    strategy = rng.integers(0, 2, n)
    y = rng.normal(0, .004, n) - .001 + np.where(features[at, 0] > .5, .004, 0)
    table = L.Table(features, at, np.column_stack([strategy, np.ones(n), np.full((n, len(L.OWN) - 2), 50)]).astype("f4"))
    return table, y, enter, enter + 3_600_000, strategy


NAMES = ["a", "b", "c", *L.OWN]
SMALL = L.PARAMS | {"min_data_in_leaf": 100, "num_leaves": 15, "num_threads": 2}


def teach(table, y, enter, leave):
    return L.teach(table, y, enter, leave, np.ones(len(y)), NAMES, log=lambda *a, **k: None, folds=FOLDS, trees=40, params=SMALL)


def test_a_planted_law_is_found_and_luck_is_not():
    table, y, enter, leave, strategy = world()
    f, report, gain, _ = teach(table, y, enter, leave)
    assert np.isnan(f[enter < FOLDS[0]]).all() and np.isfinite(f[enter >= FOLDS[0]]).all()
    assert all(r["taken_net_bps"] > 20 and r["all_net_bps"] < 10 for r in report) and np.argmax(gain) == 0
    luck = L.exchanged(y, strategy, np.random.default_rng(1))
    assert sorted(luck) == pytest.approx(sorted(y))
    _, bad, _, _ = teach(table, luck, enter, leave)
    assert abs(bad[0]["rank_correlation"]) < .05 < report[0]["rank_correlation"]


def test_an_interrupted_calculation_goes_on_where_it_stopped(tmp_path, monkeypatch):
    import lightgbm as lgb
    table, y, enter, leave, _ = world()
    real, taught = lgb.train, []

    def train(*a, stop=None, **k):
        if len(taught) == stop:
            raise KeyboardInterrupt
        taught.append(1)
        return real(*a, **k)

    def run(where, y=y):
        gains = np.zeros(len(NAMES))
        return *L.teach(table, y, enter, leave, np.ones(len(y)), NAMES, log=lambda *a, **k: None, folds=FOLDS, trees=40, params=SMALL, early=gains, memory=where), gains
    monkeypatch.setattr(lgb, "train", lambda *a, **k: train(*a, stop=1, **k))
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path / "a")
    monkeypatch.setattr(lgb, "train", train)
    f, report, gain, last, early = run(tmp_path / "a")
    assert len(taught) == 2                                                       # the first fold was not taught again
    g, again, other, whole, first = run(tmp_path / "b")
    assert len(taught) == 4 and np.array_equal(f, g, equal_nan=True) and report == again
    assert np.allclose(gain, other) and np.allclose(early, first)
    assert np.array_equal(last.predict(table.take(np.arange(50)), pred_contrib=True), whole.predict(table.take(np.arange(50)), pred_contrib=True))
    run(tmp_path / "a", y + .001)
    assert len(taught) == 6                                                       # other results: nothing old is used


def test_results_that_were_not_over_do_not_change_a_forecast():
    table, y, enter, leave, _ = world()
    f, *_ = teach(table, y, enter, leave)
    later = y.copy()
    later[enter + L.HORIZON >= FOLDS[0] - 7 * DAY] = 1.0                         # closed or not: the month was not over
    g, *_ = teach(table, later, enter, leave)
    now = (enter >= FOLDS[0]) & (enter < FOLDS[1])
    assert (f[now] == g[now]).all() and (f[enter >= FOLDS[1]] != g[enter >= FOLDS[1]]).any()


def test_future_features_do_not_set_bins_for_earlier_folds():
    table, y, enter, leave, _ = world()
    before, *_ = teach(table, y, enter, leave)
    after = table.own.copy()
    after[enter >= FOLDS[1], 2] = np.arange((enter >= FOLDS[1]).sum()) * 1e4
    changed = L.Table(table.features, table.at, after)
    forecast, *_ = teach(changed, y, enter, leave)
    first = (enter >= FOLDS[0]) & (enter < FOLDS[1])
    assert np.array_equal(before[first], forecast[first])
    assert L.rank_correlation(np.zeros(10), np.arange(10), np.ones(10)) == 0


def test_the_lesson_hears_every_source(tmp_path):
    """Words of the news, the economy, other places, the footprint and the made translators reach the model, each at the last hour that was over."""
    (tmp_path / "hypotheses").mkdir()
    (tmp_path / "outside").mkdir()
    np.savez(tmp_path / "minutes.npz", t=np.arange(1000) * 60_000)
    fill = np.arange(0, 1000, 30)
    for k, (file, names) in enumerate({"hypotheses/atoms.npz": ["ROUGH.price_delta@60", "ROUGH.price_delta@5", "TABLE.funding"], "hypotheses/made-atoms.npz": ["GAME.a7@60"], "outside/atoms.npz": ["FORCED.size_late@60"],
                                       "footprint-atoms.npz": ["LADDER.poc_late@60"], "news-atoms.npz": ["NEWS.crypto_late@240", "NEWS.crypto_late@60"], "economy-atoms.npz": ["ECON.fear_place_whole@60"]}.items()):
        np.savez(tmp_path / file, words=np.array(names), fill=fill, atoms=np.stack([100 * k + 10 * i + np.arange(len(fill)) / 100 for i in range(len(names))]).astype("f4"))
    t = np.array([0, 59 * 60_000, 60 * 60_000, 999 * 60_000, 2000 * 60_000])
    names, x = L.words(tmp_path, t)
    assert names == ["ROUGH.price_delta", "GAME.a7", "FORCED.size_late", "LADDER.poc_late", "NEWS.crypto_late", "ECON.fear_place_whole"]
    assert np.allclose(x[:4], np.array([0, 100, 200, 300, 410, 500]) + np.array([0, .01, .02, .33])[:, None]) and np.isnan(x[4]).all()
    was = L.recipe(tmp_path)
    (tmp_path / "economy-atoms.npz").unlink()
    assert was != L.recipe(tmp_path) and was[1] == ["ECON", "FORCED", "LADDER", "NEWS", "ROUGH"]


def test_distances_that_were_known_only_later_are_hidden():
    j = {"price": np.array([100.0, 100.0]), "tp": np.array([101.0, 102.0]), "sl": np.array([99.0, 99.0]), "variant": np.array([0, 1]), "variants": np.array(["BO_BREAK_ALL_BASE", "RV_GRID_ALL_BASE"])}
    tp, sl = L.distances("second_scalper", j)
    assert tp[0] == pytest.approx(100) and sl[0] == pytest.approx(100) and np.isnan([tp[1], sl[1]]).all()
    assert np.isnan(L.distances("grid_baskets", j)).all() and np.isfinite(L.distances("smart_money", j)).all()


def test_a_trade_without_a_stop_counts_at_the_market_after_a_month():
    minute = 60_000
    m = {"t": np.arange(0, 60 * DAY, minute), "c": np.full(60 * 1440, 80.0), "o": np.full(60 * 1440, 100.0), "funding": np.full(60 * 1440, np.nan)}
    m["funding"][[10 * 1440, 40 * 1440]] = .001, .003                            # the second is paid after the horizon
    j = {"entry_ms": np.array([0, 0]), "exit_ms": np.array([60 * DAY, DAY]), "side": np.array([1, 1]), "price": np.array([100.0, 100.0]),
         "gross": np.array([.05, .02]), "net": np.array([.04, .01]), "reason": np.array([4, 0])}
    leave, gross, net, reason = L.at_horizon(m, j)
    assert leave.tolist() == [L.HORIZON, DAY] and reason.tolist() == [2, 0]
    assert gross == pytest.approx([-.2, .02]) and net == pytest.approx([-.2 - .00135 - .001, .01])
    assert L.at_horizon(m, j, funded=False)[2] == pytest.approx([-.20135, .01])
    j["gross"][0], j["net"][0] = .9, .8
    assert L.at_horizon(m, j)[2][0] == pytest.approx(net[0])


def test_the_past_of_a_setting_ends_before_the_entry():
    enter, group = np.array([0, 10, 20, 30, 30]) * DAY, np.array([1, 1, 1, 1, 2])
    over, y = enter + 12 * DAY, np.array([.01, .02, np.nan, .04, .05])
    mean, many = L.past(group, enter, over, y)
    assert many.tolist() == [0, 0, 1, 2, 0] and mean == pytest.approx([0, 0, .01 / 51, .03 / 52, 0])
    y[3:] = 9                                                                    # its own result and later ones change nothing
    assert (L.past(group, enter, over, y)[0] == mean).all()
    late = np.array([0, 400]) * DAY
    assert L.past(np.array([1, 1]), late, late + DAY, np.array([.01, .01]))[1].tolist() == [0, 0]


def test_hints_are_what_luck_did_not_give():
    assert L.hints(["a", "b", "c", "strategy"], np.array([5., 3, 0, 2]), np.array([1., 5, 2, 2])) == {"a": .4}


def test_one_offer_of_a_moment_and_one_position_at_a_time():
    moment, forecast = np.array([1, 1, 2, 3, 3]), np.array([.1, .3, .2, .5, .4])
    q = L.best_offers(np.arange(5), forecast, moment)
    assert q.tolist() == [1, 2, 3]
    assert L.alone(np.array([0, 5, 11]), np.array([10, 20, 12])).tolist() == [True, False, True]


def test_the_table_repeats_the_shared_inputs():
    table, *_ = world(100)
    x = table.take(np.array([3, 7]))
    assert x.shape == (2, 3 + len(L.OWN)) and (x[1, :3] == table.features[table.at[7]]).all()


def test_a_new_source_is_put_into_words_before_it_is_asked_whether_a_lesson_is_due(tmp_path, monkeypatch):
    done = []
    monkeypatch.setattr(L.subprocess, "run", lambda command, check: done.append(command[2].split(".")[1] + " " + command[3]))
    monkeypatch.setattr(L, "marks", lambda d: {})
    monkeypatch.setattr(L, "recipe", lambda d: [3, ["NEWS"] if "run_hypotheses words" in done else []])
    (tmp_path / "audit-learning.json").write_text('{"marks": {}, "recipe": [3, []], "made_ms": 1}', encoding="utf-8")
    assert L.refresh(tmp_path) and done[-2:] == ["run_learning learn", "run_learning publish"]
    done.clear()
    (tmp_path / "audit-learning.json").write_text('{"marks": {}, "recipe": [3, ["NEWS"]], "made_ms": 1}', encoding="utf-8")
    (tmp_path / "learning-published.json").write_text('{"made_ms": 1}', encoding="utf-8")
    assert not L.refresh(tmp_path) and done[-1] == "run_hypotheses words"
