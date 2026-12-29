"""Cluster strategies: entries only after the pattern is known, sums only of the past."""
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from strategy_audit import data, run_clusters as rc  # noqa: E402

MIN = data.MIN


def minutes(n=6000, seed=1):
    r = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(r.normal(0, 2e-4, n)))
    o = np.r_[100, c[:-1]]
    return {"t": np.arange(n, dtype="i8") * MIN, "o": o, "h": np.maximum(o, c) * 1.0001, "l": np.minimum(o, c) * .9999, "c": c,
            "funding": np.full(n, np.nan)}


def test_orders_fill_at_the_open_of_the_minute_the_pattern_is_known():
    m = minutes()
    known = np.arange(60, 60 + 90 * 60, 60, dtype="i8") * MIN
    out = {}
    rc.trades(m, "15m", known, np.ones(len(known), "i8"), np.full(len(known), 1.0), out, "x", holds=(1,), stops=(3.0,))
    tr = out["15m/x/1b/sl3"]
    assert (m["t"][tr.entry] == known[:len(tr)]).all() and (tr.side == 1).all()
    # Opposite patterns of one moment cancel; a moment that is not stored gives no trade.
    both = np.repeat(known, 2)
    out = {}
    rc.trades(m, "15m", both, np.tile([1, -1], len(known)), np.full(len(both), 1.0), out, "x")
    rc.trades(m, "15m", known + 1, np.ones(len(known), "i8"), np.full(len(known), 1.0), out, "y")
    assert out == {}


def test_sums_and_medians_never_see_the_current_value():
    v = np.arange(100, dtype="f8")
    s = rc.last_sum(v, 10)
    assert s[50] == v[40:50].sum()
    v[50:] = 1e9
    assert rc.last_sum(v, 10)[50] == s[50]
    x = np.random.default_rng(0).random(400)
    a = rc.stronger(x)
    y = x.copy(); y[300:] = -1
    assert (rc.stronger(y)[:300] == a[:300]).all() and not a[:50].any() and .3 < a[50:].mean() < .7


def test_atr_uses_closed_bars_only():
    m = minutes()
    b = data.resample({**m, "v": m["o"], "buy": m["o"], "sell": m["o"], "n": m["o"]}, 15)
    at = b["t"][100] + 15 * MIN
    before = rc.atr_known(b, np.array([at - 1]))
    b["h"][100] *= 2
    assert rc.atr_known(b, np.array([at - 1])) == before and rc.atr_known(b, np.array([at])) > before


def test_retest_waits_until_the_price_left_and_came_back():
    n = 200
    px = np.full(n, 100.0); px[20:40] = 105.0; px[40:] = 101.0
    m = {"t": np.arange(n, dtype="i8") * MIN, "l": px - .1, "h": px + .1}
    e = {"t": np.array([0]), "known": np.array([10 * MIN]), "side": np.array([1]), "lo": np.array([99.0]), "hi": np.array([101.0])}
    known, side, atr = rc.retests(m, e, np.array([2.0]), 15)
    assert known.tolist() == [41 * MIN] and side.tolist() == [1]


def test_followed_return_is_signed_and_nan_across_a_hole():
    m = minutes(200)
    keep = np.r_[0:100, 110:200]
    h = {k: v[keep] for k, v in m.items()}
    r = rc.followed(h, np.array([10, 95]) * MIN, np.array([-1, 1]), 20)
    assert r[0] == pytest.approx(-(m["o"][30] / m["o"][10] - 1)) and np.isnan(r[1])


def test_book_rows_join_the_minute_they_were_taken_in(tmp_path):
    m = minutes(1440)
    (tmp_path / "book-minutes").mkdir()
    names = ("t", *rc.BOOK)
    rows = np.column_stack([m["t"] + 59_974.0] + [np.arange(1440.0) + k for k in range(len(rc.BOOK))])
    np.savez(tmp_path / "book-minutes" / "1970-01-01.npz", rows=rows, columns=np.array(names))
    book = rc.load_book(tmp_path, m)
    assert (book["near_bid_avg"] == np.arange(1440)).all() and (book["near_ask_avg"] == np.arange(1440) + 1).all()
    np.savez(tmp_path / "book-minutes" / "1970-01-01.npz", rows=rows + np.r_[9e9, np.zeros(len(rc.BOOK))], columns=np.array(names))
    with pytest.raises(ValueError):
        rc.load_book(tmp_path, m)
