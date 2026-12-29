"""The single simulated exit policy: TP >= 1 % net of all costs, never breakeven."""
import math
import random

import pytest

from math_backtest.research import exit_policy as xp
from math_backtest.research.execution import ExecutionPolicy, ScaleSignal, Signal, simulate_scale_trade, simulate_trade
from math_backtest.research.scalp_entries import volatility_expansion_entries
from math_backtest.research.volatility import VolatilityObservatory

COSTS = xp.ExitCosts(entry_fee_rate=.00055, exit_fee_rate=.0002, entry_adverse_bps=3.0, exit_adverse_bps=0.0,
                     funding_bps_per_8h=1.0)


@pytest.mark.parametrize("minimum", [float("nan"), float("inf"), -0.01])
def test_minimum_tp_rejects_invalid_profit_fraction(minimum):
    with pytest.raises(ValueError):
        xp.min_tp_price("long", 100.0, COSTS, minimum)


def test_large_finite_long_target_remains_mathematically_valid():
    assert xp.min_tp_price("long", 100.0, xp.ExitCosts(0.0, 0.0), 1.0) == 200.0


def test_impossible_long_target_is_a_refusal_not_division_by_zero():
    costs = xp.ExitCosts(0.0, 0.0, funding_bps_per_8h=10_000)
    with pytest.raises(ValueError, match=xp.TP_BELOW_MIN_NET):
        xp.min_tp_price("long", 100.0, costs, .01, holding_ms=1)


