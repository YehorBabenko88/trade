"""Monte Carlo: an edge is seen, luck is not, moved trades keep their shape, and the account adds up."""
import json
import math

import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import monte_carlo as mc  # noqa: E402

G = np.random.default_rng(2)


def test_luck_is_uniform_without_an_edge_and_the_best_of_many_is_not_remarkable():
    x = G.standard_t(4, (400, 200)) + .8 * G.normal(size=(1, 200))               # they share the market
    t, p, best = mc.luck(x, 1000)
    assert abs((p < .5).mean() - .5) < .35 and (t > np.quantile(best, .95)).sum() <= 2
    x[7] += .8
    t, p, best = mc.luck(x, 1000)
    assert p[7] < .002 and t[7] > np.quantile(best, .95) and np.argmax(t) == 7
    alone = G.normal(size=(1, 300))
    assert mc.luck(alone, 2000)[1][0] == pytest.approx(.5 * math.erfc(mc.luck(alone, 10)[0][0] / math.sqrt(2)), abs=.04)


def test_moved_trades_keep_side_and_length():
    logp = np.cumsum(np.full(1000, .001))
    out = mc._moved(logp, np.ones(1000), np.array([10, 20]), np.array([15, 40]), np.array([1.0, 1.0]), np.array([100, 990]))
    assert out == pytest.approx([.0125, .0125])                                  # round the end only trades that fit
    assert mc._moved(logp, np.ones(1000), np.array([10]), np.array([15]), np.array([-1.0]), np.array([5]))[0] == pytest.approx(-.005)


def test_the_account_of_a_steady_winner_and_of_a_sure_loser():
    a, b = mc.account(np.full(80, .001), G), mc.account(np.full(80, -.02), G)
    assert a["1"] == {"middle_pct": 5.2, "years_with_loss": 0, "drawdown_95_pct": 0, "half_lost": 0} and a["10"]["middle_pct"] == 52
    assert b["1"]["years_with_loss"] == 1 and b["1"]["half_lost"] == 1 and b["1"]["drawdown_95_pct"] == pytest.approx(104)


def test_positions_open_at_once():
    assert mc.at_once(np.arange(100) * 10, np.arange(100) * 10 + 5) == 1 and mc.at_once(np.arange(100) * 10, np.arange(100) * 10 + 45) == 5


def test_a_whole_run_finds_the_strategy_that_knows_and_repeats_only_after_a_change(tmp_path, monkeypatch):
    start, n = mc.evaluate.ms("2024-01-01"), 500 * 1440
    logp = np.cumsum(G.normal(0, 5e-4, n)) + 10
    m = {"t": start + 60_000 * np.arange(n), "o": np.exp(logp)}
    monkeypatch.setattr(mc.data, "load", lambda directory: m)
    monkeypatch.setattr("strategy_audit.seconds.pace", lambda: None)
    (tmp_path / "journal").mkdir()
    k = np.sort(G.integers(2000, n - 500, 3000))
    side = G.choice((-1, 1), 3000).astype("i4")                                  # the first variant is right 85 times of a hundred
    variant = np.r_[np.full(1500, 1), np.full(1500, 2)].astype("i4")
    k = np.r_[np.sort(G.permutation(k)[:1500]), np.sort(G.permutation(k)[:1500])]
    move = logp[k + 60] - logp[k]
    side[:1500] = np.where(G.random(1500) < .85, np.sign(move[:1500]), -np.sign(move[:1500]))
    gross = side * np.expm1(move)
    columns = {"variant": variant, "id": np.arange(3000), "entry_ms": m["t"][k], "exit_ms": m["t"][k + 60], "side": side, "price": m["o"][k], "gross": gross, "net": gross - .0012, "reason": np.zeros(3000, "i4"), "tp": gross, "sl": gross}
    np.savez(tmp_path / "journal" / "toy-1.0.npz", mark="1", variants=np.array(["KNOWS", "COIN"]), **columns)
    assert mc.due(tmp_path)
    mc.run(tmp_path)
    x = json.loads(mc.file_of(tmp_path).read_text(encoding="utf-8"))
    rows = {r["name"]: r for r in x["rows"]}
    assert rows["KNOWS"]["entry_p"] < .01 and rows["KNOWS"]["remarkable"] and not rows["COIN"]["remarkable"] and .005 < rows["COIN"]["entry_p"] < .995
    assert not mc.due(tmp_path) and mc.summary(tmp_path)["best"][0]["name"] == "KNOWS"


def test_open_losers_are_counted_every_week_and_closed_at_the_end():
    W, hour = mc.WEEK, 3_600_000
    prices = np.array([90.0, 80.0, 70.0])                                                # the price at the end of each week
    enter, leave = np.array([hour, hour, 2 * hour]), np.array([5 * hour, 100 * W, W + hour])
    side, price = np.array([1.0, 1.0, -1.0]), np.array([100.0, 100.0, 100.0])
    gross = np.array([.01, .5, .12])
    weekly, net = mc.by_week(0, 3, enter, leave, side, price, gross, gross - .001, prices)
    assert np.allclose(net, [.009, -.301, .119])                                         # the second one never closed: valued at 70, its later profit is unknown
    assert np.allclose(weekly, [.009 - .1 + .1, -.1 + .119 - .1, -.301 + .2])
    assert np.isclose(weekly.sum(), net.sum())
