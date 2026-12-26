"""The arrays of the strategy audit give the decisions and results of the audited code."""
import json
import math
import random
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from math_backtest.research import exit_policy, protocol_statistics, scalp_entries as se      # noqa: E402
from math_backtest.research.smc import market_structure                                       # noqa: E402
from math_backtest.research.volatility import VolatilityObservatory                           # noqa: E402
from math_backtest.research.volume_profile import proxy_profile                               # noqa: E402
from strategy_audit import data, engine, signals, stats                                       # noqa: E402

STEP = 900_000
T0 = 1_700_006_400_000


def bars(n=2400, seed=3):
    rnd = random.Random(seed)
    px, out = 100.0, []
    for i in range(n):
        o = px
        px *= math.exp(rnd.gauss(0, .004 if i // 150 % 2 else .0015))
        hi, lo = max(o, px) * (1 + rnd.random() * .002), min(o, px) * (1 - rnd.random() * .002)
        out.append({"t": T0 + i * STEP, "open": o, "high": hi, "low": lo, "close": px,
                    "volume": rnd.lognormvariate(0, .6), "delta": rnd.gauss(0, 1)})
    return out


def arrays(rows):
    names = {"t": "t", "o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"}
    b = {k: np.array([r[v] for r in rows]) for k, v in names.items()}
    d = np.array([r["delta"] for r in rows])
    return dict(b, buy=np.maximum(d, 0), sell=np.maximum(-d, 0))


def days_of(rows):
    return {r["t"] // 86_400_000 for r in rows}


@pytest.fixture(scope="module")
def case():
    rows = bars()
    smc = market_structure(rows, bar_ms=STEP)
    vol = VolatilityObservatory().snapshots(rows, bar_ms=STEP)
    days = {}
    for r in rows:
        days.setdefault(r["t"] // 86_400_000, []).append(r)
    profiles = [proxy_profile(x, known_at=(d + 1) * 86_400_000) for d, x in sorted(days.items())]
    flow = [{"t": r["t"], "known_at": r["t"] + STEP, "delta": r["delta"]} for r in rows]
    return rows, smc, vol, profiles, flow


@pytest.mark.parametrize("name", ["sweep", "retest", "expansion", "poc"])
def test_signals_are_those_of_the_generators(case, name):
    rows, smc, vol, profiles, flow = case
    b = arrays(rows)

    def original(policy):
        kw = {"bar_ms": STEP, "exit_policy": policy}
        return {"sweep": lambda: se.sweep_reclaim_entries(rows, smc, vol, **kw),
                "retest": lambda: se.breakout_retest_volume_entries(rows, smc, vol, **kw),
                "expansion": lambda: se.volatility_expansion_entries(rows, vol, **kw),
                "poc": lambda: se.poc_reclaim_entries(rows, profiles, flow, vol, **kw)}[name]()
    # the generator takes any daily profile; the audit gives it the volume profile (tested below)
    daily = (np.array(sorted(days_of(rows))), np.array([(p.poc, p.vah, p.val) for p in profiles]).T)
    got = {"sweep": lambda: signals.sweep_reclaim(b), "retest": lambda: signals.breakout_retest(b, STEP),
           "expansion": lambda: signals.expansion(b), "poc": lambda: signals.poc_reclaim(b, STEP, daily)}[name]()
    every = original(None)
    assert len(every) > 15
    want = sorted((e.decision_time, e.direction) for e in every)
    assert sorted((int(b["t"][i]) + STEP, "long" if s > 0 else "short") for i, s in zip(got.bar, got.side)) == want
    # stops, levels and skipped signals of the exit policy
    stop, target, reach = signals.policy_exits(b, got)
    mine = {(int(b["t"][i]) + STEP, "long" if got.side[k] > 0 else "short", round(stop[k], 6)): k
            for k, i in enumerate(got.bar)}             # two levels can give a signal at one bar
    planned = original(exit_policy.DEFAULT_EXIT_POLICY)
    assert len(planned) > 5
    for e in planned:
        k = mine[e.decision_time, e.direction, round(e.signal.stop_loss, 6)]
        if abs(target[k] / b["c"][got.bar[k]] - 1) <= reach[k]:
            assert target[k] == pytest.approx(e.signal.take_profit, rel=1e-9)


def minutes(prices, funding=None):
    """One bar per row (o, h, l, c)."""
    p = np.array(prices, "f8")
    t = T0 + np.arange(len(p)) * 60_000
    f = np.full(len(p), np.nan)
    for i, r in (funding or {}).items():
        f[i] = r
    return {"t": t, "o": p[:, 0], "h": p[:, 1], "l": p[:, 2], "c": p[:, 3], "funding": f}


FLAT = (100, 100, 100, 100)


def one(m, side=1, stop=95.0, target=np.nan, hold=10, **kw):
    return engine.simulate(m, [1], [side], [stop], [target], [hold], **kw)


def test_the_least_target_nets_one_percent_as_the_exit_policy_says():
    c = engine.COSTS
    plan = exit_policy.ExitCosts(c.taker, c.maker, c.slip_bps, 0.0, c.expected_funding_bps)
    for side, name, stop in ((1, "long", 95.0), (-1, "short", 105.0)):
        fill = 100 * (1 + side * c.slip_bps / 1e4)
        want = exit_policy.min_take_profit_price(name, fill, plan, holding_ms=600 * 60_000, stop=stop)
        assert float(engine.min_target(side, fill, stop, 600)) == pytest.approx(want, rel=1e-12)


def test_a_target_fills_only_when_traded_through_and_the_stop_comes_first():
    goal = float(engine.min_target(1, 100.02, 95.0, 10))
    touch = minutes([FLAT, FLAT, (100, goal, 100, goal), FLAT, FLAT])
    assert one(touch).reason[0] == engine.TIME
    through = minutes([FLAT, FLAT, (100, goal + .01, 100, goal), FLAT])
    x = one(through)
    assert x.reason[0] == engine.TP and x.net[0] >= .01 and x.gross[0] == pytest.approx(goal / 100 - 1)
    both = one(minutes([FLAT, FLAT, (100, goal + 1, 94, 100), FLAT]))
    assert both.reason[0] == engine.SL and both.gross[0] == pytest.approx(-.05)


def test_fills_happen_at_the_next_open_and_gaps_are_not_smoothed():
    m = minutes([(100, 100, 100, 100), (101, 101, 101, 101), (90, 90, 90, 90), FLAT])
    x = one(m)
    assert x.entry[0] == 1 and x.reason[0] == engine.SL
    assert x.gross[0] == pytest.approx(90 / 101 - 1)            # opened below the stop: its open, not 95
    cost = .00055 + 2e-4 + (.00055 + 2e-4) * 90 / 101
    assert x.net[0] == pytest.approx(x.gross[0] - cost)
    hole = minutes([FLAT, FLAT, (99, 99, 99, 99), FLAT])
    hole["t"][3:] += 600_000
    assert one(hole).reason[0] == engine.GAP and one(hole).gross[0] == pytest.approx(-.01)
    assert len(one(minutes([FLAT, (94, 94, 94, 94)]))) == 0      # opened beyond its own stop


def test_funding_is_paid_by_longs_and_received_by_shorts():
    m = minutes([FLAT] * 8, {1: .5, 3: .001})                    # the one at the entry minute was settled before it
    assert one(m, hold=5).funding[0] == pytest.approx(.001)
    assert one(m, -1, 105.0, hold=5).funding[0] == pytest.approx(-.001)


@pytest.mark.parametrize("side", [1, -1])
def test_a_filled_target_nets_one_percent_whatever_funding_was_paid(side):
    n = 3000
    prices = 100 * (1 + side * np.linspace(0, .06, n))
    funding = {k: side * .002 for k in range(100, 2900, 480)}
    m = minutes([(p, p, p, p) for p in prices], funding)
    tr = one(m, side, stop=100 * (1 - side * .05), hold=2900)
    assert tr.reason[0] == engine.TP and tr.funding[0] > .003 and .01 <= tr.net[0] + 1e-9 < .0111


def test_one_position_at_a_time():
    m = minutes([FLAT] * 40)
    kw = dict(side=[1] * 4, stop=[95.0] * 4, target=[np.nan] * 4, hold_min=[10] * 4)
    assert list(engine.simulate(m, [1, 5, 11, 12], **kw).signal) == [0, 2]
    assert len(engine.simulate(m, [1, 5, 11, 12], overlap=True, **kw)) == 4


def test_resampling_keeps_only_complete_bars():
    m = minutes([(i, i + 1, i - 1, i + .5) for i in range(1, 41)])
    m["t"] -= m["t"][0] % 300_000
    m.update({k: np.ones(40) for k in ("v", "buy", "sell", "n")})
    m = {k: np.delete(v, 12) for k, v in m.items()}
    b = data.resample(m, 5)
    assert [int(x - m["t"][0]) // 300_000 for x in b["t"]] == [0, 1, 3, 4, 5, 6, 7]
    assert b["o"][2] == 16 and b["h"][2] == 21 and b["l"][2] == 15 and b["c"][2] == 20.5 and b["v"][2] == 5
    assert m["t"][b["i1"][0]] == m["t"][0] + 300_000


def walk(days, seed=0, start=T0):
    """Minutes of a random walk from midnight of the day of ``start``."""
    rng = np.random.default_rng(seed)
    n = days * 1440
    c = 100 * np.exp(np.cumsum(rng.normal(0, 4e-4, n)))
    o = np.r_[100, c[:-1]]
    v = rng.lognormal(0, 1, n)
    buy = v * rng.uniform(0, 1, n)
    return {"t": start // 86_400_000 * 86_400_000 + np.arange(n) * 60_000, "o": o, "h": np.maximum(o, c) * 1.0002, "l": np.minimum(o, c) * .9998,
            "c": c, "v": v, "buy": buy, "sell": v - buy, "n": np.ones(n), "poc": c, "funding": np.full(n, np.nan)}


def test_weeks_begin_on_monday():
    m = walk(30)
    b = data.resample(m, 10_080)
    assert len(b["t"]) == 3
    assert all((np.datetime64(int(t), "ms").astype("datetime64[D]").astype(int) + 3) % 7 == 0 for t in b["t"])
    assert len(data.resample(m, 1440)["t"]) == 30


def test_the_poc_is_of_the_volume_profile_and_of_the_day_before():
    from math_backtest.research import entry_guard
    m = walk(8, 3)
    days, area = signals.day_profiles(m)
    guard = entry_guard.Market(m)
    assert len(days) == 8
    for d, poc, high, low in zip(days, *area):
        assert poc == pytest.approx(guard.day_poc(int(d) * 86_400_000, .001), rel=1e-12) and low < poc < high
    # by hand: nearly all volume of a day at one price
    m["v"][:1440] = 1e-6
    m["v"][700] = 1e6
    poc = signals.day_profiles(m)[1][0, 0]
    assert m["l"][700] * .999 <= poc <= m["h"][700] * 1.001
    # the whole third day is missing: no POC on the fourth, whatever the second had
    keep = (np.arange(len(m["t"])) // 1440 != 2)
    x = {k: v[keep] for k, v in m.items()}
    got = signals.previous_day(signals.day_profiles(x), m["t"][0] + np.arange(8) * 86_400_000)
    assert np.isfinite(got[0]).tolist() == [False, True, True, False, True, True, True, True]
    b = data.resample(x, 5)
    s = signals.poc_reclaim(b, 300_000, signals.day_profiles(x))
    at = (b["t"][s.bar] + 300_000 - m["t"][0]) // 86_400_000
    assert len(s) and not (at == 3).any() and (at > 3).any()


def test_a_day_with_a_missing_minute_has_no_poc():
    m = {k: np.delete(v, 100) for k, v in walk(2).items()}
    days, area = signals.day_profiles(m)
    assert len(days) == 1 and area.shape == (3, 1)
    assert np.isnan(signals.previous_day(signals.day_profiles({k: v[:50] for k, v in m.items()}), m["t"][:3])).all()


def test_a_signal_is_dropped_when_its_fill_comes_after_a_hole():
    m = minutes([FLAT] * 60)
    m["t"][30:] += 86_400_000
    kw = dict(side=[1] * 4, stop=[95.0] * 4, target=[np.nan] * 4, hold_min=[3] * 4, overlap=True)
    assert list(engine.simulate(m, [0, 29, 30, 31], **kw).entry) == [0, 29, 31]       # row 30: a day after the decision
    assert list(engine.simulate(m, [5, 30, 49, 50], history=20, **kw).entry) == [5, 50]
    assert engine.history(15) == 315


def test_one_bar_templates_say_that_they_are_no_strategies(tmp_path, monkeypatch):
    from strategy_audit import run_templates as rt
    m = walk(12, 5)
    monkeypatch.setattr(rt, "TIMEFRAMES", {"1h": 60})
    monkeypatch.setattr(rt.data, "load", lambda _: m)
    np.savez(tmp_path / "bars-1h.npz", **data.resample(m, 60))
    (tmp_path / "templates").mkdir()
    np.savez(tmp_path / "templates" / "1h-0000000.npz", feature=np.random.default_rng(0).normal(size=288))
    event = {k: np.arange(40, 280, 9) for k in rt.TOKENS}
    monkeypatch.setattr(rt, "agent_events", lambda b: event)
    rt.assess(tmp_path)
    got = json.loads((tmp_path / "audit-templates.json").read_text(encoding="utf-8"))
    assert got and {r["kind"] for r in got} == {"event_statistics"}
    assert all(set(r["whole_history"]["exits"]) and r["whole_history"]["exits"]["TP"] == 0 for r in got)


def test_the_condition_search_runs_below_normal_priority(tmp_path, monkeypatch):
    from strategy_audit import books, run_conditions
    called = []
    monkeypatch.setattr(books, "low_priority", lambda: called.append(1))
    monkeypatch.setattr(run_conditions, "strategies", lambda *a, **k: {})
    run_conditions.main([str(tmp_path / "BTC")])
    assert called == [1]


def test_binary_copy_is_read_back():
    import struct
    rows = [(1.0, float("nan")), (2.5, -3.0)]
    blob = b"PGCOPY\n\xff\r\n\0" + bytes(8)
    blob += b"".join(struct.pack(">hidid", 2, 8, a, 8, b) for a, b in rows) + b"\xff\xff"
    assert np.array_equal(data.parse_copy(blob, 2), np.array(rows), equal_nan=True)


def test_values_are_never_taken_from_later():
    t = np.array([0, 60_000, 120_000, 180_000])
    got = data.last_known(np.array([60_000, 150_000]), np.array([1.0, 2.0]), t, 70_000)
    assert np.array_equal(got, [np.nan, 1, 1, 2], equal_nan=True)
    marks = np.arange(0, 3) * data.FUNDING_MS
    assert np.array_equal(data.funding_settlements(marks, marks[:2], np.array([.1, .2])), [.1, .2, np.nan], equal_nan=True)


def test_statistics_agree_with_the_protocol():
    x = np.random.default_rng(1).normal(.05, 1, 400)
    want = protocol_statistics.deflated_sharpe(list(x), 50)["deflated_sharpe_ratio"]
    assert stats.deflated_sharpe(x, 50) == pytest.approx(want, abs=1e-9)
    noise = np.random.default_rng(2).normal(0, 1, (20, 500))
    assert stats.spa(noise) > .05
    noise[7] += .4
    assert stats.spa(noise) < .01
    assert list(stats.benjamini_hochberg([.01, .04, .03, .5])) == pytest.approx([.04, .16 / 3, .16 / 3, .5])
    lo, hi = stats.interval(x)
    assert lo < x.mean() < hi and hi - lo == pytest.approx(4 * x.std() / 20, rel=.3)


def test_regimes_do_not_know_the_future():
    rnd = np.random.default_rng(5)
    n = 60 * 1440
    px = 100 * np.exp(np.cumsum(rnd.normal(0, 1e-4, n)))
    m = {"t": T0 // 300_000 * 300_000 + np.arange(n) * 60_000, "o": px}
    whole = stats.regimes(m)
    part = stats.regimes({k: v[:50 * 1440] for k, v in m.items()})
    assert all(np.array_equal(a[:50 * 1440 - 5], b[:-5]) for a, b in zip(whole, part))


def test_verdicts():
    assert stats.verdict(50, .1, .2) == "мало данных"
    assert stats.verdict(500, -.2, -.1) == "убыточна"
    assert stats.verdict(500, .1, .2, .5) == "преимущество не доказано"
    assert stats.verdict(500, .1, .2, .99) == "прибыльна"
