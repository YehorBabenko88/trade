"""Networks: no input knows the future, a planted rule is found, shuffled results teach nothing."""
import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import data, engine, run_neural as rn, run_situations as rs  # noqa: E402

DAY = 1440


def market(n=30 * DAY, seed=1):
    g = np.random.default_rng(seed)
    c = 30_000 * np.exp(np.cumsum(g.normal(0, .0008, n)))
    o = np.r_[30_000, c[:-1]]
    v = g.exponential(5, n)
    buy = v * g.uniform(0, 1, n)
    f = np.full(n, np.nan)
    f[480::480] = .0001
    return {"t": 1_600_041_600_000 + np.arange(n) * 60_000, "o": o, "h": np.maximum(o, c) * 1.0002, "l": np.minimum(o, c) * .9998, "c": c, "v": v, "buy": buy,
            "sell": v - buy, "n": g.integers(1, 50, n).astype("f8"), "oi": 1e4 + np.cumsum(g.normal(0, 1, n)), "funding": f}


def test_no_channel_or_distance_knows_the_future():
    m, at = market(), 20 * DAY
    later = {k: v.copy() for k, v in m.items()}
    for k in later:
        if k != "t":
            later[k][at:] = later[k][at:] * 1.7 + 1
    later["o"][at] = m["o"][at]
    for w in rn.SCALES:
        a, b = rn.channels(m, None, w), rn.channels(later, None, w)
        assert np.array_equal(a[:at + 1], b[:at + 1]) and not np.array_equal(a[at + 1:], b[at + 1:])
    g = np.random.default_rng(0)
    start = np.sort(g.integers(100, at - 100, 200))
    s = {"price": m["c"][start] * (1 + g.normal(0, .02, 200)), "start": start}
    sets = {k: s for k in rn.NEAREST}
    a, b = rn.distances(m, sets, np.array([at])), rn.distances(later, sets, np.array([at]))
    assert all(a[k] == pytest.approx(b[k], nan_ok=True) for k in a)


def test_parts_of_a_fold_do_not_overlap():
    t = np.arange(1000) * data.DAY
    done = t + 3 * data.DAY
    teach, check = rn.split(t, done, 900 * data.DAY)
    assert done[teach].max() < t[check].min() and done[check].max() < 900 * data.DAY - rn.evaluate.EMBARGO_MS
    y = np.arange(3360.)[:, None]
    z = rn.shuffled(y, np.random.default_rng(1))
    assert sorted(z.ravel()) == list(range(3360)) and (z != y).all()


@pytest.mark.parametrize("model", ("LINEAR", "MLP", "SELF", "SHUFFLED"))
def test_a_planted_rule_is_found_and_only_when_it_is_there(model, monkeypatch):
    pytest.importorskip("torch")
    g = np.random.default_rng(5)
    n = 9000
    t = rn.evaluate.ms("2020-03-01") + np.arange(n) * 6 * 3_600_000 // 4
    raw = g.normal(0, 1, (n, 6)).astype("f4")
    y = np.column_stack([.01 * (.5 * raw[:, 0] + g.normal(0, 1, n))] * 3)
    monkeypatch.setattr(rn, "marks", lambda end: [(int(t[6000]), int(t[7500])), (int(t[7500]), int(t[-1]) + 1)])
    seqs = [np.zeros((n, len(rn.CHANNELS)), "f4")] * 2
    out, went, _ = rn.walk(model, t, t + data.DAY, np.arange(n), raw, seqs, y, np.full((n, 1), .01), int(t[-1]) + 1, seeds=1, log=lambda *a, **k: None)
    assert np.isnan(out[:6000]).all()
    if model == "SHUFFLED":                        # forecasts as good as none; their direction is chance
        assert out[6000:, 0].std() < .1 * y[6000:, 0].std()
    else:
        assert np.corrcoef(out[6000:, 0], y[6000:, 0])[0, 1] > .3


def test_policy_learns_from_its_own_profit():
    pytest.importorskip("torch")
    g = np.random.default_rng(6)
    n = 12_000
    raw = np.repeat(g.normal(0, 1, (n // 40, 2)), 40, 0).astype("f4")
    y = (.01 * raw[:, 0] + g.normal(0, .01, n))[:, None].astype("f4")
    p = rn.Policy(raw, np.arange(n), None, y, "table", 0).fit(np.arange(9000), np.arange(9000, 10_500), epochs=6)
    out = np.tanh(p.forecast(np.arange(10_500, n)))[:, 0]
    assert np.corrcoef(out, raw[10_500:, 0])[0, 1] > .6


def test_trades_are_paid_as_everywhere():
    m = market()
    k = rs.Market(m)
    fill = np.arange(2 * DAY, 29 * DAY, 30)
    f = np.random.default_rng(2).normal(0, .003, len(fill))
    tr = rn.price_trades(k, fill, f, 240, .0005)
    assert len(tr) > 50 and (tr.entry[1:] > tr.exit[:-1]).all()
    for r in range(0, len(tr), 9):
        i, j, s = tr.entry[r], tr.exit[r], tr.side[r]
        assert j - i == 239 and s == np.sign(f[tr.signal[r]]) and abs(f[tr.signal[r]]) > .0015 + .0005
        owed = s * np.nansum(m["funding"][i + 1:j + 1] * m["o"][i + 1:j + 1]) / m["o"][i]
        out = m["c"][j] / m["o"][i]
        assert tr.net[r] == pytest.approx((out - 1) * s - .00075 * (1 + out) - owed, abs=1e-12)
        assert tr.mfe[r] == pytest.approx(max((m["h"][i:j + 1].max() / m["o"][i] - 1) if s > 0 else (1 - m["l"][i:j + 1].min() / m["o"][i]), 0))
    p = np.repeat(np.random.default_rng(3).uniform(-1, 1, len(fill) // 16 + 1), 16)[:len(fill)]
    tr = rn.policy_trades(k, fill, p, .25)
    assert len(tr) and (tr.entry[1:] >= tr.exit[:-1]).all() and set(tr.reason) == {engine.TIME}


def test_no_file_of_a_model_replaces_the_inputs_where_case_does_not_matter():
    models = {f"neural-{m}.npz".lower() for m in rn.PRICE_MODELS + rn.META_MODELS}
    text = open(rn.__file__, encoding="utf-8").read()
    fixed = {x.lower() for x in __import__("re").findall(r'"(neural-[a-z]+\.npz)"', text)}
    assert {"neural-inputs.npz", "neural-signals.npz", "neural-trades.npz"} <= fixed and not fixed & models
