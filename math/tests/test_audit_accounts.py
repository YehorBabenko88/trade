"""Positions in steps, quotes, pairs: money counted twice, nothing known too early."""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "math/scripts"), str(ROOT / "math/tests")]
pytest.importorskip("numba")
from strategy_audit import accounts as A, data, engine  # noqa: E402
from test_audit_known import walk  # noqa: E402

M = walk(700_000)
AWAY = {k: np.log(M["c"]) + np.random.default_rng(i).normal(0, 2e-4, len(M["c"])) for i, k in enumerate(("futures", "spot", "coinbase"))}
ALL = dict(A.strategies(M, AWAY))


def test_steps_first_in_first_out():
    a, b, s = A._steps(np.array([1, 2, 3, 4, 5]), np.array([2, 3, 1, -1, 0]))
    assert list(zip(a.tolist(), b.tolist(), s.tolist())) == [(1, 3, 1), (1, 3, 1), (2, 4, 1), (4, 5, -1)]


def test_every_trade_survives_the_second_reading():
    assert set(A.DEFAULTS) == set(ALL)
    for name, v in ALL.items():
        assert A.DEFAULTS[name] in v, name
        for k, tr in v.items():
            assert A.verify(M, name, tr) == {}, (name, k)
    tr = ALL["TREND_LS"]["28/0.3"]
    assert len(tr) > 20
    tr = tr.take(np.ones(len(tr), bool))
    tr.net[0] += 1e-3
    assert "account" in A.verify(M, "TREND_LS", tr)


def test_the_future_changes_nothing():
    cut = 500_000
    m = {k: v[:cut] for k, v in M.items()}
    early = dict(A.strategies(m, {k: v[:cut] for k, v in AWAY.items()}))
    seen = 0
    for name, v in ALL.items():
        for k, tr in v.items():
            x = early[name][k]
            a, b = tr.exit < cut - 2_000, x.exit < cut - 2_000                                          # what ends well before the cut
            one, two = (sorted(zip(q.entry[w].tolist(), q.exit[w].tolist(), q.net[w].round(10).tolist())) for q, w in ((tr, a), (x, b)))
            assert one == two, (name, k)
            seen += len(one)
    assert seen > 1_000


def test_size_follows_the_volatility():
    c = 100 * np.exp(np.cumsum(np.tile([.01, -.01], 200)))
    w = A.sized(c, np.ones(400), .3)
    assert (w[:30] == 0).all() and w[-1] == round(.3 / (.01 * np.sqrt(365)) / .25)
    assert A.sized(c, np.ones(400) * -50, .3).min() == -A.MOST


def test_channel_goes_in_and_out():
    c = np.r_[np.arange(10, 21.), 18, 15, 14, 15]
    assert A._channel(c, 5).tolist() == [0] * 4 + [1] * 8 + [0] * 3                                       # the stop: the middle of 16 to 20


def bars(rows):
    o, h, l, c = np.array(rows, float).T                                                               # noqa: E741
    return np.arange(len(o)) * 60_000, o, h, l, c


def quoted(rows, **kw):
    t, *x = bars(rows)
    return [tuple(q.tolist()) for q in A._quotes(t, *x, np.full(len(t), .01), np.empty(0, "i8"), 1.0, kw.get("most", 1), 0.0, kw.get("old", 100), .1)]


def test_quotes_fill_only_when_passed():
    still = (100, 100, 100, 100)
    a, b, s, p, q, how = quoted([still, (100, 100, 98, 100), still, (100, 102, 100, 101), still, still])
    assert (a, b, s, how) == ((1,), (3,), (1,), (0,)) and p[0] == pytest.approx(99) and q[0] == pytest.approx(101)
    assert quoted([still, (100, 100, 99, 100), still, still])[0] == ()                                  # only touched
    a, b, s, p, q, how = quoted([still, (100, 102, 98, 98.5), (98.5,) * 4, (98.5,) * 4])                 # both passed: the one that loses
    assert s == (1,) and how == (1,) and q == (98.5,)
    assert quoted([still, (100, 100, 98, 99)] + [(99,) * 4] * 8, old=3)[1] == (4,)


def test_a_pair_earns_the_payments():
    n = 60 * 24 * 40
    flat = np.full(n, 1e4)
    m = {"t": int(np.datetime64("2024-02-01", "ms").astype("i8")) + np.arange(n) * 60_000, "o": flat, "h": flat, "l": flat, "c": flat, "funding": np.full(n, np.nan)}
    m["funding"][m["t"] % engine.FUNDING_MS == 0] = 2e-4
    tr = A.carry(m, np.log(flat))["3/1"]
    assert len(tr) == 1 and tr.gross[0] == 0
    paid = ((np.isfinite(m["funding"])) & (np.arange(n) > tr.entry[0]) & (np.arange(n) <= tr.exit[0])).sum() * 2e-4
    assert tr.net[0] == pytest.approx(paid - 2 * (A.SPOT_FEE + A.TAKER + 2 * A.SLIP))
    assert A.expected(np.array([0., 1e-3, -1e-3])).tolist() == pytest.approx([1e-4, 5e-4, -5e-4])


def test_references():
    r = {x["strategy"]: x for x in A.references(M)}
    d = data.resample(M, 1440)
    paid = np.nansum(M["funding"] * M["o"]) / d["c"][0]
    assert r["PF_HOLD"]["put_in"] == 1 and abs(r["PF_HOLD"]["end"] - d["c"][-1] / d["c"][0] + paid) < .03
    assert r["PF_DCA"]["put_in"] == pytest.approx(len(d["t"]) / 7, abs=1.01) and r["PF_DCA_DIP"]["put_in"] < r["PF_DCA"]["put_in"]
