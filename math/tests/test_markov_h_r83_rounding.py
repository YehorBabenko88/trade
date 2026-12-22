"""Pin H's binary64-input, once-rounded edge semantics (not legacy sequential rounding)."""
import itertools

import pytest
from math_research.markov_strategy_context import transition_edge


def test_cost_subtraction_rounds_once():
    edge, = transition_edge([{'pnl': 1e16, 'fees': 1, 'slippage': 1}])
    assert edge['net_pnl'] == edge['expectancy'] == 9999999999999998.0
    assert edge['hit_rate'] == 1.0


@pytest.mark.parametrize('values', list(itertools.permutations([1e16, -1, -1e16])))
def test_bucket_cancellation_rounds_once(values):
    edge, = transition_edge({'pnl': p} for p in values)
    assert edge['net_pnl'] == -1.0
    assert edge['expectancy'] == -1.0 / 3.0
    assert edge['hit_rate'] == 1.0 / 3.0


def test_no_per_trade_rounding_before_bucket():
    edge, = transition_edge([{'pnl': 1e16, 'fees': 1}, {'pnl': -1e16}])
    assert edge['net_pnl'] == -1.0
    assert edge['expectancy'] == -0.5
    assert edge['hit_rate'] == 0.5


def test_ordinary_control():
    edge, = transition_edge([{'pnl': 10, 'fees': 2, 'slippage': 1}])
    assert edge['net_pnl'] == edge['expectancy'] == 7.0
    assert edge['hit_rate'] == 1.0