@pytest.mark.parametrize("net", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_pnl_cannot_pass_take_profit_invariant(net):
    report = xp.exit_summary([{"exit_reason": "TP", "entry_notional": 100, "net_pnl": net}])
    assert not report["tp_invariant_ok"] and report["tp_below_min_net"] == 1
    assert report["net_pct_per_trade"] == {"mean": None, "min": None, "max": None}


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("costs", [COSTS, xp.ExitCosts(.0006, .0006, 2.0, 2.0, 0.0), xp.ExitCosts(0, 0)])
def test_min_take_profit_nets_exactly_the_minimum(side, costs):
    hold = 4 * 3_600_000
    tp = xp.min_take_profit_price(side, 100.0, costs, xp.DEFAULT_EXIT_POLICY, hold)
    net = xp.net_fraction_at_exit(side, 100.0, tp, costs, hold)
    assert net == pytest.approx(0.01, abs=1e-12)
    # a hair less favourable is below the minimum
    worse = tp * (1 - 1e-6) if side == "long" else tp * (1 + 1e-6)
    assert xp.net_fraction_at_exit(side, 100.0, worse, costs, hold) < 0.01
    # the TP is always beyond breakeven by more than the costs
    assert (tp >= 101.0) if side == "long" else (tp <= 99.0)


def test_plan_uses_nearest_profitable_level_else_minimum():
    p = xp.ExitPolicy(max_holding_bars=None)
    floor = xp.min_take_profit_price("long", xp.expected_entry_fill("long", 100, COSTS), COSTS, p)
    plan = xp.plan_exit("long", 100.0, COSTS, p, levels=[100.5, 101.0, floor + .3, floor + 2, 99], atr_pct=.002)
    assert (plan.tp_basis, plan.take_profit) == ("LEVEL", pytest.approx(floor + .3))
    plan = xp.plan_exit("long", 100.0, COSTS, p, levels=[100.2, 100.9], atr_pct=.002)
    assert (plan.tp_basis, plan.take_profit) == ("MIN_NET", pytest.approx(floor))
    assert plan.expected_net_pct_at_tp == pytest.approx(1.0)
    short = xp.plan_exit("short", 100.0, COSTS, p, levels=[98.0, 97.0, 99.5], atr_pct=.002)
    assert short.take_profit == 98.0 and short.stop_loss > 100


def test_unreachable_tp_skips_the_signal_instead_of_lowering_it():
    one_bar = xp.ExitPolicy(max_holding_bars=1)
    plan = xp.plan_exit("long", 100.0, COSTS, one_bar, atr_pct=.002, bar_ms=60_000)
    assert plan.skipped and plan.skip_reason == xp.TP_BELOW_MIN_NET and plan.take_profit is None
    # a reachable minimum is kept, but an out-of-reach level falls back to it
    wide = xp.ExitPolicy(max_holding_bars=400)
    plan = xp.plan_exit("long", 100.0, COSTS, wide, levels=[150.0], atr_pct=.002, bar_ms=60_000)
    assert not plan.skipped and plan.tp_basis == "MIN_NET"


def test_stop_is_structural_and_outside_the_noise():
    p = xp.DEFAULT_EXIT_POLICY
    stop, basis = xp.structural_stop("long", 100.0, level=99.0, atr_pct=.002, spread_bps=4, policy=p)
    assert basis == "STRUCTURE" and stop == pytest.approx(99.0 - .25 * .2)
    # a level hugging the entry with wide spread: the noise floor wins
    stop, basis = xp.structural_stop("short", 100.0, level=100.01, atr_pct=.0001, spread_bps=20, policy=p)
    assert basis == "NOISE_FLOOR" and stop - 100.0 >= 3 * 20 / 1e4 * 100 - 1e-9


def _bars(n, seed=5, start=100.0, sd=.004):
    rng = random.Random(seed)
    p, out = start, []
    for k in range(n):
        o = p
        p *= math.exp(rng.gauss(0, sd))
        hi, lo = max(o, p) * (1 + abs(rng.gauss(0, sd / 2))), min(o, p) * (1 - abs(rng.gauss(0, sd / 2)))
        out.append({"t": k * 300_000, "open": o, "high": hi, "low": lo, "close": p,
                    "volume": 1 + rng.random() * (5 if rng.random() < .1 else 1), "turnover": 0.0})
    return out


def test_simulate_trade_lifts_tp_after_an_adverse_fill_and_times_out():
    bars = [{"t": 0, "open": 100, "high": 100, "low": 100, "close": 100},
            {"t": 60, "open": 103, "high": 103.5, "low": 102.9, "close": 103},   # gap up before the fill
            {"t": 120, "open": 103, "high": 104.0, "low": 102.9, "close": 103.5},
            {"t": 180, "open": 103.5, "high": 103.6, "low": 103.0, "close": 103.2}]
    pol = ExecutionPolicy(bar_ms=60, fee_rate=.00055, slippage_bps=3, exit_policy=xp.ExitPolicy(max_holding_bars=2))
    t = simulate_trade(Signal(60, "long", "market", None, 99.0, 101.5), bars, pol)
    assert t.metadata["tp_lifted_at_fill"] is True and t.metadata["take_profit"] > 104.0
    assert t.exit_reason == "TIMEOUT" and t.exit_time == 120
    assert xp.classify_exit(t.exit_reason) == "TIMEOUT"
    # without the policy the old mechanics took the 101.5 "TP" at a loss-making size
    old = simulate_trade(Signal(60, "long", "market", None, 99.0, 101.5), bars, ExecutionPolicy(60, .00055, 3))
    assert old.exit_reason == "TP_GAP" and old.net_pnl < 0


def test_invariant_every_tp_trade_nets_at_least_one_percent():
    bars = _bars(6000)
    vol = VolatilityObservatory(window=20, percentile_lookback=252).snapshots(bars, bar_ms=300_000)
    skips = []
    entries = volatility_expansion_entries(bars, vol, bar_ms=300_000, skips=skips)
    pol = ExecutionPolicy(bar_ms=300_000, fee_rate=.00055, slippage_bps=3, exit_policy=xp.DEFAULT_EXIT_POLICY)
    trades = []
    for e in entries:
        fut = [b for b in bars if b["t"] >= e.decision_time]
        if fut:
            trades.append(simulate_trade(e.signal, fut, pol))
    s = xp.exit_summary(trades, skipped=skips)
    assert s["exits"]["TP"] > 5, s
    assert s["tp_invariant_ok"] and s["tp_min_net_pct"] >= 1.0 - 1e-9
    for t in trades:
        if xp.classify_exit(t.exit_reason) == "TP":
            assert t.net_pnl / t.metadata["notional"] >= 0.01 - 1e-12
    assert sum(s["exits"].values()) == len(trades)
    # every emitted signal carries a plan; every refused one a reason
    assert all(e.metadata["exit_policy"] == "MIN_NET" for e in entries)
    assert all(x["reason"] == xp.TP_BELOW_MIN_NET for x in skips)


def test_exit_summary_flags_a_sub_minimum_tp():
    rows = [{"exit_reason": "TP", "net_pnl": .4, "notional": 100}, {"exit_reason": "SL", "net_pnl": -1, "notional": 100},
            {"exit_reason": "BE_STOP", "net_pnl": -.1, "notional": 100}, {"exit_reason": "EOD", "net_pnl": .2,
                                                                         "notional": 100}]
    s = xp.exit_summary(rows)
    assert s["tp_invariant_ok"] is False and s["tp_below_min_net"] == 1
    assert s["exits"] == {"TP": 1, "SL": 1, "BE_STOP": 1, "TIMEOUT": 1, "OTHER": 0}


def test_scale_targets_are_lifted_and_breakeven_is_a_stop():
    bars = [{"t": 0, "open": 100, "high": 100, "low": 100, "close": 100},
            {"t": 60, "open": 99, "high": 100, "low": 98, "close": 99},
            {"t": 120, "open": 101, "high": 102, "low": 100, "close": 101},
            {"t": 180, "open": 101, "high": 101.5, "low": 98.5, "close": 100}]
    s = ScaleSignal(0, "long", ((99, 1.0),), 95, ((99.5, .5), (103, .5)), move_stop_to_entry_after_tp1=True)
    t = simulate_scale_trade(s, bars, ExecutionPolicy(bar_ms=60, fee_rate=.00055, exit_policy=xp.DEFAULT_EXIT_POLICY))
    # 99.5 nets < 1 % on a 99 entry: TP1 is lifted to the minimum (~100.1), hit at t=120
    tp1 = t.exits[0]
    assert tp1.reason == "TP1" and tp1.time == 120
    assert tp1.price == pytest.approx(xp.min_take_profit_price("long", 99, xp.ExitCosts(.00055, .00055)))
    assert t.exits[-1].reason == "BE_STOP" and xp.classify_exit("BE_STOP") != "TP"


def test_legacy_grid_variants_net_at_least_one_percent_at_tp():
    from math_backtest.strategies.builtin.legacy_grid import legacy_variants
    for name, cfg in legacy_variants().items():
        costs = xp.ExitCosts(cfg.taker_fee, cfg.taker_fee)
        for side in ("long", "short"):
            tp = 100 * (1 + cfg.take_profit) if side == "long" else 100 * (1 - cfg.take_profit)
            assert xp.net_fraction_at_exit(side, 100, tp, costs) >= 0.01, name


def test_scalp_costs_delegates_to_the_exit_policy_formula():
    from decimal import Decimal
    from math_backtest import scalp_costs as sc
    for side in (1, -1):
        fee_only = sc.target_price(100, side, .00055, .0002)
        assert fee_only == pytest.approx(xp.min_tp_price(side, 100, xp.ExitCosts(.00055, .0002), .01))
        # spread/slippage on the TP fill and funding move the minimum further out
        full = sc.target_price(100, side, .00055, .0002, exit_adverse_bps=3, funding_bps_per_8h=1,
                               holding_ms=3_600_000)
        assert side * (full - fee_only) > 0
        assert sc.meets_net_target(Decimal("100"), Decimal(str(fee_only)) + side * Decimal("0.001"), side,
                                   Decimal("0.00055"), Decimal("0.0002"), Decimal("0.01"))
        assert not sc.meets_net_target(100, fee_only - side * .001, side, .00055, .0002, .01)
