"""Preserve the current parser ABI and valid legacy input behavior.
This tests scalar refusal only; it is not exact Decimal or collector cutover.
"""
import pytest
from grid.orderbook import parse_book_levels, analyze_book

@pytest.mark.parametrize('level,snapshot,expected', [
    (['100','2'],True,{100.0:2.0}),
    ([100,2],True,{100.0:2.0}),
    ([100.0,2.0],True,{100.0:2.0}),
    (['100','0'],False,{100.0:0.0}),
    (['100',0],False,{100.0:0.0}),
    (['100',0.0],False,{100.0:0.0}),
],ids=['strings','integers','floats','zero-string-delta','zero-int-delta','zero-float-delta'])
def test_legacy_valid_scalar_forms(level,snapshot,expected):
    assert parse_book_levels([level],snapshot=snapshot)==expected

@pytest.mark.parametrize('levels,snapshot', [
    ([['100','0']],True),
    ([['0','1']],False),
    ([['100','-1']],False),
    ([['100','nan']],False),
    ([['inf','1']],False),
    ([['100','1'],['100.0','2']],True),
    ([[str(i+1),'1'] for i in range(201)],True),
],ids=['zero-snapshot','zero-price','negative-quantity','nonfinite-quantity','nonfinite-price','duplicate-price','frame-cap'])
def test_existing_refusals(levels,snapshot):
    with pytest.raises(ValueError):
        parse_book_levels(levels,snapshot=snapshot)


def test_existing_metrics_contract():
    bids=parse_book_levels([['100','1']],snapshot=True)
    asks=parse_book_levels([['120','2']],snapshot=True)
    result=analyze_book(list(bids.items()),list(asks.items()))
    assert (result['best_bid'],result['best_ask'],result['spread'])==(100.,120.,20.)
    assert (result['bid_depth'],result['ask_depth'],result['imbalance'])==(1.,2.,-1/3)
    assert result['walls']==[]
    assert result['book']=={'bids':[(100.,1.)],'asks':[(120.,2.)]}


@pytest.mark.parametrize('level,snapshot', [
    ([True,'2'],True),
    (['1',True],True),
    (['1',False],False),
],ids=['bool-price','bool-quantity','bool-delta-delete'])
def test_refuses_boolean_before_float(level,snapshot):
    with pytest.raises(ValueError):
        parse_book_levels([level],snapshot=snapshot)
