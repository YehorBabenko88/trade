import itertools
import json
import pytest
from math_research.markov_strategy_context import transition_edge


@pytest.mark.parametrize('values', sorted(set(itertools.permutations([1e308,1e308,-1e308,-1e308]))))
def test_cancellation(values):
    edge, = transition_edge({'pnl': p} for p in values)
    assert edge['net_pnl'] == edge['expectancy'] == 0
    assert edge['hit_rate'] == .5
    json.dumps(edge, allow_nan=False)


@pytest.mark.parametrize('field', ['pnl', 'fees', 'slippage'])
@pytest.mark.parametrize('value', [float('nan'),float('inf'),float('-inf')])
def test_nonfinite(field,value):
    with pytest.raises(ValueError, match='NONFINITE_TRADE_METRIC'):
        transition_edge([{field:value}])


def test_true_overflow():
    with pytest.raises(OverflowError):
        transition_edge([{'pnl':1e308},{'pnl':1e308}])


def test_intermediate_trade_cancellation():
    edge, = transition_edge([{'pnl':1e308,'fees':-1e308,'slippage':1e308}])
    assert edge['net_pnl'] == edge['expectancy'] == 1e308
    json.dumps(edge, allow_nan=False)


def test_ordinary_and_grouping():
    rows=[{'state_from':'A','state_to':'B','setup_type':'S','pnl':4,'fees':1,'slippage':1},
          {'state_from':'A','state_to':'B','setup_type':'S','pnl':-1},
          {'state_from':'B','state_to':'A','setup_type':'S','pnl':5}]
    a,b=transition_edge(rows)
    assert a == {'state_from':'A','state_to':'B','setup_type':'S','trades':2,'net_pnl':1.,'expectancy':.5,'hit_rate':.5}
    assert b['net_pnl']==5 and b['trades']==1
    assert transition_edge([])==[]
    assert transition_edge(reversed(rows))==[a,b]
    json.dumps([a,b],allow_nan=False)
