"""Regressions found by the strategy survey (docs/STRATEGY-RESULTS.md)."""
from types import SimpleNamespace

from math_backtest.research import experiment_protocol as ep
from math_backtest.research.execution import ExecutionPolicy, Signal
from math_backtest.research.pattern_evaluation import evaluate_entry_signals
from math_backtest.research.scalp_entries import ScalpEntry
from math_backtest.market_store import MemoryMarketStore, Candle
from math_backtest.research.scientific_bootstrap import build_symbol_science

H8 = 8 * 3_600_000


def test_funding_record_stamped_after_the_boundary_belongs_to_that_settlement():
    # Binance publishes calc_time a few ms after the settlement boundary.
    s = 1_000 * H8
    d = SimpleNamespace(funding=[(s - H8 + 3, 0.0001), (s + 3, 0.0009)])
    assert ep._funding_rate(d, s) == 0.0009
    # an exactly stamped record still works, and a later settlement is not used early
    assert ep._funding_rate(SimpleNamespace(funding=[(s, 0.0002), (s + H8, 0.0005)]), s) == 0.0002
    assert ep._funding_rate(SimpleNamespace(funding=[(s + H8 + 5, 0.0005)]), s) is None


def _flat_bars(n, step=60_000):
    return [{"t": i * step, "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0} for i in range(n)]


def test_pattern_evaluation_does_not_count_overlapping_positions():
    # A signal every bar; each trade can only exit at TP/SL far away, i.e. at the
    # end of the fold. Without an overlap rule every bar became a separate trade.
    bars = _flat_bars(100)
    sigs = [ScalpEntry("X", t * 60_000, "long", 100.0, Signal(t * 60_000, "long", "market", None, 90.0, 110.0), {})
            for t in range(1, 99)]
    r = evaluate_entry_signals("X", sigs, bars, policy=ExecutionPolicy(60_000, fee_rate=0.0), folds=1,
                               min_samples=1)
    assert r.trades == 1


def test_pattern_evaluation_allows_a_new_trade_after_the_exit_bar():
    bars = _flat_bars(10)
    bars[3] = dict(bars[3], high=111.0)   # TP hit inside bar 3
    sigs = [ScalpEntry("X", t, "long", 100.0, Signal(t, "long", "market", None, 90.0, 110.0), {})
            for t in (60_000, 3 * 60_000, 4 * 60_000)]
    r = evaluate_entry_signals("X", sigs, bars, policy=ExecutionPolicy(60_000, fee_rate=0.0), folds=1,
                               min_samples=1)
    # first trade exits in bar 3; the signal at bar 3's open overlaps it, the one at 4 does not
    assert r.trades == 2


def test_bootstrap_poc_proxy_is_known_only_after_the_last_bar_closes():
    store = MemoryMarketStore()
    store.add_candles([Candle("BTCUSDT", "1m", i * 60_000, 100.0 + i % 3, 101.0 + i % 3, 99.0 + i % 3,
                              100.5 + i % 3, 1.0 + i) for i in range(60)])
    out = build_symbol_science(store, "BTCUSDT")
    assert out["summary"]["latest_poc_proxy"]["known_at"] == 59 * 60_000 + 60_000
