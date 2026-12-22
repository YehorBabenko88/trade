"""Grid market_data.history_planning: donor tests plus negative controls.

Donor tests ported verbatim from strattester claude/f2-deps-strattester-20261125
(tests/market_data/test_history_planning_metadata.py and
tests/marketdata/test_history_plan.py). Planning delegates grid alignment to
the Math public API market_math.history_window_ms. When the installed Math
package is not importable in this environment, the fixture provides a contract
double that mirrors Math's published history_window_ms (math repo
python/market_math.py); set GRID_REQUIRE_REAL_MATH=1 to forbid the double.
"""
import importlib
import os
import sys
import types
import pytest


def _contract_double():
    def history_window_ms(start_ms,end_ms,*,cadence_minutes):
        maximum=253402300799999
        if type(start_ms) is not int or type(end_ms) is not int or not 0<=start_ms<=maximum or not 0<=end_ms<=maximum:
            raise ValueError('HISTORY_WINDOW_UTC_MS_DOMAIN')
        if type(cadence_minutes) is not int or not 1<=cadence_minutes<=2**53-1:
            raise ValueError('HISTORY_WINDOW_CADENCE_DOMAIN')
        if end_ms<start_ms:return None
        step=cadence_minutes*60000
        first=((start_ms+step-1)//step)*step
        last=(end_ms//step)*step
        return (first,last) if first<=last else None
    mod=types.ModuleType('market_math');mod.history_window_ms=history_window_ms
    return mod


@pytest.fixture(autouse=True)
def math_window_api(monkeypatch):
    try:
        real=importlib.import_module('market_math')
        has=hasattr(real,'history_window_ms')
    except ImportError:
        has=False
    if not has:
        if os.environ.get('GRID_REQUIRE_REAL_MATH')=='1':pytest.fail('real market_math.history_window_ms required')
        monkeypatch.setitem(sys.modules,'market_math',_contract_double())
    yield


# ---- donor: tests/market_data/test_history_planning_metadata.py ----
from dataclasses import FrozenInstanceError
import pytest

def module():
 from market_data import history_planning
 return history_planning

def test_metadata_is_closed_detached_immutable_and_not_source_authority():
 m=module();raw=dict(symbol='BTCUSDT',launchTime='60000',fundingInterval='480',supportsFunding=True)
 item=m.declare_history_instrument(raw);raw['launchTime']='900000'
 assert item.launch_ms==60000 and item.funding_interval_minutes==480
 assert item.schema=='market_data.history-instrument-declaration.v1'
 assert item.source_authenticity=='NOT_EVALUATED'
 with pytest.raises(FrozenInstanceError):item.launch_ms=1

@pytest.mark.parametrize('changes',[{'symbol':True},{'symbol':'xusdt'},{'launchTime':True},{'launchTime':1.0},{'launchTime':'01'},{'launchTime':-1},{'launchTime':'253402300800000'},{'fundingInterval':False},{'fundingInterval':'0'},{'fundingInterval':'1.5'},{'fundingInterval':'9007199254740992'},{'supportsFunding':1},{'supportsOpenInterest':'false'},{'deliveryTime':True},{'deliveryTime':'600000','delistTime':'900000'},{'password':'synthetic'}])
def test_invalid_metadata_refuses_before_planning(changes):
 raw=dict(symbol='BTCUSDT',launchTime='0');raw.update(changes)
 with pytest.raises(ValueError):module().declare_history_instrument(raw)

def test_top_level_cardinality_refuses_without_large_copy():
 with pytest.raises(ValueError):module().declare_history_instrument({str(i):None for i in range(10000)})

def test_unknown_funding_cadence_is_unplanned_not_an_invented_480_minutes():
 m=module();item=m.declare_history_instrument(dict(symbol='BTCUSDT',launchTime='0',supportsFunding=True))
 plan=m.plan_history_requests(item,end_ms=1000000)
 assert 'funding' not in {r.dataset for r in plan.requests}
 assert ('funding','CADENCE_UNKNOWN') in plan.unplanned
 assert plan.coverage=='UNKNOWN' and plan.readiness=='NOT_EVALUATED'
 assert plan.source_authenticity=='NOT_EVALUATED' and plan.point_in_time_availability=='UNKNOWN'

def test_zero_delivery_uses_explicit_delist_and_no_finality_is_claimed():
 m=module();item=m.declare_history_instrument(dict(symbol='BTCUSDT',launchTime='0',deliveryTime='0',delistTime='600000'))
 plan=m.plan_history_requests(item,end_ms=900000)
 assert all(r.end_ms<=600000 for r in plan.requests)
 assert plan.requested_end_ms==900000 and plan.effective_end_ms==600000
 assert plan.instrument is item and 'delistTime' in item.declared_fields
 assert all(r.coverage=='UNKNOWN' and r.readiness=='NOT_EVALUATED' for r in plan.requests)
 assert plan.execution_authority is False and plan.trading_authorized is False

def test_multiday_cadence_is_not_silently_capped_at_1440():
 m=module();item=m.declare_history_instrument(dict(symbol='BTCUSDT',launchTime='0',fundingInterval='2880',supportsFunding=True))
 plan=m.plan_history_requests(item,end_ms=172800000)
 funding=next(r for r in plan.requests if r.dataset=='funding')
 assert (funding.start_ms,funding.end_ms,funding.timeframe)==(0,172800000,'2880m')


def test_direct_typed_declaration_rejects_string_cadence_and_boolean_clock():
 m=module()
 for changes in ({'funding_interval_minutes':'480'},{'launch_ms':True}):
  with pytest.raises(ValueError):m.HistoryInstrumentDeclaration('BTCUSDT',**changes)

def test_maximum_numeric_cadence_budget_is_explicit_not_provider_support():
 m=module();item=m.declare_history_instrument(dict(symbol='BTCUSDT',launchTime='0',fundingInterval='9007199254740991',supportsFunding=True))
 plan=m.plan_history_requests(item,end_ms=1)
 request=next(r for r in plan.requests if r.dataset=='funding')
 assert request.start_ms==request.end_ms==0 and plan.coverage=='UNKNOWN'

def test_math_delegation_preserves_hostile_caller_decimal_context():
 from decimal import localcontext
 m=module();item=m.declare_history_instrument(dict(symbol='BTCUSDT',launchTime='61000',fundingInterval='8',deliveryTime='899999'))
 with localcontext() as ctx:
  ctx.prec=2
  for signal in ctx.traps:ctx.traps[signal]=True
  before=dict(ctx.flags);plan=m.plan_history_requests(item,end_ms=999999)
  assert next(r for r in plan.requests if r.dataset=='funding').start_ms==480000
  assert dict(ctx.flags)==before


# ---- donor: tests/marketdata/test_history_plan.py ----
def test_instrument_history_plan_starts_at_launch_and_uses_dataset_cadence():
    from market_data.history_planning import declare_history_instrument,plan_history_requests  # moved into test (Grid adaptation)
    inst={'symbol':'BTCUSDT','launchTime':'1','fundingInterval':'480'}
    reqs={r.dataset:r for r in plan_history_requests(declare_history_instrument(inst),end_ms=1_000_000).requests}
    assert reqs['candles'].start_ms==60_000 and reqs['candles'].timeframe=='1m'
    assert reqs['mark_price'].timeframe=='1m'
    assert reqs['open_interest'].timeframe=='5m'
    assert 'funding' not in reqs  # requested horizon contains no complete 480m funding bucket
    assert reqs['long_short_ratio'].timeframe=='5m'


# ---- negative controls (Grid) ----
def test_missing_math_capability_refuses_instead_of_guessing(monkeypatch):
    from market_data import history_planning as m
    monkeypatch.setitem(sys.modules,'market_math',None)
    item=m.declare_history_instrument(dict(symbol='BTCUSDT',launchTime='0'))
    with pytest.raises(RuntimeError,match='MATH_HISTORY_WINDOW_CAPABILITY_REQUIRED'):
        m.plan_history_requests(item,end_ms=600000)


def test_malformed_math_window_result_is_refused(monkeypatch):
    from market_data import history_planning as m
    bad=types.ModuleType('market_math');bad.history_window_ms=lambda *a,**k:[0,60000]
    monkeypatch.setitem(sys.modules,'market_math',bad)
    item=m.declare_history_instrument(dict(symbol='BTCUSDT',launchTime='0'))
    with pytest.raises(RuntimeError,match='MATH_HISTORY_WINDOW_RESULT_INVALID'):
        m.plan_history_requests(item,end_ms=600000)


def test_explicit_unsupported_datasets_are_not_requested_and_untyped_plan_input_refused():
    from market_data import history_planning as m
    item=m.declare_history_instrument(dict(symbol='ETHUSDT',launchTime='0',supportsOpenInterest=False,supportsLongShortRatio=False,supportsFunding=False,fundingInterval='480'))
    assert m.declared_dataset_requests(item)==frozenset({'candles','mark_price','index_price','premium_index'})
    with pytest.raises(ValueError):m.declared_dataset_requests(dict(symbol='ETHUSDT'))
    with pytest.raises(ValueError):m.HistoryRequest('ETHUSDT','candles','1m',600000,0)
    with pytest.raises(ValueError):m.HistoryRequest('ETHUSDT','orderbook','1m',0,0)
