"""Entry guards recompute each strategy's entry conditions from the data alone."""
import json
import math
import random
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from math_backtest.research import entry_contracts as ec, entry_guard as eg     # noqa: E402

MIN, DAY = 60_000, 86_400_000
T0 = 1_767_225_600_000                     # 2026-01-01 00:00 UTC, a Thursday


def flat_minutes(n, price=100.0, t0=T0):
    t = t0 + MIN * np.arange(n)
    p = np.full(n, price)
    return {"t": t, "o": p.copy(), "h": p + .01, "l": p - .01, "c": p.copy(), "v": np.ones(n), "buy": np.full(n, .5),
            "sell": np.full(n, .5), "n": np.ones(n), "poc": p.copy(), "oi": np.full(n, np.nan), "funding": np.full(n, np.nan)}


def bar(m, i, tf, o, h, l, c, buy=.5, sell=.5):
    """Shape bar ``i`` of ``tf`` minutes: first minute opens at o, closes at c, extremes inside."""
    a = i * tf
    for j in range(a, a + tf):
        m["o"][j] = m["c"][j] = c
        m["h"][j] = m["l"][j] = c
        m["buy"][j], m["sell"][j] = buy, sell
        m["v"][j] = buy + sell
    m["o"][a] = o
    m["h"][a + 1], m["l"][a + 1] = h, l
    m["h"][a], m["l"][a] = max(o, c), min(o, c)


def entries(**kw):
    kw.setdefault("side", [1])
    kw.setdefault("entry_ms", [T0])
    return eg.Entries(**kw)


def status(check, mk, e, **p):
    return eg.CHECKS[check](mk, e, 0, p)[0]


# ------------------------------------------------------------- each precondition: PASS, FAIL, UNKNOWN

def test_signal_known_before_fill():
    m = flat_minutes(200)
    m["o"][61], m["c"][60] = 101.0, 100.0
    mk = eg.Market(m)
    sig = T0 + 61 * MIN
    assert status("signal_known_before_fill", mk, entries(entry_ms=[sig], signal_ms=[sig], entry_price=[101.0])) == eg.PASS
    # filled at the signal's price, not at the next open
    assert status("signal_known_before_fill", mk, entries(entry_ms=[sig], signal_ms=[sig], entry_price=[100.0])) == eg.FAIL
    # filled before the signal was known (inside the signal bar)
    assert status("signal_known_before_fill", mk, entries(entry_ms=[sig - MIN], signal_ms=[sig])) == eg.FAIL
    # filled later than the next stored minute
    assert status("signal_known_before_fill", mk, entries(entry_ms=[sig + 5 * MIN], signal_ms=[sig])) == eg.FAIL
    assert status("signal_known_before_fill", mk, entries(entry_ms=[sig])) == eg.UNKNOWN
    # after a hole: the next stored minute is a day later -- the engine's rule, but stale
    gap = flat_minutes(10, t0=T0 + DAY)
    mk2 = eg.Market({k: np.r_[m[k], gap[k]] for k in m})
    late = entries(entry_ms=[T0 + DAY], signal_ms=[T0 + 200 * MIN])
    assert status("signal_known_before_fill", mk2, late) == eg.PASS
    assert status("signal_known_before_fill", mk2, late, max_delay_minutes=1) == eg.FAIL


def test_tp_net_ge_1pct():
    mk = eg.Market(flat_minutes(10))
    costs = dict(taker=.00055, maker=.0002, slip_bps=2.0, funding_bps_per_8h=1.0)
    assert status("tp_net_ge_1pct", mk, entries(entry_price=[100.0], take_profit=[101.2], hold_minutes=[60]), **costs) == eg.PASS
    assert status("tp_net_ge_1pct", mk, entries(entry_price=[100.0], take_profit=[101.0], hold_minutes=[60]), **costs) == eg.FAIL
    assert status("tp_net_ge_1pct", mk, entries(side=[-1], entry_price=[100.0], take_profit=[98.8], hold_minutes=[60]), **costs) == eg.PASS
    assert status("tp_net_ge_1pct", mk, entries(entry_price=[100.0]), **costs) == eg.FAIL          # no take-profit at all
    assert status("tp_net_ge_1pct", mk, entries(entry_ms=[T0 + DAY], take_profit=[102.0]), **costs) == eg.UNKNOWN


def test_engine_targets_net_one_percent_by_the_guard():
    from strategy_audit import engine
    side = np.array([1, -1, 1, -1])
    fill = np.array([100.0, 100.0, 50_000.0, 3.0])
    stop = fill * (1 - side * .01)
    hold = np.array([60, 60, 3000, 5000])
    tp = engine.min_target(side, fill * (1 + side * 2e-4), stop, hold)
    mk = eg.Market(flat_minutes(10))
    e = eg.Entries(side=side, entry_ms=np.full(4, T0), entry_price=fill, take_profit=tp, hold_minutes=hold)
    got = [eg.check_tp_net_ge_1pct(mk, e, k, dict(ec.AUDIT_COSTS))[0] for k in range(4)]
    assert got == [eg.PASS] * 4


