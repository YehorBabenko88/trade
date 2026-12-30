"""Scalping rules on hand-made seconds: fills, exits, mirror symmetry, and a second reading that notices tampering."""
import datetime as dt

import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import run_scalper as R, scalper_report as P, seconds as S  # noqa: E402

DAY = "2024-03-05"
MS = int(dt.datetime(2024, 3, 5, tzinfo=dt.timezone.utc).timestamp() * 1000)


def rows(bid):
    """Quotes one tick wide around ``bid``; trades at both sides of every second."""
    bid = np.asarray(bid, "f8")
    n = len(bid)
    before = np.r_[bid[0], bid[:-1]]
    return dict(ok=np.ones(n, "?"), bid=bid, bid_lo=np.minimum(bid, before), bid_in=before.copy(), ask_in=before + .1, hi=np.maximum(bid, before) + .1,
                lo=np.minimum(bid, before), buy=np.ones(n), sell=np.ones(n))


def market(x, s=0, stop=99.0, t1=.01, t2=.02, fade=0, momentum=0, hold=50):
    out = np.zeros(11)
    done = R._market(x["ok"], x["bid"], x["bid_lo"], x["bid_in"], x["ask_in"], x["hi"], x["buy"], x["sell"], s, stop, t1, t2, fade, momentum, hold, out)
    return dict(zip(("entry", "exit", "px", "gross", "taker", "maker", "reason", "mfe", "mae", "stop", "target"), out)) if done else None


def test_halves_are_sold_at_their_own_prices_only_when_traded_through():
    x = rows([100, 100, 100, 101.0, 101.05, 101.2, 101.2, 102.3, 102.3])
    r = market(x)                                                                # bought at 100.1: the halves rest at 101.101 and 102.102
    assert (r["entry"], r["px"], r["reason"]) == (1, 100.1, R.TP) and r["exit"] == 7
    assert r["gross"] == pytest.approx(.5 * .01 + .5 * .02) and (r["taker"], r["maker"]) == (1, 1)
    x["hi"][:] = np.minimum(x["hi"], 101.101)                                    # touched, not traded through
    assert market(x, hold=7)["reason"] == R.TIME


def test_a_stop_fills_at_the_next_quote_when_that_is_worse_and_comes_before_a_target():
    x = rows([100, 100, 100, 98.0, 97.0, 97.0])
    x["bid_in"][4] = 97.5
    r = market(x)
    assert r["reason"] == R.SL and r["gross"] == pytest.approx((97.5 - 100.1) / 100.1) and r["taker"] == 2
    x["hi"][3] = 200
    assert market(x)["reason"] == R.SL


def test_no_momentum_no_book_no_trade():
    assert market(rows([100] * 20), momentum=5)["exit"] == 6
    x = rows([100] * 20)
    x["ok"][4] = False
    assert market(x)["reason"] == R.GAP and market(x)["exit"] == 3
    x["ok"][1] = False
    assert market(x) is None and market(rows([100, 98, 98, 98]), stop=99, s=1) is None


def test_the_grid_pays_the_average_of_the_bids_that_traded_through_and_cancels_the_rest():
    x = rows([100, 100, 100, 98.4, 98.4, 100, 101.2, 101.2])
    out = np.zeros(11)
    x["bid_lo"][:] = 99.9                                                        # keep the stop out of it
    assert R._grid(x["ok"], x["bid"], x["bid_lo"], x["bid_in"], x["hi"], x["lo"], 0, 10.0, .1, .1, 50, out)
    assert out[2] == pytest.approx((100 + 98.5) / 2) and out[6] == R.TP          # 97.0 was never reached
    assert out[3] == pytest.approx(2 / 3 * (101 - 99.25) / 100) and out[4] == 0 and out[5] == pytest.approx(4 / 3)
    x = rows([100] * 200 + [98.4] * 5)
    assert not R._grid(x["ok"], x["bid"], x["bid_lo"], x["bid_in"], x["hi"], x["lo"], 0, 10.0, .1, .1, 50, out)


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    """Three days of a random walk with spikes, and the same days upside down around 60,000."""
    out = {}
    for sign in (1, -1):
        root = tmp_path_factory.mktemp(f"d{sign}")
        (root / "seconds").mkdir()
        rng = np.random.default_rng(4)
        n = 4 * 86_400
        step = rng.normal(0, 1.6, n)
        for k in rng.integers(0, n - 200, 60):
            step[k:k + 60] -= 9 * rng.choice((-1, 1))
        walk = np.cumsum(step)
        walk = np.round(walk - np.linspace(0, walk[-1], n), 1)
        price = 60_000 + sign * walk
        buy, sell = rng.exponential(1, n), rng.exponential(1, n)
        burst = rng.random(n) < .1
        buy[burst] *= 9
        if sign < 0:
            buy, sell = sell, buy
        before = np.r_[price[0], price[:-1]]
        tick = lambda v: np.round(v * S.TICKS).astype("i4")                      # noqa: E731
        bid, ask = tick(price) - 1, tick(price) + 1
        bid0, ask0 = tick(before) - 1, tick(before) + 1
        base = np.floor(np.log(price) * 1e4).astype("i4") - S.BINS + 1
        full = dict(bid=bid, ask=ask, bid_lo=np.minimum(bid, bid0), bid_hi=np.maximum(bid, bid0), ask_lo=np.minimum(ask, ask0), ask_hi=np.maximum(ask, ask0),
                    bid_in=bid0, ask_in=ask0, hi=np.maximum(ask, ask0), lo=np.minimum(bid, bid0), last=bid, buy=buy, sell=sell, big=buy - sell,
                    wall_bid=np.full(n, 5.), wall_ask=np.full(n, 5.), ok=np.ones(n, "?"), base=base, depth=np.full((n, 2 * S.BINS), 120, "u1"))
        for d in range(1, 4):
            part = slice(d * 86_400, (d + 1) * 86_400)
            np.savez(root / "seconds" / f"2024-03-{3 + d:02d}.npz", **{k: v[part] for k, v in full.items()})
        minutes = n // 60
        hi, lo = (full[k].reshape(minutes, 60) / S.TICKS for k in ("hi", "lo"))
        m = dict(t=MS - 2 * 86_400_000 + 60_000 * np.arange(minutes), h=hi.max(1), l=lo.min(1), c=price.reshape(minutes, 60)[:, -1], v=np.full(minutes, 100.),
                 oi=np.full(minutes, 5.), basis=np.zeros(minutes), lsr=np.ones(minutes), funding=np.full(minutes, np.nan))
        out[sign] = root, m, R.day_events(root, DAY, m)
    return out


