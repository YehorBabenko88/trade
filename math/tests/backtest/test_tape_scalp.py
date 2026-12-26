from types import SimpleNamespace

import pytest

from math_backtest.scalp_costs import target_price
from math_backtest.tape_scalp import Flow, Scalper
from math_backtest.volatility_harvest import close


def quote(bid, ask):
    return SimpleNamespace(best=[bid, ask], books=[{bid: 10}, {ask: 1}])


def test_tape_cannot_see_same_millisecond_or_future_and_requires_acceleration():
    ticks = [(i * 1000, 1) for i in range(26)]
    ticks += [(29_900 + i, 1) for i in range(30)] + [(30_000, -1000)]
    flow = Flow(ticks)
    flow.advance(30_000)
    assert flow.direction(30_000) == 1
    flow.advance(30_001)
    assert flow.direction(30_001) == -1


def test_break_and_retest_confirm_with_costed_target_and_delayed_entry():
    flow = SimpleNamespace(advance=lambda now: None, direction=lambda now: 1)
    engine = Scalper([(0, "1h", "HIGH", 100), (0, "4h", "HIGH", 103)], flow)
    engine.quote_at(1, quote(99.9, 99.91))
    engine.quote_at(251, quote(100.1, 100.11))
    assert "BREAK" in engine.pending and not engine.positions
    engine.quote_at(501, quote(100.02, 100.03))
    assert engine.positions["BREAK"][0]["entry_time"] == 501
    engine.quote_at(751, quote(100.09, 100.1))
    assert "RETEST" in engine.pending
    engine.quote_at(1001, quote(100.1, 100.11))
    engine.quote_at(1251, quote(103.01, 103.02))
    assert {t["variant"] for t in engine.closed} == {"BREAK", "RETEST"}
    assert all(t["exit_reason"] == "TP" and t["exit_price"] == 103 and
               t["net_pnl"] / t["notional"] >= .01 for t in engine.closed)


def test_target_counts_slippage_and_funding():
    flow = SimpleNamespace(advance=lambda now: None, direction=lambda now: 1)
    entry = 100.11 * 1.0002
    fees_only = target_price(entry, 1, .00055, .0002)
    engine = Scalper([(0, "1h", "HIGH", 100), (0, "4h", "HIGH", fees_only + .001)], flow)
    engine.quote_at(1, quote(99.9, 99.91))
    engine.quote_at(251, quote(100.1, 100.11))
    assert not engine.pending
    held = {"direction": "LONG", "entry_time": 8 * 3_600_000 - 1, "entry_price": 100., "notional": 100.}
    assert close(held, 8 * 3_600_000, 100., "TIME", False, funding_bps=1)["fees"] == pytest.approx(.02 + .055 + .01)


def test_bounce_requires_confirming_tape_and_gap_cancels_pending_entry():
    flow = SimpleNamespace(advance=lambda now: None, direction=lambda now: 1)
    engine = Scalper([(0, "1h", "LOW", 100), (0, "4h", "HIGH", 103)], flow)
    engine.quote_at(1, quote(100.15, 100.16))
    engine.quote_at(251, quote(100.01, 100.02))
    engine.quote_at(501, quote(100.1, 100.11))
    assert "BOUNCE" in engine.pending
    engine.book_gap()
    engine.quote_at(751, quote(100.1, 100.11))
    assert not engine.pending and not engine.positions