def test_a_check_does_not_copy_the_whole_history_for_every_trade():
    """Two million journal trades never finished: each one converted all minutes to float to find its level's period."""
    import tracemalloc
    n = 200_000
    mk = eg.Market(flat_minutes(n))
    e = entries(signal_ms=[T0 + 500 * MIN], entry_ms=[T0 + 500 * MIN], level=[100.01],
                extra={"level_start": np.array([float(T0)]), "period_minutes": np.array([60.0]), "level_type": np.array(["HIGH"])})
    swing = dict(kind="swing", tf=1, ref="level", min_history_bars=5)
    status("level_present", mk, e, **swing)                 # the bars are built once
    for p in (dict(kind="claimed_period", ref="level", within_pct=1e-9), swing):
        tracemalloc.start()
        got = status("level_present", mk, e, **p)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        assert peak < n, p                                   # a copy takes 8 n bytes
        assert p is swing or got == eg.PASS


def test_level_present_swing_period_and_claimed_period():
    tf = 15
    m = flat_minutes(tf * 40)
    bar(m, 10, tf, 100, 103, 99.9, 100)            # a swing high of 103 at bar 10, confirmed at the close of bar 12
    mk = eg.Market(m)
    known = T0 + 13 * tf * MIN
    p = dict(tf=tf, kind="swing", ref="level", within_pct=1e-9, which="high", min_history_bars=5)
    assert status("level_present", mk, entries(signal_ms=[known], level=[103.0]), **p) == eg.PASS
    assert status("level_present", mk, entries(signal_ms=[known - tf * MIN], level=[103.0]), **p) == eg.FAIL   # not yet confirmed
    assert status("level_present", mk, entries(signal_ms=[known], level=[103.5]), **p) == eg.FAIL               # no such level
    assert status("level_present", mk, entries(signal_ms=[known]), **p) == eg.UNKNOWN                           # no level recorded
    h = dict(kind="claimed_period", ref="level", within_pct=1e-9)
    extra = {"level_start": [T0], "level_type": ["HIGH"], "period_minutes": [60]}
    assert status("level_present", mk, entries(signal_ms=[T0 + 61 * MIN], level=[100.01], extra=extra), **h) == eg.PASS
    assert status("level_present", mk, entries(signal_ms=[T0 + 30 * MIN], level=[100.01], extra=extra), **h) == eg.FAIL
    assert status("level_present", mk, entries(signal_ms=[T0 + 61 * MIN], level=[99.0], extra=extra), **h) == eg.FAIL
    assert status("level_present", mk, entries(signal_ms=[T0 + 61 * MIN], level=[100.01]), **h) == eg.UNKNOWN


def test_sweep_then_reclaim():
    tf = 15
    m = flat_minutes(tf * 30)
    bar(m, 10, tf, 100, 100.01, 98, 100)          # swing low 98
    bar(m, 15, tf, 100, 100.01, 97.5, 99)          # sweeps below 98, closes back above
    bar(m, 16, tf, 99, 99.01, 97.5, 97.8)          # sweeps and closes below: no reclaim
    mk = eg.Market(m)
    assert status("sweep_then_reclaim", mk, entries(signal_ms=[T0 + 16 * tf * MIN]), tf=tf) == eg.PASS
    assert status("sweep_then_reclaim", mk, entries(signal_ms=[T0 + 17 * tf * MIN]), tf=tf) == eg.FAIL
    assert status("sweep_then_reclaim", mk, entries(signal_ms=[T0 + 16 * tf * MIN + MIN]), tf=tf) == eg.UNKNOWN


def test_breakout_retest_and_volume():
    tf = 15
    m = flat_minutes(tf * 40)
    bar(m, 22, tf, 100, 102, 99.9, 100)            # swing high 102
    bar(m, 27, tf, 100, 103.5, 99.9, 103)          # closes through it
    bar(m, 29, tf, 103, 103.2, 102.1, 102.8, buy=3, sell=1)   # retest with volume 4x
    bar(m, 30, tf, 102.8, 103, 102.5, 102.9)       # no touch
    mk = eg.Market(m)
    at = lambda i: entries(signal_ms=[T0 + (i + 1) * tf * MIN], level=[102.0])  # noqa: E731
    assert status("breakout_close_beyond", mk, at(29), tf=tf) == eg.PASS
    assert status("retest_touch", mk, at(29), tf=tf) == eg.PASS
    assert status("retest_touch", mk, at(30), tf=tf) == eg.FAIL
    assert status("breakout_close_beyond", mk, at(9), tf=tf) == eg.FAIL
    assert status("volume_spike", mk, at(29), tf=tf, least=1.2) == eg.PASS
    assert status("volume_spike", mk, at(30), tf=tf, least=1.2) == eg.FAIL
    assert status("volume_spike", mk, at(5), tf=tf, least=1.2, n=19) == eg.UNKNOWN          # fewer than 19 bars before
    assert status("breakout_close_beyond", mk, at(27), tf=tf, at_signal=True) == eg.PASS
    assert status("breakout_close_beyond", mk, at(30), tf=tf, at_signal=True) == eg.FAIL


