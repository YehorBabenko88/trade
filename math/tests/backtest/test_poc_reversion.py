import pytest

from math_backtest.journal import STEP_SCHEMA
from math_backtest.poc_reversion import Levels, run_step
from math_backtest.scalp_costs import eligible_target, target_price

M = 60_000


def bar(i, o, h, low, c, poc, delta=0):
    return [i * M, o, h, low, c, "bar", poc, 100, delta]


def run(rows, state=None):
    return run_step({"schema": STEP_SCHEMA, "symbol": "BTCUSDT", "candles": rows, "state": state})


def test_closed_poc_is_a_target_with_real_costs_and_no_same_minute_tp():
    rows = [bar(1, 103, 103.1, 100, 100, 103, 50),
            bar(2, 100, 100.4, 99.9, 100.1, 100),
            bar(3, 100.1, 103.1, 100, 102.5, 103)]
    result = run(rows)
    assert {t["variant"] for t in result["closed"]} == {"ALL", "FLOW"}
    for t in result["closed"]:
        assert t["entry_time"] == 2 * M and t["exit_time"] == 3 * M
        assert t["exit_reason"] == "TP" and t["exit_price"] == 103
        assert t["net_pnl"] / t["notional"] >= .01
    before = run(rows[:2])
    after = run(rows[2:], before["state"])
    assert after["closed"] == result["closed"]
    assert after["state"] == result["state"]


def test_gap_invalidates_levels_and_prohibits_a_new_entry():
    rows = [bar(1, 103, 103.1, 100, 100, 103, 50),
            [2 * M, "", "", "", "", "missing", "", "", ""],
            bar(3, 100, 100.2, 99.95, 100, 100)]
    result = run(rows)
    assert result["missing"] == 1
    assert result["closed"] == result["open"] == []


def test_target_counts_slippage_and_funding():
    entry = 100 * 1.0002
    near = target_price(entry, 1, .00055, .0002) + .001                # enough for the fees alone
    assert Levels([(M, near)]).target(entry, 1) is None
    full = target_price(entry, 1, .00055, .0002, exit_adverse_bps=2, funding_bps_per_8h=1, holding_ms=30 * M)
    assert Levels([(M, full)]).target(entry, 1) == full


def test_minimum_net_target_formula_long_and_short():
    for side in (-1, 1):
        exit_price = target_price(100, side, .00055, .0002)
        ratio = exit_price / 100
        assert side * (ratio - 1) - .00055 - .0002 * ratio == pytest.approx(.01)
        assert not eligible_target(100, exit_price - side * .01, side, .00055, .0002)
