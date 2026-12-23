from dataclasses import replace

import pytest
from math_backtest.market_store import MemoryMarketStore,Candle
from math_backtest.strategies.base import StrategyDefinition,DataRequirement
from math_backtest.engine.executor import execute_strategy, requirements_ready
from math_paper.research_execution import ResearchExecutionPermit
class Count:
    def run(self,candles,checkpoint=None): return sum(1 for _ in candles)
def definition(): return StrategyDefinition('count','1',(DataRequirement('candles',('1m',)),),Count)
def test_requirements_block_empty_history():
    s=MemoryMarketStore()
    with pytest.raises(RuntimeError): execute_strategy(definition(),s,'BTCUSDT')


def test_aggregates_never_satisfy_raw_execution_requirement():
    from math_backtest.engine.executor import requirements_report
    s=MemoryMarketStore()
    s.add_rows('BTCUSDT','public_trade_aggregates',[{'open_time':0,'trade_count':100}])
    d=StrategyDefinition('raw','1',(DataRequirement('public_trades',('1m',)),),Count)
    assert s.coverage('BTCUSDT','public_trades').count==0
    report=requirements_report(d,s,'BTCUSDT',0,0)
    assert report['ready'] is False
    assert report['requirements'][0]['dataset']=='public_trades'
    with pytest.raises(RuntimeError) as error:execute_strategy(d,s,'BTCUSDT')
    assert error.value.requirements_report['ready'] is False


def test_every_registered_strategy_has_explicit_completeness_report():
    from math_backtest.engine.executor import requirements_report
    from math_backtest.strategies.registry import default_registry
    for d in default_registry().discover():
        report=requirements_report(d,MemoryMarketStore(),'BTCUSDT',0,60000)
        assert report['requirements'] and not report['ready']
        assert all(r['reason']=='MISSING_OR_INCOMPLETE_DATA' for r in report['requirements'])
def test_executor_streams_candles():
    s=MemoryMarketStore()
    s.add_candles([Candle('BTCUSDT','1m',i*60000,1,1,1,1,1) for i in range(3)])
    r=execute_strategy(definition(),s,'BTCUSDT')
    assert r.output==3 and r.strategy_version=='1'

class RichCount:
    def run_context(self,context,checkpoint=None):
        return {
            'candles':sum(1 for _ in context.candles('1m')),
            'mark_rows':context.coverage('mark_price','1m').count,
        }

def test_executor_accepts_ready_rich_requirements_and_context():
    s=MemoryMarketStore()
    s.add_candles([Candle('BTCUSDT','1m',0,100,101,99,100,1,100,True)])
    s.add_rows('BTCUSDT','mark_price',[{'open_time':0,'value':100.0}])
    d=StrategyDefinition('rich','1',(
        DataRequirement('candles',('1m',)),
        DataRequirement('mark_price',('1m',)),
    ),RichCount)
    r=execute_strategy(d,s,'BTCUSDT')
    assert r.output=={'candles':1,'mark_rows':1}

def test_executor_respects_requested_time_range():
    s=MemoryMarketStore()
    s.add_candles([Candle('BTCUSDT','1m',i*60000,1,1,1,1,1) for i in range(5)])
    r=execute_strategy(definition(),s,'BTCUSDT',start_ms=60000,end_ms=180000)
    assert r.output==3


class PublicTradeWindow:
    def run_context(self,context,checkpoint=None):
        return [row['open_time'] for row in context.public_trade_aggregates('1m')]

def test_executor_bounds_public_trade_aggregates_to_requested_time_range():
    s=MemoryMarketStore()
    s.add_rows('BTCUSDT','public_trade_aggregates',[
        {'open_time':0,'buy_volume':1,'sell_volume':0,'turnover':1,'trade_count':1},
        {'open_time':60_000,'buy_volume':1,'sell_volume':0,'turnover':1,'trade_count':1},
        {'open_time':120_000,'buy_volume':1,'sell_volume':0,'turnover':1,'trade_count':1},
        {'open_time':180_000,'buy_volume':1,'sell_volume':0,'turnover':1,'trade_count':1},
    ])
    d=StrategyDefinition('orderflow-window','1',(
        DataRequirement('public_trade_aggregates',('1m',)),
    ),PublicTradeWindow)
    r=execute_strategy(d,s,'BTCUSDT',start_ms=60_000,end_ms=120_000)
    assert r.output==[60_000,120_000]


class CoverageWindow:
    def run_context(self,context,checkpoint=None):
        cov=context.coverage('candles','1m')
        return cov.earliest,cov.latest,cov.count