def test_delta_sign_and_poc():
    tf = 60
    m = flat_minutes(3 * 1440)
    bar(m, 30, tf, 99.5, 100.2, 99.4, 100.1, buy=2, sell=1)
    m["o"][29 * tf:30 * tf] = m["c"][29 * tf:30 * tf] = 99.5
    m["h"][29 * tf:30 * tf], m["l"][29 * tf:30 * tf] = 99.51, 99.49
    mk = eg.Market(m)
    e = entries(signal_ms=[T0 + 31 * tf * MIN])
    assert status("delta_sign", mk, e, tf=tf) == eg.PASS
    assert status("delta_sign", mk, entries(side=[-1], signal_ms=[T0 + 31 * tf * MIN]), tf=tf) == eg.FAIL
    m2 = {k: v.copy() for k, v in m.items()}
    m2["buy"][30 * tf:31 * tf] = np.nan
    assert status("delta_sign", eg.Market(m2), e, tf=tf) == eg.UNKNOWN
    assert status("poc_reclaimed", mk, e, tf=tf) == eg.PASS                       # crossed 100 upwards
    assert status("poc_reclaimed", mk, entries(side=[-1], signal_ms=[T0 + 31 * tf * MIN]), tf=tf) == eg.FAIL
    assert status("poc_reclaimed", mk, entries(signal_ms=[T0 + 10 * tf * MIN]), tf=tf) == eg.FAIL   # no previous day at all
    part = {k: v[300:] for k, v in m.items()}
    assert status("poc_reclaimed", eg.Market(part), e, tf=tf) == eg.UNKNOWN       # previous day incomplete


def test_volatility_rank_body_and_stop():
    tf = 15
    m = flat_minutes(tf * 60)
    bar(m, 50, tf, 100, 102.5, 99.9, 102.4)
    mk = eg.Market(m)
    e = entries(signal_ms=[T0 + 51 * tf * MIN], stop=[99.0], level=[99.5])
    assert status("volatility_rank", mk, e, tf=tf) == eg.PASS
    assert status("body_atr", mk, e, tf=tf) == eg.PASS
    assert status("body_atr", mk, entries(side=[-1], signal_ms=[T0 + 51 * tf * MIN]), tf=tf) == eg.FAIL
    assert status("volatility_rank", mk, entries(signal_ms=[T0 + 10 * tf * MIN]), tf=tf) == eg.UNKNOWN
    assert status("sl_beyond_structure", mk, e, tf=tf, structure="bar_extreme") == eg.PASS
    assert status("sl_beyond_structure", mk, entries(signal_ms=e.signal_ms, stop=[100.0]), tf=tf, structure="bar_extreme") == eg.FAIL
    assert status("sl_beyond_structure", mk, entries(signal_ms=e.signal_ms), tf=tf) == eg.UNKNOWN


def book_rows(mid=100.0, **kw):
    row = {"t": [T0 + 59 * MIN], "mid": [mid], "resolved": [1.0], "wall_bid_usd": [600_000.0], "wall_bid_bps": [3.0],
           "wall_bid_left": [.9], "wall_ask_usd": [np.nan], "wall_ask_bps": [np.nan], "wall_ask_left": [np.nan],
           "wall_ask_prev_price": [100.05], "wall_ask_prev_left": [.3], "wall_bid_prev_price": [np.nan],
           "wall_bid_prev_left": [np.nan]}
    row.update({k: [v] for k, v in kw.items()})
    return row


def test_book_walls():
    m = flat_minutes(200)
    m["h"][60:65] = 100.1
    sig = T0 + 65 * MIN
    with_book = eg.Market(m, book_rows())
    p = dict(which="back", min_usd=500_000.0, within_pct=.0005, ref="level")
    assert status("wall_present", with_book, entries(signal_ms=[sig - 5 * MIN], level=[99.97]), **p) == eg.PASS
    assert status("wall_present", with_book, entries(side=[-1], signal_ms=[sig - 5 * MIN], level=[99.97]), **p) == eg.FAIL
    assert status("wall_present", eg.Market(m), entries(signal_ms=[sig - 5 * MIN], level=[99.97]), **p) == eg.UNKNOWN
    e = entries(signal_ms=[sig])
    late = eg.Market(m, book_rows(t=T0 + 63 * MIN))
    assert status("wall_eaten", late, e, tf=5) == eg.PASS                  # asks lost 70 % and price reached them
    assert status("wall_pulled", late, entries(side=[-1], signal_ms=[sig]), tf=5, book_side="ask") == eg.FAIL
    assert status("wall_eaten", eg.Market(m), e, tf=5) == eg.UNKNOWN


def test_book_template_checks():
    tf, n = 5, 40 * 5
    m = flat_minutes(n)
    m["buy"][:], m["sell"][:] = 1.0, 1.2
    last = slice(n - tf, n)
    m["sell"][last] = 3.0                                   # the last bar: heavy selling, price unchanged
    m["h"][:], m["l"][:] = 100.2, 99.8
    sig = T0 + n * MIN
    row = {k: v * 2 for k, v in book_rows().items()}
    row.update(t=[sig - 6 * MIN, sig - MIN], bid_20=[10e6, 4e6], ask_20=[5e6, 5e6])
    mk = eg.Market(m, row)
    long, short = entries(signal_ms=[sig]), entries(side=[-1], signal_ms=[sig])
    assert status("absorbed_delta", mk, long, tf=tf) == eg.PASS
    assert status("absorbed_delta", mk, short, tf=tf) == eg.FAIL              # the delta goes with the trade
    assert status("absorbed_delta", mk, entries(signal_ms=[sig - tf * MIN]), tf=tf) == eg.FAIL    # an ordinary bar
    assert status("absorbed_delta", mk, entries(signal_ms=[T0 + 10 * tf * MIN]), tf=tf) == eg.UNKNOWN
    assert status("book_imbalance", mk, short) == eg.PASS and status("book_imbalance", mk, long) == eg.FAIL
    assert status("band_change", mk, short, tf=tf, which="front", most=.5) == eg.PASS             # bids fell to 40 %
    assert status("band_change", mk, long, tf=tf, which="back", least=.8) == eg.FAIL
    assert status("band_change", mk, short, tf=tf, which="back", least=.8) == eg.PASS
    assert status("sl_beyond_structure", mk, entries(signal_ms=[sig], stop=[99.9]), structure="wall") == eg.PASS   # wall 99.97
    assert status("sl_beyond_structure", mk, entries(signal_ms=[sig], stop=[99.98]), structure="wall") == eg.FAIL
    for check in ("book_imbalance", "band_change"):
        assert status(check, eg.Market(m), long, tf=tf) == eg.UNKNOWN


