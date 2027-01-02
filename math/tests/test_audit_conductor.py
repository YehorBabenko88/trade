"""The conductor: it knows only what was over, chooses by it, and finds an advantage where there is one."""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "math/scripts"))
pytest.importorskip("numba")
from strategy_audit import conductor as co, data, evaluate  # noqa: E402

START, HOUR = evaluate.ms("2020-06-01"), 3_600_000


def made(n=60_000, seed=1, good=True):
    """Six methods; the first earns in a calm market and loses in a wild one, the second the other way round, the rest lose."""
    rng = np.random.default_rng(seed)
    o = object.__new__(co.Offers)
    enter = np.sort(START + rng.integers(0, int(6.4 * 365 * 24 * 60), n) * data.MIN)
    unit, side = rng.integers(0, 6, n), rng.choice((-1, 1), n)
    vol = (enter // (20 * data.DAY)) % 3
    edge = np.select([(unit == 0) & (vol == 0), (unit == 1) & (vol == 2)], [.004, .004], -.002) if good else np.full(n, -.001)
    net = edge + rng.normal(0, .006, n)
    leave = enter + rng.integers(1, 300, n) * data.MIN
    cells = {k: np.zeros(n, "i8") for k in co.CONTEXTS}
    cells["VOL"] = vol.astype("i8")
    for k, c in co.CONTEXTS.items():
        if k not in ("NONE", "VOL"):
            cells[k] = rng.integers(0, c, n)
    o.names, o.enter, o.leave, o.over, o.unit, o.net, o.cells = [f"M{k}" for k in range(6)], enter, leave, enter + 300 * data.MIN, unit, net, cells
    o.by_over = np.argsort(o.over, kind="stable")
    o.q = {"allowed": rng.random(n) < .5, "enter": enter}
    return o


def test_the_past_is_what_was_over():
    o = made(3000)
    mean, error, many, own = co.past_of(o.enter, o.over, o.by_over, o.unit, o.cells["VOL"], o.net, 6, 3, 90 * data.DAY, 50, o.unit)
    for i in (10, 500, 2999):
        old = o.over < o.enter[i]
        w = .5 ** ((o.enter[i] - o.over) / (90 * data.DAY)) * old
        y, mine, cell = np.clip(o.net, -.05, .05), o.unit == o.unit[i], o.cells["VOL"] == o.cells["VOL"][i]
        mu = (w * y * mine).sum() / ((w * mine).sum() + 50)
        assert own[i] == pytest.approx(mu, abs=1e-8) and many[i] == pytest.approx((w * mine * cell).sum(), rel=1e-5)
        assert mean[i] == pytest.approx(((w * y * mine * cell).sum() + 50 * mu) / ((w * mine * cell).sum() + 50), abs=1e-7)


def test_places_are_free_only_after_the_minute_of_the_exit():
    enter, leave, unit = np.array([1, 2, 5, 5, 6, 9]), np.array([5, 3, 8, 7, 7, 9]), np.array([0, 1, 0, 1, 2, 0])
    score = np.array([.3, .9, .2, .1, .4, .0])
    best = co.best_of_minute(enter, score)
    assert best.tolist() == [0, 1, 2, 4, 5]
    assert co.take(best, score, enter, leave, unit, 0., 1).tolist() == [0, 4]                     # the second finds no place, the third begins in the minute of the exit
    assert co.take(best, score, enter, leave, unit, -1., 3).tolist() == [0, 1, 4, 5]                 # method 0 is still open at 5


def test_it_finds_the_method_of_each_regime_and_nothing_in_luck():
    o = made()
    table = {co.title("VOL", s): (s, o.taken("VOL", s)) for s in [(90, 50, 1, 0, 1), (90, 50, 0, 10, 1), (30, 50, 0, 0, 1)]}
    rows, slots, periods = co.walk(o, table)
    vol, unit = o.cells["VOL"][rows], o.unit[rows]
    assert len(periods) == len(co.FOLDS) and o.net[rows].mean() > .002
    assert np.mean(((unit == 0) & (vol == 0)) | ((unit == 1) & (vol == 2))) > .85
    everywhere = o.taken("NONE", (90, 50, 1, 0, 1))
    assert o.net[rows].mean() > o.net[everywhere].mean() + .001 if len(everywhere) else True
    rec = co.record(o, "COND_VOL", rows, slots, periods, 1000)
    assert rec["walk_forward"]["net_bps"] > 20 and rec["methods"]["M0"] > 0 and rec["walk_forward"]["growth_pct"] > 0
    nothing = made(good=False)
    r, s, p = co.walk(nothing, {co.title("VOL", q): (q, nothing.taken("VOL", q)) for q in [(90, 50, 0, 0, 1), (30, 50, 0, 0, 1)]}, care=co.CARE)
    assert all(x["variant"] == "ASIDE" for x in p) and not len(r)


def test_choices_do_not_change_when_the_future_is_cut_away():
    o = made(20_000)
    for policy in ("VOL", "ALL", "RULES"):
        s = (90, 50, 0, 0, 3)
        assert co.honest(o, policy, s, o.taken(policy, s)) == 0
    o.over = o.enter.copy()                                                                         # results known at the entry: the check must see it
    o.by_over = np.argsort(o.over, kind="stable")
    rows = co.take(np.arange(len(o.enter)), o.net, o.enter, o.leave, o.unit, 0., 3)
    assert co.honest(o, "VOL", s, rows) > 0


def test_the_crowd_is_counted_before_the_minute():
    minute, unit, side = np.array([0, 0, 5, 5, 6, 40]), np.array([0, 1, 2, 0, 3, 1]), np.array([1, 1, -1, 1, 1, 1])
    assert co.crowd_of(minute, unit, side, 4, 30).tolist() == [0, 0, -2, 2, 1, 0]


def test_surroundings():
    names = ["volatility_rank", "ret_1d", "volatility_1d", "vwap_day", "delta_15m", "speed_x", "hour", "weekday", "funding", "oi_1d",
             *(f"{k}_{t}_{w}" for k, t in (("LVL", "4H"), ("LVL", "1D"), ("LVL", "1W"), ("POC", "4H"), ("POC", "1D")) for w in ("front", "back"))]
    row = dict.fromkeys(names, 1.0) | {"volatility_rank": 2, "ret_1d": .03, "volatility_1d": .03, "delta_15m": -.3, "speed_x": 2, "hour": 14, "weekday": 2, "funding": -1e-4, "oi_1d": .01, "POC_1D_back": .05}
    x = np.array([[row[n] for n in names], [np.nan] * len(names)])
    c = {k: v[0] for k, v in co.surroundings(x, names, np.array([1, 1]), np.array([START, START]), None).items()}
    told = {k: co.WORDS[k][c[k]] for k in ("VOL", "TREND", "PLACE", "FLOW", "SESSION", "DERIV", "NEWS", "ECON")}
    assert told == {"VOL": "бурно", "TREND": "день по направлению сделки", "PLACE": "у POC позади", "FLOW": "быстрая лента, дельта против", "SESSION": "США",
                    "DERIV": "фандинг платит сделке, ОИ растёт", "NEWS": "новости неизвестны", "ECON": "экономика неизвестна"}
    assert c["REGIME"] == 8 and all(0 <= c[k] < n for k, n in co.CONTEXTS.items() if k in c)
    assert all(len(w) == co.CONTEXTS[k] for k, w in co.WORDS.items())


def test_every_method_gets_the_past_of_another():
    o = made()
    s = (90, 50, 0, 0, 1)
    own, other = o.taken("VOL", s), o.taken("VOL", s, co.strangers(o.names)[o.unit])
    assert o.net[own].mean() > o.net[other].mean() + .001                       # new names for both the memory and the question would change nothing
    p = co.strangers([str(k) for k in range(50)])
    assert sorted(p) == list(range(50)) and (p != np.arange(50)).all() and len(co.settings()) == 192
