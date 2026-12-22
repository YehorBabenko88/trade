from math_backtest.market_store import MemoryMarketStore
from math_backtest.strategies.base import StrategyDefinition, DataRequirement


class NeedsMark:
    def run_context(self, context, checkpoint=None):
        return (context.coverage('candles', '1m').count, context.coverage('mark_price', '1m').count,
                sum(1 for _ in context.candles('1m')))


def definition():
    return StrategyDefinition('needs-mark', '1', (
        DataRequirement('candles', ('1m',)),
        DataRequirement('mark_price', ('1m',)),
    ), NeedsMark)


def test_memory_store_rolls_up_and_flags_partial_buckets():
    from math_backtest.market_store import Candle
    s = MemoryMarketStore().add_candles(
        Candle('X', '1m', t * 60_000, 1 + t, 2 + t, 0.5 + t, 1.5 + t, 1, 1) for t in range(7))
    five = list(s.iter_candles('X', '5m'))
    assert [(c.open_time, c.open, c.high, c.low, c.close, c.volume) for c in five] == [(0, 1, 6, 0.5, 5.5, 5)]
    assert s.coverage('X', 'candles', '5m', step_ms=300_000).count == 1
