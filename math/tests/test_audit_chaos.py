"""Chance, uncertainty, chaos: each number on series whose answer is known, and rules that cannot see the future."""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "math/scripts"), str(ROOT / "math/tests")]
pytest.importorskip("numba")
from strategy_audit import chaos as ch, chaos_methods as cm, known, run_known as rk  # noqa: E402
from test_audit_known import walk  # noqa: E402

N = ch.LENGTH


def read(x):
    out = np.empty(len(ch.NAMES))
    ch.measure(np.asarray(x, "f8"), ch.COS, ch.SIN, ch.FREQUENCIES, ch.BASES, ch.GROWTH, out)
    return dict(zip(ch.NAMES, out))


def mean(make, runs=300):
    got = [read(make(np.random.default_rng(k))) for k in range(runs)]
    return {n: np.mean([g[n] for g in got]) for n in ch.NAMES}


def ar(rng, a):
    e, x = rng.normal(size=N + 50), np.zeros(N + 50)
    for i in range(1, N + 50):
        x[i] = a * x[i - 1] + e[i]
    return x[50:]


def logistic(rng, r=4.):
    x = [rng.uniform(.1, .9)]
    for _ in range(N + 49):
        x.append(r * x[-1] * (1 - x[-1]))
    return np.array(x[50:])


COIN = mean(lambda rng: rng.normal(size=N))


def test_a_coin_is_a_coin():
    for n in ("runs", "arcsine", "records", "drift", "analog", "bubble", "slowing"):
        assert abs(COIN[n]) < .15, n
    assert abs(COIN["vratio"]) < .3 and .45 < COIN["dfa"] < .65 and COIN["zero_one"] > .8 and COIN["nonlinear"] < 0


def test_memory_is_seen_by_every_measure_of_it():
    runs_on, turns = mean(lambda rng: ar(rng, .5), 100), mean(lambda rng: ar(rng, -.5), 100)
    assert runs_on["runs"] < -2 and turns["runs"] > 2
    assert runs_on["vratio"] > 2 and turns["vratio"] < -1.7                                         # it cannot fall below -3.3
    assert runs_on["dfa"] > COIN["dfa"] + .1 and turns["dfa"] < COIN["dfa"] - .1


def test_deterministic_chaos_is_told_from_noise():
    c = mean(lambda rng: logistic(rng) - .5, 60)
    assert c["analog"] == pytest.approx(0, abs=.3) and c["nonlinear"] > .8            # no straight rule sees it, like moments do
    assert c["forbidden"] > COIN["forbidden"] + .2 and c["complexity"] > COIN["complexity"] + .1
    assert c["dimension"] < COIN["dimension"] - .5 and c["sample"] < COIN["sample"] - .5 and c["lyapunov"] > 0
    wave = read(np.sin(np.arange(N) * .7))
    assert wave["zero_one"] < .3 < c["zero_one"]
    assert wave["sample"] < .7


def test_the_next_value_of_the_map_is_forecast():
    hits = []
    for k in range(60):
        rng = np.random.default_rng(k)
        x = logistic(rng)
        z = (4 * x[-1] * (1 - x[-1]) - x.mean()) / x.std()
        hits.append(abs(read(x)["analog"] - z) < .7)
    assert np.mean(hits) > .8


def test_uncertainty_of_time_and_frequency():
    t = np.arange(N)
    packet = np.exp(-((t - 48) / 6) ** 2)
    assert read(packet - packet.mean() * 0)["gabor"] < COIN["gabor"] and read(packet)["entropic"] < COIN["entropic"] - .1
    rng = np.random.default_rng(1)
    bursts = rng.normal(size=N) * np.where(t // 12 % 2, 5, .2)
    assert read(bursts)["volvol"] > 2 * COIN["volvol"]


def test_growth_to_a_critical_time_has_its_sign():
    t = np.arange(N + 1)
    left = N + 4 - t
    path = -np.sqrt(left) * (1 + .3 * np.cos(9 * np.log(left)))
    noise = np.random.default_rng(3).normal(size=N) * .02
    assert read(np.diff(path) + noise)["bubble"] > .05 and read(-np.diff(path) + noise)["bubble"] < -.05


def test_records_arcsine_and_drift_follow_a_trend():
    x = np.random.default_rng(0).normal(size=N) + .5
    r = read(x)
    assert r["arcsine"] > .9 and r["records"] > 1.5 and r["drift"] > 2
    assert read(-x)["drift"] == pytest.approx(-r["drift"])


M = walk(400_000)


def test_no_rule_sees_the_future():
    whole, cut = known.Frame(M, 15), known.Frame({k: v[:300_000] for k, v in M.items()}, 15)
    for name, f in cm.METHODS.items():
        a, b = f(whole), f(cut)
        keep = a["i"] < cut.n
        for k in ("i", "side", "stop"):
            assert np.array_equal(a[k][keep], b[k], equal_nan=True), (name, k)


def test_rules_speak_and_fades_answer():
    x = known.Frame(M, 15)
    silent = [n for n in cm.RULES if not len(cm.METHODS[n](x)["i"])]
    assert not silent
    for n in cm.RULES:
        a, b = cm.METHODS[n](x), cm.METHODS[n + "_FADE"](x)
        assert np.array_equal(a["i"], b["i"]) and np.array_equal(a["side"], -b["side"])
    assert rk.CHAOS.methods is cm.METHODS


def test_words_take_the_last_bar_that_was_over():
    fill = np.array([10_000, 200_001, 399_000])
    w = ch.words(M, fill)
    assert len(w) == 3 * len(ch.NAMES) and all("_whole@" in k for k in w)
    b = known.Frame(M, 60)
    k = np.flatnonzero(b.b["i1"] <= fill[1])[-1]
    assert w["CHAOS.dfa_whole@60"][1] == pytest.approx(ch.measures(b.c[:k + 1])["dfa"][-1])
