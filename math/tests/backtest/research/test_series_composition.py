import copy,importlib.util,json,math
import pytest

def history(symbol='BTCUSDT',n=480):
    price=100;rows=[]
    for i in range(n):
        opened=price;price*=math.exp(.001*math.sin(i/6)+.0001)
        rows.append(dict(open_time=i*60000,open=str(opened),high=str(max(opened,price)*1.001),
                         low=str(min(opened,price)*.999),close=str(price),volume='1'))
    return dict(schema='math.backtest.market-history.v1',symbol=symbol,start_ms=0,end_ms=(n-1)*60000,
                candles_1m=rows,trade_aggregates_1m=[],derivatives=[])

def compose(request):
    assert importlib.util.find_spec('math_backtest.research.series_composition') is not None,'missing composition engine'
    from math_backtest.research.series_composition import compose as run
    return run(request)

def request(*histories,**params):
    return {'schema':'math.series.composition.v1','histories':list(histories) or [history()],
            'parameters':{'timeframes':['1m'],**params}}

def test_composition_has_traceable_layers_and_separate_selection_and_test():
    result=compose(request())
    assert result['execution_authority'] is False and result['qualified'] is False
    run=result['runs'][0]
    assert run['training']['end_ms']<run['validation']['start_ms']<run['test']['start_ms']
    nodes={n['id']:n for n in run['graph']}
    assert any(n['depth']>=2 for n in nodes.values())
    assert any(n['family']=='algebraic_geometry' for n in nodes.values())
    assert all(p in nodes for n in nodes.values() for p in n['inputs'])
    assert run['fitted_hypotheses']>=4 and run['tested_hypotheses']==1 and run['selection_basis']=='VALIDATION_ONLY'
    assert run['corrected_p_value']>=run['p_value']
    assert run['dependence_screen']['method']=='CONTIGUOUS_BLOCK_BOOTSTRAP'
    json.dumps(result,allow_nan=False)

def test_future_prices_cannot_change_an_asof_research_run():
    first=history();second=copy.deepcopy(first)
    for r in second['candles_1m'][360:]:
        for field in ('open','high','low','close'):r[field]=str(float(r[field])*10)
    a=request(first);a['as_of_ms']=360*60000
    b=request(second);b['as_of_ms']=360*60000
    assert compose(a)==compose(b)

def test_flat_prices_do_not_manufacture_predictive_evidence():
    h=history()
    for row in h['candles_1m']:
        for field in ('open','high','low','close'):row[field]='100'
    result=compose(request(h))
    assert all(r['status']=='NO_PREDICTIVE_EVIDENCE' for r in result['runs'])

def test_multiple_series_and_timeframes_are_bounded_and_aligned():
    result=compose(request(history(),history('ETHUSDT'),timeframes=['1m','5m']))
    assert len(result['runs'])==4
    assert len({r['graph'][0]['id'] for r in result['runs']})==4
    assert all(r['symbol'] in ('BTCUSDT','ETHUSDT') for r in result['runs'])
    assert any('cross_series' in n['family'] for r in result['runs'] for n in r['graph'])

def test_missing_minutes_are_explicit_and_never_compressed():
    h=history();h['candles_1m'].pop(240)
    result=compose(request(h))
    assert result['runs'][0]['excluded_gap_windows']>0

def test_unknown_methods_and_oversized_experiments_are_refused():
    with pytest.raises(ValueError):compose(request(methods=['run_python_code']))
    with pytest.raises(ValueError):compose(request(window=999999))

def test_hourly_research_has_enough_history_for_a_real_oos_partition():
    result=compose(request(history(n=10080),timeframes=['1h']))
    assert result['runs'][0]['status']!='INSUFFICIENT_DATA'
    assert result['runs'][0]['test']['samples']>=24

def test_long_source_does_not_expand_expensive_feature_evaluation(monkeypatch):
    from math_backtest.research import series_composition as engine
    original=engine._features;calls=[]
    def counted(*args):
        calls.append(1)
        return original(*args)
    monkeypatch.setattr(engine,'_features',counted)
    result=compose(request(history(n=10080)))
    assert len(calls)<=513
    assert result['runs'][0]['available_bars']==10080
    assert result['runs'][0]['samples']<=512
