"""Research methods must not import future context or contaminate one another."""
import asyncio
import math
import pytest
from grid.scientific_discovery import ScientificDiscoveryEngine,DEFAULT_FEATURES
from grid.scientific_geometry import ScientificGeometryEngine


def features():return {n:(i+1)/100 for i,n in enumerate(DEFAULT_FEATURES)}


@pytest.mark.parametrize('bad',[float('nan'),float('inf'),float('-inf'),True])
def test_invalid_coordinate_never_trains_shared_geometry(bad):
    engine=ScientificGeometryEngine(DEFAULT_FEATURES)
    row=features();row['return_1m']=bad
    assert engine.ingest('BTC',2000,row) is None
    point=engine.ingest('BTC',1000,features())
    assert engine.scalers['BTC'].n==1
    assert all(math.isfinite(x) for x in point.vector+point.projection3d)


def test_rejected_quality_does_not_consume_the_scientific_cursor():
    engine=ScientificDiscoveryEngine()
    assert not engine.ingest_feature_row('BTC',2000,features(),quality='DEGRADED')['accepted']
    assert engine.ingest_feature_row('BTC',1000,features())['accepted']


def test_future_geometry_is_not_used_by_an_earlier_signal(monkeypatch):
    from grid import scientific_orchestrator as owner
    from grid.micro_agents import MicroSignal
    specs=[]
    async def negative(*args):return False
    async def register(pool,spec):specs.append(spec);return {'id':'fixture','status':'CANDIDATE'}
    async def schedule(*args,**kwargs):return 1
    monkeypatch.setattr(owner,'negative_memory_active',negative)
    monkeypatch.setattr(owner,'register_hypothesis',register)
    monkeypatch.setattr(owner,'schedule_outcomes',schedule)
    engine=owner.ScientificResearchOrchestrator(horizons_s=(1,))
    engine.latest_context['BTC']={'ts_ms':2000,'regime':'FUTURE','geometry_bucket':'FUTURE'}
    signal=MicroSignal('delta','BTC',1000,'EXCITED',4,1,{})
    asyncio.run(engine.ingest_micro_signal(None,signal,100,'fixture',
        {'candidate':True,'direction':1,'active_agents':['delta','volume'],'strength':4}))
    assert specs[0].parameters['regime']=='STALE_CONTEXT'
    assert specs[0].parameters['geometry_bucket']=='STALE_CONTEXT'


def test_nested_plugin_mutation_cannot_change_another_method_or_the_source():
    from grid.scientific_method_registry import ScientificMethodRegistry,ScientificMethod
    from test_scientific_method_registry import FakePool
    def mutate(event):event['payload']['values'][0]=999;return {'value':999}
    def observe(event):return {'value':event['payload']['values'][0]}
    registry=ScientificMethodRegistry()
    registry.register(ScientificMethod('mutator','1',1,mutate,{}))
    registry.register(ScientificMethod('observer','1',1,observe,{}))
    event={'event_type':'fixture','payload':{'values':[1]}}
    result=asyncio.run(registry.dispatch(FakePool(),event))
    assert result['observer']['payload']['value']==1
    assert event['payload']['values']==[1]
