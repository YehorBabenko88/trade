"""Tape strategies: the signals on hand-made prints, the resting entry, the calm exit, nothing known early, and the second reading."""
import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import run_flow as F, run_scalper as R, run_tape as t  # noqa: E402
from test_audit_scalper import DAY, MS, made  # noqa: E402,F401
from test_audit_flow import days as flow_days  # noqa: E402,F401

CENTRES = {"centres": np.random.default_rng(0).normal(0, .5, (t.SHAPES, 36)), "median": np.full(t.SHAPES, 1e9)}


def tape(n=4000):
    """A calm tape: one trade of each side per second, the price stands."""
    return {"ok": np.ones(n, "?"), "buy": np.ones(n), "sell": np.ones(n), "n_buy": np.ones(n), "n_sell": np.ones(n), "big": np.ones(n), "hi": np.full(n, 100.1), "lo": np.full(n, 100.0), "last": np.full(n, 100.0)}


def seen(x, name, spread=1.0):
    return np.flatnonzero(t.signals(t.Tape(x, np.full(len(x["ok"]), spread)))[name])


def test_acceleration_needs_a_tape_that_becomes_faster_twice_and_leans():
    assert not any(v.any() for k, v in t.signals(t.Tape(tape(), np.full(4000, 1.0))).items())
    x = tape()
    for a, speed in ((3900, 4), (3905, 8), (3910, 16)):
        x["n_buy"][a:a + 5] = x["buy"][a:a + 5] = speed
    assert 3914 in seen(x, "ACC6") and 3914 in seen(x, "ACC3") and seen(x, "ACC12").size == 0 and seen(x, "ACC6").min() >= 3905
    x["sell"][3900:3915] = x["buy"][3900:3915]                                   # as fast, but nobody leads
    assert seen(x, "ACC6").size == 0
    x = tape()
    x["n_buy"][3900:3915] = x["buy"][3900:3915] = 16                             # a jump is seen at once, a speed that stays is no acceleration
    assert seen(x, "ACC6").tolist() == [3905, 3906, 3907]


def test_patterns_of_the_prints():
    x = tape()
    x["big"][3900], x["buy"][3900] = 60, 60
    assert seen(x, "PRINT").tolist() == [3900]
    x["big"][3000] = -61                                                         # a larger sale in the same hour
    assert seen(x, "PRINT").size == 0
    x = tape()
    x["sell"][3800:3860] = 12
    assert 3859 in seen(x, "HIDDEN")
    x["last"][3830:] = 99.0                                                      # the price gave way
    assert 3859 not in seen(x, "HIDDEN")
    x = tape()
    x["sell"][3800:3830], x["buy"][3800:3830] = 3, 1
    x["buy"][3830:3840], x["n_buy"][3830:3840] = 9, 9
    assert 3839 in seen(x, "FLIP")
    x = tape()
    x["buy"][3800:3830] = 1.2
    assert seen(x, "ROBOT").min() == 3826


def test_the_last_values_of_a_window():
    v = np.random.default_rng(1).normal(size=60)
    for k in (5, 10, 60):
        assert np.array_equal(t.rolling(v, k, "max"), [v[max(0, i - k + 1):i + 1].max() for i in range(60)])
        assert np.array_equal(t.rolling(v, k, "min"), [v[max(0, i - k + 1):i + 1].min() for i in range(60)])


def rows(bid):
    bid = np.array(bid, "f8")
    n = len(bid)
    before = np.r_[bid[0], bid[:-1]]
    return dict(ok=np.ones(n, "?"), bid=bid, bid_lo=np.minimum(bid, before), bid_in=before.copy(), ask_in=before + .1, hi=bid + .1, lo=np.minimum(bid, before), cb=np.zeros(n + 1), cs=np.zeros(n + 1))


def test_a_resting_bid_is_filled_only_when_traded_through_and_pays_the_makers_fee():
    def rest(x):
        out = np.zeros(13)
        args = [x[k] for k in ("ok", "bid", "bid_lo", "bid_in", "ask_in", "hi", "lo", "cb", "cs")]
        kept = x["ask_in"].copy()
        done = t._rest(*args, 0, 1.0, 1.0, 50, out)
        assert np.array_equal(kept, x["ask_in"])
        return done, dict(zip(("entry", "exit", "px", "gross", "taker", "maker", "reason"), out))
    done, r = rest(rows([100, 100, 100, 99.8, 100, 101.2, 101.2, 101.2]))
    assert done and (r["entry"], r["px"], r["taker"], r["maker"]) == (3, 100, 0, 2) and r["reason"] == F.TP
    assert not rest(rows([100] * 100))[0]                                        # touched only
    done, r = rest(rows([100, 100, 98.5, 98.5, 98.5]))                           # the fall that fills it also stops it
    assert done and r["reason"] == F.SL and (r["taker"], r["maker"]) == (1, 1)