def test_robust_z_no_overlap_derivative_and_rule():
    tf = 15
    m = flat_minutes(tf * 80)
    rnd = random.Random(1)
    for i in range(80):
        b, s = 1 + rnd.random() * .2, 1 + rnd.random() * .2
        bar(m, i, tf, 100, 100.01, 99.99, 100, buy=b, sell=s)
    bar(m, 70, tf, 100, 100.01, 99.99, 100, buy=9, sell=.5)
    mk = eg.Market(m)
    e = entries(signal_ms=[T0 + 71 * tf * MIN])
    assert status("robust_z", mk, e, tf=tf, field="delta_ratio") == eg.PASS
    assert status("robust_z", mk, entries(side=[-1], signal_ms=e.signal_ms), tf=tf, field="delta_ratio") == eg.FAIL
    assert status("robust_z", mk, entries(signal_ms=[T0 + 10 * tf * MIN]), tf=tf, field="delta_ratio") == eg.UNKNOWN
    two = eg.Entries(side=[1, 1, 1], entry_ms=[T0, T0 + 5 * MIN, T0 + 20 * MIN], exit_ms=[T0 + 10 * MIN, T0 + 15 * MIN, np.nan])
    two.extra["_prev_exit"] = eg._previous_exits(two)
    assert [eg.check_no_overlap(mk, two, k, {})[0] for k in range(3)] == [eg.PASS, eg.FAIL, eg.PASS]
    assert status("derivative", mk, e, field="funding", op=">", value=0) == eg.UNKNOWN
    m2 = {k: v.copy() for k, v in m.items()}
    m2["funding"][100] = .0003
    assert status("derivative", eg.Market(m2), e, field="funding", op=">", value=0) == eg.PASS
    assert status("derivative", eg.Market(m2), e, field="funding", op="<", value=0) == eg.FAIL
    rule = {"all": [["close", ">=", 99], ["delta_1m", ">", 0]]}
    assert status("field_rule", mk, e, when=rule) == eg.PASS
    assert status("field_rule", mk, e, when={"all": [["close", ">", 101]]}) == eg.FAIL
    assert status("field_rule", mk, e, when={"all": [["book_imbalance", ">", 0]]}) == eg.UNKNOWN


# ------------------------------------------------------------- broken and correct strategies