def test_context_coverage_is_bounded_to_requested_time_range():
    s=MemoryMarketStore()
    s.add_candles([Candle('BTCUSDT','1m',i*60_000,1,1,1,1,1) for i in range(5)])
    d=StrategyDefinition('coverage-window','1',(
        DataRequirement('candles',('1m',)),
    ),CoverageWindow)
    r=execute_strategy(d,s,'BTCUSDT',start_ms=60_000,end_ms=180_000)
    assert r.output==(60_000,180_000,3)

def test_requirements_do_not_use_history_outside_requested_window():
    s=MemoryMarketStore()
    s.add_candles([Candle('BTCUSDT','1m',0,1,1,1,1,1)])
    with pytest.raises(RuntimeError):
        execute_strategy(definition(),s,'BTCUSDT',start_ms=60_000,end_ms=120_000)

def test_requirements_reject_internal_gap_even_when_rows_exist():
    s=MemoryMarketStore()
    s.add_candles([
        Candle('BTCUSDT','1m',60_000,1,1,1,1,1),
        Candle('BTCUSDT','1m',180_000,1,1,1,1,1),
    ])
    with pytest.raises(RuntimeError):
        execute_strategy(definition(),s,'BTCUSDT',start_ms=60_000,end_ms=180_000)


def test_direct_executor_rejects_disabled_strategy_before_reading_history():
    d=replace(definition(),enabled=False)
    with pytest.raises(ValueError,match='disabled strategy'):
        execute_strategy(d,None,'BTCUSDT')


def test_direct_executor_accepts_only_identity_bound_research_permit():
    s=MemoryMarketStore()
    s.add_candles([Candle('BTCUSDT','1m',0,1,1,1,1,1)])
    d=replace(definition(),enabled=False)
    permit=ResearchExecutionPermit.for_strategy(d,reason='offline regression')
    assert execute_strategy(d,s,'BTCUSDT',research_permission=permit).output==1
    with pytest.raises(ValueError,match='disabled strategy'):
        execute_strategy(replace(d,version='2'),s,'BTCUSDT',research_permission=permit)


@pytest.mark.parametrize('timeframe',['bogus','01m','0m','-1m'])
def test_required_timeframe_never_defaults_to_minute(timeframe):
    s=MemoryMarketStore()
    s.add_rows('BTCUSDT','mark_price',[{'open_time':0,'value':1}],timeframe=timeframe)
    d=StrategyDefinition('invalid-window','1',(
        DataRequirement('mark_price',(timeframe,)),
    ),RichCount)
    assert not requirements_ready(d,s,'BTCUSDT')
    with pytest.raises(RuntimeError,match='requirements are not ready'):
        execute_strategy(d,s,'BTCUSDT')


def test_requirements_report_lists_expected_count_and_missing_minutes():
    from math_backtest.engine.executor import requirements_report, MISSING_TIMES_LIMIT
    s=MemoryMarketStore()
    present=[m for m in range(1,10) if m not in (4,5)]
    s.add_candles([Candle('BTCUSDT','1m',m*60_000,1,1,1,1,1) for m in present])
    row=requirements_report(definition(),s,'BTCUSDT',0,10*60_000)['requirements'][0]
    assert (row['ready'],row['reason'],row['expected'],row['count']) == (False,'MISSING_OR_INCOMPLETE_DATA',11,7)
    # leading minute, the internal gap and the trailing minute
    assert row['missing']==[0,4*60_000,5*60_000,10*60_000]
    assert (row['missing_count'],row['missing_truncated'],row['detail'])==(4,False,'GAPS')
    # complete window: verdict unchanged, nothing missing
    full=MemoryMarketStore()
    full.add_candles([Candle('BTCUSDT','1m',m*60_000,1,1,1,1,1) for m in range(11)])
    report=requirements_report(definition(),full,'BTCUSDT',0,10*60_000)
    assert report['ready'] is True
    row=report['requirements'][0]
    assert (row['expected'],row['count'],row['missing'],row['missing_count'],row['detail'])==(11,11,[],0,None)
    # empty history over a long window: the list is capped, the count is exact
    row=requirements_report(definition(),MemoryMarketStore(),'BTCUSDT',0,999*60_000)['requirements'][0]
    assert (row['expected'],row['count'],row['missing_count'],row['missing_truncated'])==(1000,0,1000,True)
    assert row['missing']==[m*60_000 for m in range(MISSING_TIMES_LIMIT)]
    # only the trailing minute absent
    tail=MemoryMarketStore()
    tail.add_candles([Candle('BTCUSDT','1m',m*60_000,1,1,1,1,1) for m in range(10)])
    row=requirements_report(definition(),tail,'BTCUSDT',0,10*60_000)['requirements'][0]
    assert (row['ready'],row['missing'],row['detail'])==(False,[10*60_000],'INCOMPLETE_WINDOW')