@pytest.fixture(scope="module")
def days(flow_days):                                                             # noqa: F811
    out = {}
    for sign, (root, m, _) in flow_days.items():
        for file in (root / "seconds").glob("*.npz"):
            with np.load(file) as z:
                y = {k: z[k].copy() for k in z.files}
            y["n_buy"], y["n_sell"] = np.ceil(y["buy"]).astype("i4"), np.ceil(y["sell"]).astype("i4")
            g = np.random.default_rng(int(file.stem[-2:]))
            for a in g.integers(4000, 86_000, 150):                              # bursts that accelerate
                side = "buy" if g.random() < .5 else "sell"
                for k, f in enumerate((4, 9, 20)):
                    y[side][a + 5 * k:a + 5 * k + 5] *= f
                    y["n_" + side][a + 5 * k:a + 5 * k + 5] *= f
            np.savez(file, **y)
        out[sign] = root, m, t.day_events(root, DAY, m, CENTRES)
    return out


def test_every_trade_survives_the_second_reading_and_a_changed_one_does_not(days):
    ways = set()
    for root, m, x in days.values():
        tr, ev = x["trades"], x["events"]
        assert len(tr) > 500 and len(np.unique(ev[:, 1])) >= 5 and not x["checked"][1:].any(), x["checked"]
        raw, _, _, tapes = t.faces_of(root, DAY, m)
        with np.errstate(invalid="ignore"):
            calm = (tapes[1]("n", 5) / 5 < 1.5 * tapes[1].speed).astype("f8")
        zero = MS // 1000 - R.PAD
        for q in tr[::max(1, len(tr) // 400)]:
            known = ev[int(q[0]), 0]
            assert not any(t.reread(raw, calm, q, zero, known)), (dict(zip(F.TRADE, q)), t.name_of(int(q[1])))
            ways.add(t.CFG[int(q[1]) % len(t.CFG)][2])
            for field in ("px", "gross", "out"):
                bad = q.copy()
                bad[F.T[field]] = bad[F.T[field]] * 1.001 + 1e-5
                assert any(t.reread(raw, calm, bad, zero, known)), field
    assert ways == set(t.MANAGE)


def test_nothing_is_known_early(days, tmp_path):
    root, m, x = days[1]
    cut = 50_000
    (tmp_path / "seconds").mkdir()
    for file in (root / "seconds").glob("*.npz"):
        with np.load(file) as z:
            y = {k: z[k].copy() for k in z.files}
        if file.stem >= DAY:
            part = slice(cut if file.stem == DAY else 0, None)
            for k in ("bid", "ask", "bid_lo", "bid_hi", "ask_lo", "ask_hi", "bid_in", "ask_in", "hi", "lo", "last"):
                y[k][part] += 9000
            for k in ("buy", "n_buy"):
                y[k][part] *= 7
        np.savez(tmp_path / "seconds" / file.name, **y)
    k = int(np.searchsorted(m["t"], MS)) + cut // 60
    late = {n: np.r_[v[:k], v[k:] * (1.1 if n in "hlc" else 1)] for n, v in m.items()}
    again = t.day_events(tmp_path, DAY, late, CENTRES)
    known = slice(0, t.E["after_10"])
    a, b = (e[e[:, 0] < MS // 1000 + cut - 60][:, known] for e in (x["events"], again["events"]))
    assert len(a) > 5
    key = lambda e: e[np.lexsort((e[:, 1], e[:, 2], e[:, 0]))]                   # noqa: E731
    assert np.array_equal(key(a), key(b), equal_nan=True)


def test_both_sides_are_mirror_images(days):
    a, b = (days[s][2]["events"] for s in (1, -1))
    count = lambda e, s: np.bincount(e[e[:, 2] == s, 1].astype(int), minlength=len(t.SETUPS))[:16]   # noqa: E731
    # the days are the same upside down but for the random bursts: what one side sees must exist for the other
    assert (count(a, 1) > 0).sum() >= 4 and (count(b, -1) > 0).sum() >= 4
