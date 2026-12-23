"""Quiet minutes (no trades, known from a complete source) cover readiness; bad ones are refused."""
import pytest

from math_backtest.market_store import MarketHistoryError, load_market_history

T0 = 1_767_225_600_000  # 2026-01-01T00:00Z


def doc(rows):
    return {"schema": "math.backtest.market-history.v1", "symbol": "BTCUSDT",
            "start_ms": T0, "end_ms": T0 + 2 * 60_000, "candles_1m": rows,
            "trade_aggregates_1m": [], "derivatives": []}


def candle(i, **kw):
    row = {"open_time": T0 + i * 60_000, "open": "100", "high": "101", "low": "99", "close": "100.5", "volume": "3"}
    row.update(kw)
    return row


def test_quiet_flat_minute_is_loaded_and_flagged():
    quiet = {"open_time": T0 + 60_000, "open": "100.5", "high": "100.5", "low": "100.5", "close": "100.5",
             "volume": "0", "quiet": True}
    store = load_market_history(doc([candle(0), quiet, candle(2)]))
    rows = [c for batch in store.iter_candles("BTCUSDT", "1m") for c in (batch if isinstance(batch, list) else [batch])]
    assert [c.quiet for c in rows] == [False, True, False]


@pytest.mark.parametrize("bad", [
    {"quiet": False},
    {"quiet": "yes"},
    {"quiet": True},  # not flat, volume 3
    {"quiet": True, "open": "100.5", "high": "100.5", "low": "100.5", "close": "100.5", "volume": "0",
     "turnover": "5"},
])
def test_quiet_flag_requires_a_flat_zero_volume_candle(bad):
    with pytest.raises(MarketHistoryError):
        load_market_history(doc([candle(0), candle(1, **bad), candle(2)]))
