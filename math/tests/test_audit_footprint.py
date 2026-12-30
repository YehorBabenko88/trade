"""Bars from ticks, the footprint set-ups and managed trades against slow, literal readings of the same rules."""
import gzip

import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import engine, footprint as fp, footprint_bars as fb, managed, run_footprint as rf, signals  # noqa: E402

DAY0 = 1_700_006_400_000                       # midnight UTC


def tape(days=6, per_day=30_000, seed=3):
    g = np.random.default_rng(seed)
    n = days * per_day
    t = DAY0 + np.sort(g.integers(0, days * 86_400_000, n))
    p = np.round(300_000 * np.exp(np.cumsum(g.normal(0, 6e-5, n) + 4e-5 * np.sin(np.arange(n) / 900))))
    v = np.round(g.exponential(1, n), 3) + .001
    return np.column_stack([t, p, np.where(g.random(n) < .5 + .2 * np.sin(np.arange(n) / 300), v, -v)])


def minutes(x):
    k = ((x[:, 0] - DAY0) // 60_000).astype(int)
    n = int(np.ceil((k[-1] + 1) / 1440) * 1440)
    o, h, l, c, v = (np.full(n, np.nan) for _ in range(5))
    for q in range(n):
        a, b = np.searchsorted(k, (q, q + 1))
        if a == b:
            o[q] = h[q] = l[q] = c[q] = c[q - 1] if q else x[0, 1] / 10
            v[q] = 0
        else:
            w = x[a:b, 1] / 10
            o[q], h[q], l[q], c[q], v[q] = w[0], w.max(), w.min(), w[-1], np.abs(x[a:b, 2]).sum()
    f = np.full(n, np.nan)
    f[480::480] = 1e-4
    return {"t": DAY0 + np.arange(n) * 60_000, "o": o, "h": h, "l": l, "c": c, "v": v, "funding": f}


X = tape()
M = minutes(X)


def bars(x, volume=200.0, span=0):
    out = fb.bars_of(x, volume, span)
    kind = "VOL" if volume else "RANGE"
    rows = out[f"{kind}_rows"]
    return {**{k: rows[:, i] for i, k in enumerate(fb.COLUMNS)}, "ends": out[f"{kind}_ends"], "buys": out[f"{kind}_buys"], "sells": out[f"{kind}_sells"]}


@pytest.mark.parametrize("volume,span", ((200.0, 0), (0, 600)))
def test_bars_hold_every_trade_at_its_level(volume, span):
    b, at = bars(X, volume, span), 0
    for i in range(len(b["t0"])):
        w = X[at:at + int(b["n"][i])]
        at += len(w)
        price, bought = w[:, 1] / 10, w[w[:, 2] > 0, 2].sum()
        assert (b["o"][i], b["h"][i], b["l"][i], b["c"][i], b["t0"][i], b["t1"][i]) == (price[0], price.max(), price.min(), price[-1], w[0, 0], w[-1, 0])
        assert b["buy"][i] == pytest.approx(bought)
        if volume:
            assert np.abs(w[:, 2]).sum() >= volume > np.abs(w[:-1, 2]).sum()
        else:
            assert np.ptp(w[:, 1]) >= span > np.ptp(w[:-1, 1])
        if i % 25 == 0:
            a, e = (b["ends"][i - 1] if i else 0), b["ends"][i]
            level = np.floor(w[:, 1] / 10 / b["step"][i] + 1e-9)
            for q in range(e - a):
                here = level == b["first"][i] + q
                assert b["buys"][a + q] == pytest.approx(w[here & (w[:, 2] > 0), 2].sum(), abs=1e-3)
                assert b["sells"][a + q] == pytest.approx(-w[here & (w[:, 2] < 0), 2].sum(), abs=1e-3)


@pytest.mark.parametrize("backwards", (False, True))
def test_the_tick_file_is_read_whole_and_in_order(tmp_path, backwards):
    x = X[:500]
    lines = [f"{int(t) // 1000}.{int(t) % 1000:03d}7,BTCUSDT,{'Buy' if v > 0 else 'Sell'},{abs(v):.3f},{p / 10:.2f},PlusTick,abc,1e+09,0.1,58.1" for t, p, v in x]
    f = tmp_path / "2023-11-15.gz"
    with gzip.open(f, "wt", newline="\n") as z:
        z.write("timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional\n" + "\n".join(lines[::-1] if backwards else lines))
    got = fb.ticks(f)
    assert got[:, 0].tolist() == x[:, 0].tolist() and got[:, 1:] == pytest.approx(x[:, 1:], abs=2e-3)


def test_upside_down_twice_is_the_same_and_stacks_are_literal():
    b = bars(X)
    for k, v in fp.flip(fp.flip(b)).items():
        assert np.array_equal(v, b[k]), k
    for y in (b, fp.flip(b)):
        x, a = fp.Bars(y), 0
        for i, e in enumerate(y["ends"][:400]):
            up, dn = y["buys"][a:e].astype("f8"), y["sells"][a:e].astype("f8")
            a = e
            hit = [False] + [up[q] >= .5 * (up.sum() + dn.sum()) / len(up) and up[q] >= 3 * dn[q - 1] for q in range(1, len(up))]
            runs = [(n, s) for s in range(len(hit)) for n in range(1, len(hit) - s + 1) if all(hit[s:s + n])]
            n, s = max(runs) if runs else (0, 0)
            assert x.stacks[3][i, 1] == n and (n == 0 or x.stacks[3][i, 0] == s)
            assert x.poc[i] == (y["first"][i] + int(np.argmax(up + dn))) * y["step"][i]


def signals_on(x):
    b = bars(x)
    return b, rf.World(minutes(x), b, "VOL")


def test_no_setup_looks_ahead_and_all_occur():
    b, w = signals_on(X)
    cut = 4 * 30_000
    part, early = signals_on(X[:cut])
    seen = 0
    for setup in fp.SETUPS:
        a, z = fp.find(setup, w.sides), fp.find(setup, early.sides)
        n = len(part["t0"])
        k = a["i"] < n
        seen += len(z["i"]) > 0
        for f in ("i", "side", "stop", "limit", "goal", "lo", "hi", "bar"):
            assert np.array_equal(a[f][k], z[f], equal_nan=True), (setup, f)
    assert seen >= 6


def test_levels_are_known_before_the_minute():
    got = rf.level_table(M)
    day = 1440
    for i in (3 * day + 61, 3 * day + 700, 4 * day + 1439):
        a = i // day * day
        assert got[i, 0, 0] == np.float32(M["l"][a:i].min()) and got[i, 1, 0] == np.float32(M["h"][a:i].max())
        assert got[i, 0, 1:3].tolist() == [np.float32(M["h"][a - day:a].max()), np.float32(M["l"][a - day:a].min())]
        typical = (M["h"] + M["l"] + M["c"])[a:i] / 3
        assert got[i, 0, 6] == pytest.approx((typical * M["v"][a:i]).sum() / M["v"][a:i].sum(), rel=1e-6)
    assert np.isnan(got[3 * day + 59, :, 0]).all()


def test_moved_orders_agree_with_the_second_reading_and_leave_nothing_out():
    g = np.random.default_rng(5)
    n = 1500
    i = np.sort(g.integers(5, len(M["t"]) - 5, n))
    s = g.choice([-1, 1], n)
    for rests in (False, True):
        p = (M["h"][i] + M["l"][i]) / 2 if rests else M["o"][i]
        risk = p * g.uniform(.0008, .004, n)
        stop, goal = np.round(p - s * risk, 1), np.where(g.random(n) < .2, np.nan, np.round(p + s * risk * g.uniform(1, 4, n), 1))
        cut = np.where(g.random(n) < .5, i + g.integers(1, 60, n), -1)
        seen = set()
        for even in (False, True):
            for trail in (False, True):
                tr, last = managed.simulate(M, i, p, rests, s, stop, goal, 300, cut, even, trail)
                assert (tr.entry[1:] > tr.exit[:-1]).all() and len(tr) > 60
                for k in range(len(tr)):
                    q = tr.signal[k]
                    j, why, out, net = managed.reread(M, int(i[q]), p[q], rests, int(s[q]), stop[q], goal[q], 300, int(cut[q]), even, trail)
                    assert (j, why) == (tr.exit[k], tr.reason[k])
                    assert net == pytest.approx(tr.net[k], abs=1e-9)
                    seen.add((why, bool((last[k] - stop[q]) * s[q] > 0)))
        assert {(engine.TP, False), (engine.SL, False), (engine.SL, True), (engine.TIME, False)} <= seen


def test_trades_of_every_setting_pass_the_second_reading():
    _, w = signals_on(X)
    done = 0
    for setup in fp.SETUPS:
        z = w.signals(setup)
        assert (w.up.t1[z["i"]] <= M["t"][z["row"]]).all()
        parts = [rf.choose(z, c) for c in ("LEVEL", "OFF")]
        assert sum(len(q["i"]) for q in parts) == len(z["i"])
        for k, (tr, last) in w.trades(z).items():
            bad, count = rf.verify(w, z, tr, last, k)
            assert not bad, (setup, k)
            done += count
    assert done > 500
