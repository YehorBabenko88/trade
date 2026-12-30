"""Second-level order flow: moved stops, set-ups seen early or not at all, and the second reading."""
import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import run_flow as f, run_scalper as R  # noqa: E402
from test_audit_scalper import DAY, MS, made  # noqa: E402,F401


def rows(bid):
    bid = np.array(bid, "f8")
    n = len(bid)
    inside = np.r_[bid[0], bid[:-1]]
    return {"ok": np.ones(n, "?"), "bid": bid, "bid_lo": np.minimum(bid, inside), "bid_in": inside, "ask_in": inside + .1, "hi": bid + .1, "cb": np.zeros(n + 1), "cs": np.zeros(n + 1)}


def ride(x, way, risk=1.0, goal=3.0, hold=100):
    out = np.zeros(13)
    assert f._ride(x["ok"], x["bid"], x["bid_lo"], x["bid_in"], x["ask_in"], x["hi"], x["cb"], x["cs"], 0, risk, goal, f.MANAGE.index(way), hold, .0012, out)
    return dict(zip(("entry", "exit", "px", "gross", "taker", "maker", "reason", "mfe", "mae", "stop", "target", "last", "out"), out))


def test_the_program_moves_the_stop_and_never_back():
    path = [100, 100, 100.6, 101.5, 102.4, 102.0, 101.2, 100.9, 100.0, 98.0, 97.0]
    assert ride(rows(path), "hold")["out"] == pytest.approx(98.0) or ride(rows(path), "hold")["reason"] == f.SL
    even, trail, half = (ride(rows(path), w) for w in ("even", "trail", "half"))
    assert even["reason"] == f.MOVED and even["last"] == pytest.approx(100.1 * 1.0012) and even["gross"] >= -.001
    assert trail["last"] == pytest.approx(102.4 - 1.0) and trail["exit"] == 6 and trail["exit"] < even["exit"]
    assert (half["taker"], half["maker"]) == (1.5, .5) and half["gross"] > trail["gross"] / 2
    assert ride(rows([100, 100, 101, 102, 103.2]), "hold")["reason"] == f.TP


def test_flow_against_the_trade_closes_it():
    x = rows([100] * 40)
    x["cs"] = np.arange(41.0)
    r = ride(x, "flow")
    assert r["reason"] == f.FLOW and r["exit"] - r["entry"] == 10
    assert ride(x, "hold")["reason"] == f.GAP


def test_three_losses_end_the_day():
    assert f.paused(np.array([1, 1, 1, 1, 1, 2, 2]), np.array([-1, -1, -1, 5, 5, -1, 5.0])).tolist() == [True, True, True, False, False, True, True]
    assert f.paused(np.ones(5, int), np.array([-1, -1, 1, -1, -1.0])).all()


@pytest.fixture(scope="module")
def days(made):                                                                  # noqa: F811
    out = {}
    for sign, (root, m, _) in made.items():
        n = 8 * 1440                                                             # the set-ups look back a week
        g = np.random.default_rng(1)
        first = m["c"][0]
        back = first * np.exp(np.r_[np.cumsum(g.normal(0, 3e-4, n))[::-1] * sign, 0])[1:]
        old = {"t": m["t"][0] - 60_000 * np.arange(n, 0, -1), "h": back * 1.0003, "l": back * .9997, "c": back, "v": np.full(n, 100.)}
        long = {k: np.r_[old.get(k, np.full(n, m[k][0] if k != "funding" else np.nan)), m[k]] for k in m}
        for file in (root / "seconds").glob("*.npz"):                            # takers push where the price goes; a wall comes and stays
            with np.load(file) as z:
                y = {k: z[k].copy() for k in z.files}
            gone = np.r_[np.zeros(5), y["bid"][5:].astype("f8") - y["bid"][:-5]] / 10
            y["buy"] = y["buy"] * np.where(gone > 12, 25, 1)
            y["sell"] = y["sell"] * np.where(gone < -12, 25, 1)
            for k in range(1000, 86_000, 1500):
                y["wall_bid"][k:k + 40] = y["wall_ask"][k:k + 40] = 50
            np.savez(file, **y)
        out[sign] = root, long, f.day_events(root, DAY, long)
    return out


def test_every_trade_survives_the_second_reading_and_a_changed_one_does_not(days):
    for root, m, x in days.values():
        t, ev = x["trades"], x["events"]
        assert len(t) > 200 and len(np.unique(ev[:, 1])) >= 3 and not x["checked"][1:].any()
        raw = R.window(root, DAY)
        zero = MS // 1000 - R.PAD
        for q in t[::7]:
            known = ev[int(q[0]), 0]
            assert not any(f.reread(raw, q, zero, known)), dict(zip(f.TRADE, q))
            for field in ("px", "gross", "out"):
                bad = q.copy()
                bad[f.T[field]] *= 1.001
                bad[f.T[field]] += 1e-5
                assert any(f.reread(raw, bad, zero, known)), field


def test_nothing_is_known_early(days, tmp_path):
    root, m, x = days[1]
    cut = 50_000                                                                 # everything after this second of the day changes
    (tmp_path / "seconds").mkdir()
    for file in (root / "seconds").glob("*.npz"):
        with np.load(file) as z:
            y = {k: z[k].copy() for k in z.files}
        if file.stem >= DAY:
            part = slice(cut if file.stem == DAY else 0, None)
            for k in ("bid", "ask", "bid_lo", "bid_hi", "ask_lo", "ask_hi", "bid_in", "ask_in", "hi", "lo", "last"):
                y[k][part] += 9000
            y["buy"][part] *= 7
        np.savez(tmp_path / "seconds" / file.name, **y)
    k = int(np.searchsorted(m["t"], MS)) + cut // 60
    late = {n: np.r_[v[:k], v[k:] * (1.1 if n in "hlc" else 1)] for n, v in m.items()}
    again = f.day_events(tmp_path, DAY, late)
    a, b = (e[e[:, 0] < MS // 1000 + cut - 60] for e in (x["events"], again["events"]))
    assert len(a) > 5
    key = lambda e: e[np.lexsort((e[:, 1], e[:, 2], e[:, 0]))]                   # noqa: E731
    assert np.array_equal(key(a), key(b), equal_nan=True)