def test_an_upside_down_market_gives_the_same_trades_the_other_way_round(made):
    a, b = made[1][2], made[-1][2]
    count = lambda x, side: [int(((x["events"][:, 1] == k) & (x["events"][:, 2] == side)).sum()) for k in range(4)]          # noqa: E731
    assert min(count(a, 1)[0], count(a, 1)[2], count(a, 1)[3]) > 0
    for kind in (2, 3):                                                          # levels at round thousands are not mirror images; spikes are
        time = lambda x, side: x["events"][(x["events"][:, 1] == kind) & (x["events"][:, 2] == side), 0]                     # noqa: E731
        one, two = time(a, 1), time(b, -1)
        near = (np.abs(one[:, None] - two).min(1) <= 5).mean()                   # percentages of another price differ by seconds at the edge
        assert min(len(one), len(two)) > 3 and near >= .75


def test_every_trade_survives_the_second_reading_and_a_changed_one_does_not(made):
    root, m, x = made[1]
    t = x["trades"]
    real = np.flatnonzero(t[:, P.T["control"]] == 0)
    ok = P.verify(root, x["events"], x["features"], t, real, m)
    assert len(real) > 500 and ok.all(), dict(zip(P.CHECKS, (~ok).sum(0)))
    for field, change, check in (("gross", 1e-5, "result"), ("px", 1.0, "entry_price"), ("entry_s", -5, "signal_known")):
        worse = t.copy()
        worse[:, P.T[field]] += change
        bad = P.verify(root, x["events"], x["features"], worse, real[::9], m)
        assert not bad[:, P.CHECKS.index(check)].any(), field


def test_funding_is_paid_on_the_filled_part_only():
    t = np.zeros((4, len(P.T)))
    t[:, P.T["entry_s"]], t[:, P.T["exit_s"]], t[:, P.T["side"]] = 100, [200, 200, 200, 110], [1, 1, -1, 1]
    t[:, P.T["taker"]], t[:, P.T["maker"]] = [2, 1 / 3, 1, 2], [0, 1 / 3, 1, 0]
    m = dict(t=np.array([0, 150_000]), funding=np.array([np.nan, .003]))
    assert np.allclose(P.funding_of(t, m), [.003, .001, -.003, 0])


def test_settings_keep_2026_apart():
    t = np.zeros((3, len(R.TRADE)))
    t[:, P.T["entry_s"]] = [P.evaluate.ms("2025-06-01") / 1000, P.evaluate.ms("2025-07-01") / 1000, P.evaluate.ms("2026-02-01") / 1000]
    row, none = P.settings({"a": np.arange(3), "b": np.array([2])}, t, np.array([1e-4, -3e-4, 5e-4]))
    assert (row["trades"], row["net_bps"], row["win_rate"], row["sealed_trades"], row["sealed_bps"]) == (2, -1.0, .5, 1, 5.0)
    assert none["trades"] == 0 and none["net_bps"] is None and none["sealed_bps"] == 5.0


def test_nothing_is_known_early(made):
    """The seconds after a signal can change without changing the signal."""
    root, m, x = made[1]
    at = int(x["events"][len(x["events"]) // 2, 0]) - MS // 1000
    raw = R.window(root, DAY)
    level = np.full((1440, 4), np.nan)
    first = int(np.searchsorted(m["t"], MS))
    minute = at // 60
    h, l, c = m["h"].copy(), m["l"].copy(), m["c"].copy()
    R._levels(h, l, c, first, 1440, 1, level)
    h[first + minute:], l[first + minute:], c[first + minute:] = 1e6, 1.0, 5e5
    again = np.full((1440, 4), np.nan)
    R._levels(h, l, c, first, 1440, 1, again)
    assert np.array_equal(level[:minute + 1], again[:minute + 1], equal_nan=True)
    found = []
    for cut in (False, True):
        y = R.upright({k: v.copy() for k, v in raw.items()})
        if cut:
            for k in ("bid", "ask", "hi", "lo", "buy", "sell"):
                y[k][R.PAD + at:] *= 1.05
        out = np.zeros((4000, 5))
        n = R._spikes(y["ok"], y["bid"], y["hi"], y["lo"], y["buy"], y["sell"], .005, 60, R.PAD, R.PAD + at, out)
        found.append(out[:n])
    assert np.array_equal(*found)
