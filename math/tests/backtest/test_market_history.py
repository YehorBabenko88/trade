"""math.backtest.market-history.v1 input boundary (replaces Grid's ``load_from_grid``).

The first two tests are the Grid ``tests/backtest/research/test_runner.py``
tests ``test_runner_loads_window_from_grid_and_runs`` and
``test_runner_starts_at_instrument_launch_and_rejects_empty_window`` with the
fake Grid database replaced by the same rows as a versioned document; the
expected strategy outputs are unchanged.
"""
import asyncio
import json
import math

import pytest

from math_backtest.market_store import (MARKET_HISTORY_SCHEMA, MarketHistoryError,
                                        load_market_history)
from math_backtest.research.runner import ResearchRunner
from math_backtest.strategies.base import DataRequirement, StrategyDefinition

MINUTES = [0, 60_000, 120_000]


class NeedsMark:
    def run_context(self, context, checkpoint=None):
        return (context.coverage('candles', '1m').count, context.coverage('mark_price', '1m').count,
                sum(1 for _ in context.candles('1m')))


def definition():
    return StrategyDefinition('needs-mark', '1', (
        DataRequirement('candles', ('1m',)),
        DataRequirement('mark_price', ('1m',)),
    ), NeedsMark)


def history(**overrides):
    doc = {
        'schema': MARKET_HISTORY_SCHEMA, 'symbol': 'BTCUSDT', 'start_ms': 0, 'end_ms': 120_000,
        'candles_1m': [dict(open_time=t, open=100, high=101, low=99, close=100, volume=1, turnover=100)
                       for t in MINUTES],
        'trade_aggregates_1m': [dict(open_time=0, buy_volume=2, sell_volume=1, trade_count=3)],
        'derivatives': [dict(open_time=t, open_interest=None, funding_rate=None, mark_price=100,
                             index_price=None) for t in MINUTES],
    }
    doc.update(overrides)
    return doc


def loader(doc, seen=None):
    async def load(symbol, start, end):
        if seen is not None:
            seen.append((symbol, start, end))
        assert symbol == doc['symbol']
        return load_market_history(doc, start_ms=start, end_ms=end)
    return load


def test_runner_loads_window_from_history_records_and_runs():
    result = asyncio.run(ResearchRunner(load=loader(history())).run(
        definition(), {'symbol': 'BTCUSDT', 'launchTime': '0'}, start_ms=0, end_ms=60_000))
    assert result.output == (2, 2, 2)


def test_runner_starts_at_instrument_launch_and_rejects_empty_window():
    seen = []
    runner = ResearchRunner(load=loader(history(), seen))
    result = asyncio.run(runner.run(definition(), {'symbol': 'BTCUSDT', 'launchTime': '60001'},
                                    start_ms=0, end_ms=120_000))
    assert seen == [('BTCUSDT', 60_000, 120_000)] and result.output == (2, 2, 2)
    with pytest.raises(ValueError):
        asyncio.run(runner.run(definition(), {'symbol': 'BTCUSDT', 'launchTime': '0'}, start_ms=5, end_ms=1))


def test_runner_requires_a_loader():
    with pytest.raises(ValueError):
        ResearchRunner(load=None)


def test_conversion_matches_grid_loader_semantics():
    doc = history(derivatives=[
        dict(open_time=0, open_interest='12.5', funding_rate='0.0001', mark_price='100.5',
             index_price='100.4', premium_index='0.0002', long_short_buy_ratio='0.6',
             long_short_sell_ratio='0.4'),
        dict(open_time=60_000, long_short_buy_ratio=0.7, long_short_sell_ratio=None),
    ], candles_1m=[dict(open_time=0, open='1', high='2', low='0.5', close='1.5', volume='3', turnover=None)])
    store = load_market_history(json.loads(json.dumps(doc)))
    candle = next(store.iter_candles('BTCUSDT', '1m'))
    assert (candle.open, candle.high, candle.low, candle.close, candle.volume, candle.turnover) == (1, 2, .5, 1.5, 3, None)
    agg = list(store.iter_public_trade_aggregates('BTCUSDT'))
    assert agg[0]['delta'] == 1 and agg[0]['trade_count'] == 3 and agg[0]['vwap'] is None
    assert [r['value'] for r in store.iter_rows('BTCUSDT', 'funding')] == [0.0001]
    assert [r['value'] for r in store.iter_rows('BTCUSDT', 'premium_index')] == [0.0002]
    ls = list(store.iter_rows('BTCUSDT', 'long_short_ratio'))
    assert math.isclose(ls[0]['long_short_ratio'], 1.5) and ls[1]['sell_ratio'] == 0 and ls[1]['long_short_ratio'] is None


@pytest.mark.parametrize('change,code', [
    (dict(schema='grid.market.v1'), 'UNSUPPORTED_SCHEMA'),
    (dict(extra=1), 'UNKNOWN_FIELD'),
    (dict(symbol=''), 'INVALID_SYMBOL'),
    (dict(start_ms=10, end_ms=5), 'INVALID_WINDOW'),
    (dict(end_ms=60_000), 'ROW_OUTSIDE_WINDOW'),
    (dict(candles_1m=[dict(open_time=30_000, open=1, high=1, low=1, close=1, volume=1)]), 'OFF_GRID_OPEN_TIME'),
    (dict(candles_1m=[dict(open_time=0, open=1, high=1, low=1, close=1, volume=1)] * 2), 'DUPLICATE_OPEN_TIME'),
    (dict(candles_1m=[dict(open_time=0, open='nan', high=1, low=1, close=1, volume=1)]), 'NONFINITE_NUMBER'),
    (dict(candles_1m=[dict(open_time=0, open=True, high=1, low=1, close=1, volume=1)]), 'INVALID_NUMBER'),
    (dict(trade_aggregates_1m=[dict(open_time=0, buy_volume=1, sell_volume=1, trade_count=1.5)]), 'INVALID_NUMBER'),
    (dict(derivatives=[dict(open_time=0, extra={})]), 'UNKNOWN_FIELD'),
])
def test_invalid_documents_fail_closed(change, code):
    with pytest.raises(MarketHistoryError) as err:
        load_market_history(history(**change))
    assert err.value.code == code
