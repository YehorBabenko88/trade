"""Winners against losers: a planted condition is found and helps, nothing is found in luck, nothing later than the past is used."""
import numpy as np
import pytest

pytest.importorskip("lightgbm")
from strategy_audit import run_learning as L, winners_losers as W               # noqa: E402

DAY = 86_400_000
NAMES = ["delta_15m", "speed_x", "imbalance", "hour"]


def world(effect, n=20_000, seed=3):
    """Five years; a high delta adds ``effect`` to the result, the other parameters mean nothing."""
    rng = np.random.default_rng(seed)
    start = W.FOLDS[0] - 500 * DAY
    enter = np.sort(rng.integers(start, W.SEALED + 200 * DAY, n))
    x = np.column_stack([rng.normal(size=n), rng.normal(size=n), rng.normal(size=n), enter // 3_600_000 % 24]).astype("f4")
    x[enter < W.FOLDS[1], 2] = np.nan                                            # the order book begins later
    y = rng.normal(-.001, .01, n) + effect * (x[:, 0] > .85)
    q = {"source": ("s", "1.0"), "variants": np.array(["A_BASE"]), "variant": np.zeros(n, "i8"), "id": np.arange(n), "side": np.ones(n), "enter": enter, "leave": enter + 3_600_000, "net": y,
         "gross": y + .001, "reason": np.zeros(n), "price": np.full(n, 100.0), "tp_px": np.full(n, 101.0), "sl_px": np.full(n, 99.0), "tp": np.full(n, 100.0), "sl": np.full(n, 100.0), "dropped": 0}
    return q, x


def test_a_condition_of_the_winners_is_found_and_improves_the_second_run():
    q, x = world(.004)
    rec, kept = W.one("S", q, x, NAMES, int(q["enter"][-1]) + 40 * DAY, 100)
    W.finish([rec])
    top = rec["patterns"][0]
    assert (top["feature"], top["kind"], top["piece"]) == ("delta_15m", "good", 5) and top["of_winners"] > top["of_losers"] + .05
    r = rec["rules"]
    assert r["TOP"]["better"] and r["TREE"]["better"] and r["TOP"]["walk"]["better_by_bps"] > 15 and r["TOP"]["sealed"]["better_by_bps"] > 10
    assert not r["LUCK"]["better"] and abs(r["LUCK"]["walk"]["better_by_bps"]) < 8
    assert rec["common"]["speed_x"] > .97 > rec["common"]["delta_15m"]
    assert len(kept) == W.STORED and kept.shape[1] == 14


def test_nothing_is_found_where_winners_and_losers_are_alike():
    found = []
    for seed in range(4):
        q, x = world(0, 8000, seed)
        rec, _ = W.one("S", q, x, NAMES, int(q["enter"][-1]) + 40 * DAY, 100, with_tree=False)
        W.finish([rec])
        found.append(rec["rules"]["TOP"]["better"])
        assert rec["same_share"] > .95 and len(rec["patterns"]) <= 1
    assert not any(found)


def test_a_decision_does_not_change_with_what_came_later():
    q, x = world(.004, 8000)
    y, enter = q["net"], q["enter"]
    own = np.zeros((len(y), 1), "f4")
    a, *_ = W.again(x, own, NAMES, y, enter)
    mark = W.FOLDS[4]
    later, z = y.copy(), x.copy()
    later[enter + L.HORIZON >= mark - L.WEEK] = -1.0
    z[enter >= W.FOLDS[5]] = 9
    b, *_ = W.again(z, own, NAMES, later, enter)
    now = (enter >= mark) & (enter < W.FOLDS[5])
    for rule in ("TOP", "NO_BAD", "TREE"):
        assert (a[rule][now] == b[rule][now]).all() and (a[rule][enter < W.FOLDS[0]] == -1).all()


def test_a_result_that_lives_in_one_half_or_in_a_missing_value_is_no_pattern():
    rng = np.random.default_rng(1)
    n, week = 6000, np.repeat(np.arange(100), 60)
    x = rng.normal(size=(n, 2)).astype("f4")
    x[week < 50, 1] = np.nan
    y = rng.normal(0, .01, n) + np.where(x[:, 0] > .85, np.where(week < 50, .02, -.002), 0) - .02 * (week < 50)
    c = W.cube(W.codes_of(x, W.edges_of(x, ["a", "b"])), y, week, 100)
    w = W.patterns(c)
    assert not w[0].any() and w[1, 0] == 0


def test_the_difference_and_its_interval():
    rng = np.random.default_rng(2)
    week, take = np.repeat(np.arange(100), 50), rng.random(5000) < .3
    y = rng.normal(0, .01, 5000) + .003 * take
    d, (lo, hi), p = W.difference(week, y, take)
    assert d == pytest.approx(y[take].mean() - y.mean()) and lo < d < hi and p < .01
    assert W.difference(week, y, np.ones(5000, "?")) == (0.0, [0.0, 0.0], 1.0)
    assert W.difference(week, y, ~take)[2] > .9


def test_methods_and_versions():
    names = {("known_methods", "KNOWN_1H_DIVERGENCE_MACD_WF"): "DIVERGENCE_MACD", ("smart_money", "SMC_5M_SWEEPEQ_BASE"): "SMC_SWEEPEQ", ("footprint_scalp", "FP_VOL_UNFIN_OFF_WF"): "UNFIN",
             ("flow_scalp", "FL_ABSORB_ALL_BASE"): "ABSORB", ("level_situations", "LS_POC_4H_RETESTOK_T_BASE"): "RETESTOK_T", ("grid_baskets", "GRID_L_WAIT_TREND_BEST"): "GRID_L_WAIT",
             ("untouched_levels", "UR_LVL_1D_BOUNCE_BIG_TRADES_WF"): "UR_LVL_1D_BOUNCE", ("untouched_levels", "UT_POC_4H_YOUNG_BASE"): "UT_POC_4H", ("second_scalper", "RV_TURN_WALL_WF"): "RV_TURN",
             ("strategy_audit", "BOOK_FLOW_2026"): "BOOK_FLOW", ("legacy_grid", "LOW_TP20"): "LOW_TP20",
             ("price_action", "PA_15M_PIN_ZONE2_WF"): "PIN"}
    assert {k: W.unit(*k) for k in names} == names
    assert W.newest([("a", "1.0"), ("a", "2.0"), ("a", "10.0"), ("b", "1.0")]) == [("a", "10.0"), ("b", "1.0")]


def test_the_record_of_all_and_what_is_stored():
    from strategy_audit import winners_publish as P
    records = []
    for name, effect in (("A", .004), ("B", 0)):
        q, x = world(effect, 8000)
        records.append(W.one(name, q, x, NAMES, int(q["enter"][-1]) + 40 * DAY, 100)[0])
    q, x = world(0, 8000)
    few = {k: v[:100] if isinstance(v, np.ndarray) and len(v) == 8000 else v for k, v in q.items()}
    records.append(W.one("C", few, x[:100], NAMES, int(q["enter"][-1]) + 40 * DAY, 100)[0])
    W.finish(records)
    s = P.summary({"records": records, "made_ms": 1})
    assert (s["strategies"], s["judged"], s["better"]["TOP"], s["better"]["LUCK"]) == (3, 2, 1, 0)
    assert s["rows"][0]["name"] == "WL_A" and s["rows"][0]["better"] and s["rows"][0]["kept_net"] > s["rows"][0]["net"] and s["common_patterns"][0]["feature"] == "delta_15m"
    c = P.configs(records[0])
    assert [r["config"] for r in c] == ["ALL", *W.RULES] and c[1]["trades"] < c[0]["trades"]
    assert P.finite({"a": [float("nan"), 1.0]}) == {"a": [None, 1.0]}


def test_copies_of_an_entry_do_not_hide_the_losers():
    """Three settings with one stop and three targets: their losers are alike, their winners are not. The mean must stay."""
    rng = np.random.default_rng(5)
    n = 30_000
    enter, side, won = np.repeat(np.arange(n), 3), np.ones(3 * n, "i8"), np.repeat(rng.random(n) < .4, 3)
    net = np.where(won, np.tile([.01, .02, .03], n), -.01)
    k = W.by_lot(enter, side)
    assert len(k) == n and (np.diff(enter[k]) > 0).all() and net[k].mean() == pytest.approx(net.mean(), abs=3e-4)
    assert (net[k] > 0).mean() == pytest.approx(won.mean()) and len(W.by_lot(enter[:0], side[:0])) == 0


def test_a_reason_says_whether_it_speaks_for_the_entry_or_against_it():
    from strategy_audit import winners_publish as P
    for effect, sign in ((.004, 1), (-.004, -1)):                                # a high delta helps in one world and hurts in the other
        q, x = world(effect, 8000)
        _, why, _ = W.again(x, np.zeros((len(x), 1), "f4"), NAMES, q["net"], q["enter"], with_tree=False)
        told = {tuple(r[1:]) for w in why for r in P.because(w, NAMES) if r[0] == "delta_15m" and r[1] == 5}
        assert told == {(5, sign)}
    assert P.because([-1, 20 * 1 + 13, -1], ["a", "b"]) == [["b", 3, -1]]
