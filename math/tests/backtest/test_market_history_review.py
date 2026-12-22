"""Independent review regressions for the versioned history input boundary."""
import copy
import pytest
from math_backtest.market_store import MARKET_HISTORY_SCHEMA,MemoryMarketStore,load_market_history,MarketHistoryError

def document():
    return {'schema':MARKET_HISTORY_SCHEMA,'symbol':'X','start_ms':0,'end_ms':60000,
            'candles_1m':[{'open_time':0,'open':'1','high':'2','low':'1','close':'2','volume':'1'}]}

def test_rejected_late_section_leaves_caller_store_unchanged():
    store=MemoryMarketStore();history=document()
    history['derivatives']=[{'open_time':0,'mark_price':'NaN'}]
    before=copy.deepcopy(store.__dict__)
    with pytest.raises(MarketHistoryError):load_market_history(history,store)
    assert store.__dict__==before

@pytest.mark.parametrize('section,extra', [('candles_1m',{'complete':False}),('candles_1m',{'unrecognized':1}),('trade_aggregates_1m',{'unrecognized':1})])
def test_unknown_row_fields_cannot_silently_change_semantics(section,extra):
    history=document()
    if section=='trade_aggregates_1m':history[section]=[{'open_time':0,'buy_volume':1,'sell_volume':0,'trade_count':1}]
    history[section][0].update(extra)
    with pytest.raises(MarketHistoryError,match='UNKNOWN_FIELD'):load_market_history(history)

@pytest.mark.parametrize('start,end',[(True,60000),(0,60000.0),(-1,60000)])
def test_requested_narrowing_window_has_strict_integer_clocks(start,end):
    with pytest.raises(MarketHistoryError):load_market_history(document(),start_ms=start,end_ms=end)

def test_unrepresentable_integer_is_a_typed_numeric_refusal():
    history=document();history['candles_1m'][0]['open']=10**1000
    with pytest.raises(MarketHistoryError):load_market_history(history)