def trending_minutes(n=20_000, seed=7):
    rnd = random.Random(seed)
    px, rows = 100.0, []
    for i in range(n):
        o = px
        px *= math.exp(rnd.gauss(0, .003 if i // 900 % 2 else .0015))
        hi, lo = max(o, px) * (1 + rnd.random() * .0015), min(o, px) * (1 - rnd.random() * .0015)
        burst = 1 + 400 * abs(px / o - 1) + (20 if rnd.random() < .01 else 0)   # volume comes with moves
        buy, sell = rnd.lognormvariate(0, .8) * burst, rnd.lognormvariate(0, .8) * burst
        rows.append((T0 + i * MIN, o, hi, lo, px, buy, sell))
    a = np.array(rows)
    return {"t": a[:, 0].astype("i8"), "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4], "buy": a[:, 5], "sell": a[:, 6],
            "v": a[:, 5] + a[:, 6], "n": np.ones(n), "poc": a[:, 4], "oi": np.full(n, np.nan), "funding": np.full(n, np.nan)}


def guard(m, e, contract):
    return eg.verify(e, eg.Market(m), contract)["summary"]


def test_a_broken_strategy_is_caught_and_a_correct_one_passes():
    from strategy_audit import data, engine, signals
    m = trending_minutes()
    tf = 15
    b = data.resample(m, tf)
    s = signals.breakout_retest(b, tf * MIN)
    assert len(s) > 5
    stop, target, reach = signals.policy_exits(b, s, 48, .25)
    contract = ec.scalp_contracts(tf)["BREAKOUT_RETEST_VOLUME"]
    tr = engine.simulate(m, b["i1"][s.bar], s.side, stop, target, np.full(len(s), 48 * tf), max_reach=reach)
    px = m["o"][tr.entry]
    good = eg.Entries(side=tr.side, entry_ms=m["t"][tr.entry], signal_ms=(b["t"][s.bar] + tf * MIN)[tr.signal], entry_price=px,
                      stop=px * (1 - tr.side * tr.stop_dist), take_profit=px * (1 + tr.side * tr.tp_dist), hold_minutes=tr.hold,
                      exit_ms=m["t"][tr.exit], level=s.level[tr.signal])
    ok = guard(m, good, contract)
    assert ok["verdict"] == eg.MATCH, [(r["condition"], r["fail"], r["unknown"]) for r in ok["conditions"]]

    # Enters on every bar with a volume spike, without any level, at the signal's close, with a 0.5 % target.
    vol = b["v"] / np.r_[np.nan, signals.mean_last(b["v"], 19)[:-1]]
    k = np.flatnonzero(vol >= 1.2)[5:40]
    close = b["c"][k]
    bad = eg.Entries(side=np.ones(len(k), "i8"), entry_ms=b["t"][k] + (tf - 1) * MIN, signal_ms=b["t"][k] + tf * MIN,
                     entry_price=close, stop=close * .99, take_profit=close * 1.005, hold_minutes=np.full(len(k), 720.0),
                     level=close * 1.003)
    got = {r["condition"]: r for r in guard(m, bad, contract)["conditions"]}
    assert got["signal_known_before_fill"]["fail"] == len(k)
    assert got["tp_net_ge_1pct"]["fail"] == len(k)
    assert got["level_present"]["fail"] > .8 * len(k)
    assert got["retest_touch"]["fail"] > .5 * len(k)
    assert got["volume_spike"]["fail"] == 0                              # the one condition it does meet
    assert got["signal_known_before_fill"]["examples"][0]["observed"]["fill"] < got["signal_known_before_fill"]["examples"][0]["observed"]["signal"]


@pytest.mark.parametrize("tf", [5, 15, 60])
@pytest.mark.parametrize("name", ["SWEEP_RECLAIM", "BREAKOUT_RETEST_VOLUME", "VOL_EXPANSION_CONTINUATION", "POC_RECLAIM"])
def test_the_audit_generators_meet_their_contracts(name, tf):
    """The four generators of ``strategy_audit.signals`` as ``run_guards`` trades them. A failure here is a
    finding about the generator, not a reason to loosen the contract."""
    from strategy_audit import run_guards
    m = trending_minutes(30_000, seed=11)
    keep = (m["t"] - T0) // DAY != 9                        # a missing day, as in the public cache
    m = {k: v[keep] for k, v in m.items()}
    found = [x for x in run_guards.scalp(m) if x[0].strategy == f"{name}/{tf}m"]
    contract, e, info = found[0]
    s = guard(m, e, contract)
    assert len(e) >= 3, info
    claims = {r["condition"]: (r["fail"], r["unknown"]) for r in s["conditions"] if not r["policy"]}
    assert all(f == 0 for f, _ in claims.values()), claims
    assert all(r["fail"] == 0 for r in s["conditions"] if r["policy"])   # no fill or decision across the missing day


def test_poc_reversion_entries_meet_its_contract():
    from strategy_audit import run_guards
    m = trending_minutes(6000, seed=5)
    m["poc"] = (m["h"] + m["l"]) / 2
    jobs = run_guards.poc(m, "TESTUSDT")
    for contract, e, info in jobs:
        s = guard(m, e, contract)
        assert len(e) > 0
        bad = {r["condition"]: r["fail"] for r in s["conditions"] if r["fail"] and not r["policy"]}
        assert not bad, (contract.strategy, bad)


def test_every_contract_names_its_source_and_known_checks():
    for name, c in ec.all_contracts().items():
        assert c.conditions, name
        for cond in c.conditions:
            assert cond.check in eg.CHECKS, (name, cond.check)
            assert cond.claim, (name, cond.label)
        assert c.sources or all(x.source for x in c.conditions), name
        for src in [x.source for x in c.conditions] + list(c.sources):
            for part in filter(None, src.split("; ")):
                path = part.split(":")[0]
                assert (Path(__file__).resolve().parents[4] / path).exists(), (name, path)


def test_unknown_is_never_counted_as_pass():
    mk = eg.Market(flat_minutes(100))
    c = eg.Contract("x", "", (eg.Condition("wall_present", {}, "f:1", "a wall"),))
    s = eg.verify(entries(signal_ms=[T0 + 50 * MIN]), mk, c)["summary"]
    row = s["conditions"][0]
    assert (row["pass"], row["fail"], row["unknown"]) == (0, 0, 1)
    assert s["verdict"] == eg.INSUFFICIENT


def test_what_coarse_data_cannot_show_is_no_violation():
    m = flat_minutes(30)
    m["buy"][:], m["sell"][:] = .1, .9
    e = entries(entry_ms=[T0 + 20 * MIN])
    exact, coarse = {"mode": "minutes", "window": 1, "least": .2}, {"mode": "minutes", "window": 1, "least": .2, "approximate": True}
    for p, want in ((exact, eg.VIOLATIONS), (coarse, eg.INSUFFICIENT)):
        got = eg.verify(e, eg.Market(m), eg.Contract("x", "", (eg.Condition("delta_sign", p, "s", "c"),)), keep_rows=False)
        assert got["summary"]["verdict"] == want and got["rows"] == []


def test_journal_trades_are_checked_by_version_part_and_exact_time(tmp_path):
    from strategy_audit import run_guards
    m = flat_minutes(3 * 1440)
    m["h"][60:120] = 101.0
    head = ",".join(run_guards.JOURNAL_COLUMNS)
    at = T0 + 1440 * MIN
    far, near = 102.0, 100.5
    rows = [
        # two trades of one variant inside one minute, the second after the first has ended
        f"density_bounce,2.0,R025_A05_TP100,1,x,BID,99.99,{at},LONG,{at + 1000},100,{far},99.9,{at + 5000}",
        f"density_bounce,2.0,R025_A05_TP100,2,x,BID,99.99,{at},LONG,{at + 9000},100,{far},99.9,{at + 9500}",
        f"density_bounce,2.0,CONTROL_TP100,3,x,ASK,99.99,{at},LONG,{at + 1000},100,{far},99.9,{at + 5000}",
        # the version before had other targets: counted, not judged
        f"density_bounce,1.0,R025_A05_TP05,1,x,BID,99.99,{at},LONG,{at + 1000},100,{near},99.9,{at + 5000}",
        # two lines of one grid are open at the same time
        f"volatility_harvest,2.0,GRID_S025_N3,1,L1,BUY,100,{at},LONG,{at},100,{far},99,{at + 60 * MIN}",
        f"volatility_harvest,2.0,GRID_S025_N3,2,L2,BUY,100,{at},LONG,{at + MIN},100,{far},99,{at + 60 * MIN}",
        # the level is the high of the hour 01:00-02:00, known at 02:00; the scalp records the latter, the grid the former
        f"book_tape_scalp,2.0,BREAK,1,1h,HIGH,101,{T0 + 120 * MIN},LONG,{at + 1000},100.03,{far},99.5,{at + 5000}",
        f"legacy_grid,1.0,BASE,1,1H,HIGH,101,{T0 + 60 * MIN},SHORT,{at},100,98.5,101,{at + 5 * MIN}"]
    f = tmp_path / "journal.csv"
    f.write_text(head + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    got, _ = run_guards.run(m, run_guards.journal(m, f))
    by = {s["strategy"]: {r["condition"]: (r["pass"], r["fail"]) for r in s["conditions"]} for s in got}
    assert by["density_bounce 1.0"] == {}
    assert by["density_bounce 2.0/WALL"]["no_overlap"] == (2, 0) and "wall_present" in by["density_bounce 2.0/WALL"]
    assert "wall_present" not in by["density_bounce 2.0/CONTROL"]
    assert by["volatility_harvest 2.0/GRID"]["no_overlap"] == (2, 0) and "limit_away" not in by["volatility_harvest 2.0/GRID"]
    assert by["book_tape_scalp 2.0"]["level_present"] == (1, 0) and by["book_tape_scalp 2.0"]["signal_known_before_fill"] == (1, 0)
    assert by["legacy_grid 1.0"]["level_present"] == (1, 0)


def test_book_strategies_are_checked_against_the_recorded_book():
    from strategy_audit import guard_book as gb
    wall = 6000.0                                          # 600,000 USD at 100
    messages = [("snapshot", 1000, [["100", str(wall)], ["99.9", "1"]], [["100.2", "1"], ["100.3", "1"]]),
                ("delta", 9000, [["99.8", "1"]], []),
                ("delta", 10_000, [], [["100.1", "1"]]),       # the ask comes down to the order in front of the density
                ("delta", 11_000, [["100", "10"]], []),        # the density is taken away
                ("delta", 90_000, [], [["100.05", "1"]]),
                ("delta", 95_000, [["100.0", "50"]], [["100.1", "0"], ["100.05", "0"], ["100.02", "1"]])]
    t = dict(strategy_id="density_bounce", variant="R050_A05_TP100", level_type="BID", direction="LONG", level=100.0, price=100.1, at=10_000)
    good = gb.check_day(messages, [t])
    assert {k[1]: v[:2] for k, v in good.items()} == {"wall_rested": [1, 0], "wall_share": [1, 0], "limit_reached": [1, 0],
                                                           "wall_in_front": [1, 0]}
    old = {k[1]: v[:2] for k, v in gb.check_day(messages, [dict(t, variant="R050_A60_TP100")]).items()}
    assert old["wall_rested"] == [0, 1]                    # it had rested nine seconds, not sixty
    late = {k[1]: v[:2] for k, v in gb.check_day(messages, [dict(t, at=90_000, price=100.05)]).items()}
    assert late["wall_in_front"] == [0, 1] and late["limit_reached"] == [1, 0]
    crowd = [("snapshot", 1000, [["100", str(wall)], ["99.99", "20000"]], [["100.2", "1"]]), *messages[1:]]
    small = {k[1]: v[:2] for k, v in gb.check_day(crowd, [t]).items()}
    assert small["wall_share"] == [0, 1] and small["wall_rested"] == [1, 0]     # 0.3 of what rests beside it: enough only for R025
    assert {k[1]: v[:2] for k, v in gb.check_day(crowd, [dict(t, variant="R025_A05_TP100")]).items()}["wall_share"] == [1, 0]
    none = {k[1]: v[:2] for k, v in gb.check_day(messages, [dict(t, level=99.9)]).items()}
    assert none["wall_rested"] == [0, 1]
    s = dict(strategy_id="book_tape_scalp", variant="BREAK", level_type="HIGH", direction="LONG", level=100.0, price=100.02 * 1.0002, at=95_000)
    pressed = messages[:-1] + [("delta", 94_800, [["100.0", "50"]], [["100.1", "0"], ["100.05", "0"], ["100.02", "1"]]), ("delta", 95_000, [], [])]
    assert {k[1]: v[:2] for k, v in gb.check_day(pressed, [s]).items()} == {"book_pressure": [1, 0], "fill_price": [1, 0]}
    against = {k[1]: v[:2] for k, v in gb.check_day(pressed, [dict(s, direction="SHORT")]).items()}
    assert against == {"book_pressure": [0, 1], "fill_price": [0, 1]}


def test_journal_run_keeps_the_audit_part_of_the_same_report(tmp_path):
    from strategy_audit import run_guards as rg
    meta = {"symbol": "BTCUSDT", "first": "2020-03-25", "through": "2026-12-25", "minutes": 10, "book_rows": 0}

    def row(name, part, verdict="MATCH"):
        return {"strategy": name, "run": part, "verdict": verdict, "verdict_ru": "", "entries": 1, "conditions": []}

    def names(doc):
        return [(s["strategy"], s["verdict"]) for s in doc["strategies"]]
    rg.report([row("SWEEP/5m", "scalp"), row("OLD/5m", "scalp")], {"SWEEP/5m": {"strategy": "SWEEP/5m"}}, meta, tmp_path)
    doc = rg.report([row("poc_reversion 2.0", "journal")], {"poc_reversion 2.0": {"strategy": "poc_reversion 2.0"}}, meta, tmp_path)
    assert names(doc) == [("SWEEP/5m", "MATCH"), ("OLD/5m", "MATCH"), ("poc_reversion 2.0", "MATCH")]
    assert len(doc["contracts"]) == 2 and len(doc["verdicts"]) == 3
    doc = rg.report([row("SWEEP/5m", "scalp", "VIOLATIONS")], {}, meta, tmp_path)      # a rerun replaces its own part, whole
    assert names(doc) == [("poc_reversion 2.0", "MATCH"), ("SWEEP/5m", "VIOLATIONS")]
    doc = rg.report([row("SWEEP/5m", "scalp")], {}, {**meta, "minutes": 11}, tmp_path)  # other minutes: nothing is carried over
    assert names(doc) == [("SWEEP/5m", "MATCH")]


def test_moving_average_rule_is_checked_with_its_own_averages():
    from math_backtest import rule_replay
    from strategy_audit import run_guards as rg
    n = 300 * 5
    m = flat_minutes(n)
    wave = 100 + 3 * np.sin(np.arange(n) / 90)
    m["o"], m["c"] = wave.copy(), np.r_[wave[1:], wave[-1]]
    m["h"], m["l"] = np.maximum(m["o"], m["c"]) + .01, np.minimum(m["o"], m["c"]) - .01
    rule = {"kind": "strategy", "side": "sma_cross", "technical": {"timeframe": "5m", "fast": 5, "slow": 20}, "take_profit_pct": 1.3,
            "stop_loss_pct": 3, "max_holding_minutes": 60, "notional": 100,
            "when": {"any": [["sma_cross_up", "==", 1], ["sma_cross_down", "==", 1]]}}
    (contract, e, info), = rg.rules(m, {"cross": json.dumps(rule)})
    assert info["trades"] >= 3
    got = {r["condition"]: r for r in eg.verify(e, eg.Market(m), contract)["summary"]["conditions"]}["field_rule"]
    assert (got["pass"], got["fail"], got["unknown"]) == (len(e), 0, 0)
    e.signal_ms = e.signal_ms + 5 * eg.MIN                 # one bar later there is no cross
    e.entry_ms = e.entry_ms + 5 * eg.MIN
    got = {r["condition"]: r for r in eg.verify(e, eg.Market(m), contract)["summary"]["conditions"]}["field_rule"]
    assert got["fail"] == len(e)


def test_minute_with_prices_but_no_poc_is_missing_not_quiet():
    """The price may have crossed every level in it: Grid's journal calls such a minute missing, and so must the check."""
    from strategy_audit import run_guards as rg
    m = flat_minutes(20)
    m["poc"] = np.full(20, 100.0)
    m["poc"][7] = np.nan
    keep = np.arange(20) != 12
    m = {k: v[keep] for k, v in m.items()}
    assert [r[5] for r in rg._poc_rows(m)] == ["missing" if i == 7 else "quiet" if i == 12 else "bar" for i in range(20)]


def test_journal_export_names_every_column():
    """The reader finds the columns by name: an expression without an alias arrives as "int8"."""
    import re
    from strategy_audit import run_guards as rg
    listed = re.search(r"SELECT (.*?)\sFROM strategy_journal_trades", rg.JOURNAL_SQL, re.S)[1]
    listed = re.sub(r"\(extract[^)]*\)\*1000\)::bigint", "x", listed)
    assert tuple(c.split()[-1] for c in listed.split(",")) == rg.JOURNAL_COLUMNS


def test_contracts_charge_the_slippage_the_strategies_charge():
    from math_backtest import poc_reversion, rule_replay, tape_scalp, volatility_harvest

    def params(c, check):
        return next(q.params for q in c.conditions if q.check == check)
    known = ec.journal_contracts()
    for name, slip in (("poc_reversion", poc_reversion.SLIPPAGE_BPS), ("book_tape_scalp", tape_scalp.SLIPPAGE_BPS),
                       ("volatility_harvest", volatility_harvest.SLIPPAGE_BPS)):
        assert params(known[name], "tp_net_ge_1pct")["slip_bps"] == slip, name
    assert params(known["poc_reversion"], "signal_known_before_fill")["max_slip_bps"] == poc_reversion.SLIPPAGE_BPS
    assert params(known["book_tape_scalp"], "signal_known_before_fill")["max_slip_bps"] == tape_scalp.SLIPPAGE_BPS + tape_scalp.NEAR * 1e4
    rule = ec.rule_contract(rule_replay.DEFAULT)
    assert params(rule, "signal_known_before_fill")["max_slip_bps"] == pytest.approx(rule_replay.SLIPPAGE * 1e4)


def test_book_templates_are_checked_like_every_other_strategy(tmp_path):
    from strategy_audit import data, run_guards as rg
    n = 60 * 30
    m = flat_minutes(n)
    m.update(poc=np.full(n, 100.0), funding=np.full(n, np.nan))
    bars = data.resample(m, 5)
    at = int(bars["t"][40])
    (tmp_path / "book-templates").mkdir()
    assert list(rg.book_templates(m, tmp_path)) == []                       # nothing replayed yet: nothing to check
    for tf in ("5m", "15m", "1h"):
        np.savez(tmp_path / f"book-bars-{tf}.npz", **bars)
    np.savez(tmp_path / "book-templates" / "5m-0.npz", names=np.array(["level_imbalance_filter/band/long"]), bars=1,
             rows=np.array([[0, int(x), 200.0, 50.0, .3] for x in bars["t"][[40, 41, 300]]]))      # template, bar, target and stop in bps, imbalance
    (contract, e, info), = rg.book_templates(m, tmp_path)
    assert contract.strategy == "book.level_imbalance_filter/5m/band" and (info["signals"], len(e)) == (3, 2)     # the second came while the first was open
    assert e.signal_ms.tolist() == e.entry_ms.tolist() == [at + 5 * eg.MIN, int(bars["t"][300]) + 5 * eg.MIN]               # known at the bar's close, filled at the next open
    book = {"t": e.signal_ms - eg.MIN, "mid": [100.0] * 2, "resolved": [1.0] * 2, "bid_20": [2e6] * 2, "ask_20": [1e6] * 2}
    got = {r["condition"]: (r["pass"], r["fail"]) for r in eg.verify(e, eg.Market(m, book), contract)["summary"]["conditions"]}
    assert got["book_imbalance"] == got["tp_net_ge_1pct"] == got["signal_known_before_fill"] == (2, 0)


def test_level_entries_of_all_four_kinds_meet_their_contracts():
    from strategy_audit import run_guards
    m = trending_minutes(40_000, seed=3)
    m.update(funding=np.full(len(m["t"]), np.nan))
    seen = {}
    for contract, e, _ in run_guards.levels(m):
        s = guard(m, e, contract)
        assert not {r["condition"]: r["fail"] for r in s["conditions"] if r["fail"]}, contract.strategy
        kind = contract.strategy.split("/")[0]
        seen[kind] = seen.get(kind, 0) + len(e)
    assert set(seen) == {"LEVEL_BREAKOUT", "LEVEL_FALSE_BREAKOUT", "LEVEL_RETEST", "LEVEL_BOUNCE"} and min(seen.values()) >= 10, seen


def test_levels_of_a_month_and_a_year_cover_their_calendar_period():
    """Levels of a year had no length and were never checked; a leap year has 366 days."""
    from strategy_audit import run_guards
    start = np.array(["2024-01-01", "2025-01-01"], "datetime64[ms]").astype("i8")
    assert run_guards._calendar_minutes(start, "Y").tolist() == [366 * 1440, 365 * 1440]
    assert run_guards._calendar_minutes(start, "M").tolist() == [31 * 1440] * 2


def test_poc_journal_is_checked_on_the_minutes_it_was_walked_over(tmp_path):
    """63,777 entries were called wrong: the strategy fills at the first trade of the minute, the kline opens at the
    close before it. Without the archive's minutes such a price is unknown, not a violation."""
    from strategy_audit import run_guards
    m = flat_minutes(200)
    tape = {k: m[k].copy() for k in ("t", "o", "h", "l", "c", "buy", "sell", "poc")}
    tape["o"][100] = 99.5
    tape["poc"][10] = tape["h"][10] = 102.0
    at, fill = T0 + 100 * MIN, 99.5 * 1.0002
    f = tmp_path / "journal.csv"
    f.write_text(",".join(run_guards.JOURNAL_COLUMNS) + f"\npoc_reversion,2.0,ALL,1,1m,POC,102,{T0 + 10 * MIN},LONG,{at},{fill},102,99,{at + 5 * MIN}\n",
                 encoding="utf-8")

    def check():
        got, _ = run_guards.run(m, run_guards.journal(m, f, run_guards._tape(f)))
        s = next(s for s in got if s["strategy"] == "poc_reversion 2.0")
        return {r["condition"]: (r["pass"], r["fail"], r["unknown"]) for r in s["conditions"]}
    alone = check()
    assert alone["signal_known_before_fill"] == alone["poc_level_untouched"] == (0, 0, 1)
    np.savez(tmp_path / "tape.npz", **tape)
    both = check()
    assert both["signal_known_before_fill"] == both["poc_level_untouched"] == (1, 0, 0)


def test_a_density_beyond_the_recorded_book_is_not_called_gone():
    """21 November 2025: price moved away from the density, the record's 200 levels no longer reached it, and one message
    later price jumped through the order. Nine entries were called entries without a density."""
    from strategy_audit import guard_book as gb
    def day(asks_left):
        return [("snapshot", 1000, [["99.4", "1"]], [["99.6", "1"], ["99.96", "1"], ["100", "6000"], ["100.3", "1"]]),
                ("delta", 9000, [["99.95", "1"]], []),
                ("delta", 10_000, [["99.95", "0"]], [["100", "0"], *asks_left]),
                ("delta", 12_000, [["99.97", "1"]], [["99.6", "0"], ["99.96", "0"], ["100.3", "1"]])]
    t = dict(strategy_id="density_bounce", variant="HOLD_TP100", level_type="ASK", direction="SHORT", level=100.0, price=99.97, at=12_000)
    beyond = {k[1]: v[:2] for k, v in gb.check_day(day([["100.3", "0"]]), [t]).items()}
    assert "wall_in_front" not in beyond and beyond["limit_reached"] == beyond["wall_rested"] == [1, 0]
    inside = {k[1]: v[:2] for k, v in gb.check_day(day([]), [t]).items()}
    assert inside["wall_in_front"] == [0, 1]                # levels behind it are still recorded: it was taken away
