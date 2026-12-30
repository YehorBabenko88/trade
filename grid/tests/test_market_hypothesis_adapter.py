"""The market pilot uses existing typed specs and bounded orchestration."""
import pytest

from grid import research_orchestrator as ro


class NoPolicy:
    async def fetchval(self,sql):
        return None


def test_pilot_plan_is_bounded_and_only_authorizes_research_submission():
    from grid.market_hypothesis_adapter import make_plan
    p=make_plan({'symbols':['BTCUSDT']})
    assert p['nodes']==['market_adapter'] and not p['llm'] and p['auto_submit']
    assert p['budget']['max_hypotheses']==8 and p['budget']['max_llm_calls']==0
    assert p['adapter_version'] and 'reveal_holdout' not in p['protocol']
    for bad in ({'nodes':['time_series']},{'code':'execute'},{'auto_submit':'yes'}):
        with pytest.raises(ro.OrchestratorRefused):
            make_plan({'symbols':['BTCUSDT'],**bad})
    with pytest.raises(ro.OrchestratorRefused):
        ro.normalize_plan({'symbols':['BTCUSDT'],'nodes':['time_series'],'auto_submit':True})


def test_recipes_cover_entropy_and_distributions_and_normalize_deterministically():
    from grid.market_hypothesis_adapter import make_plan, proposals
    import market_compute_api as api
    p=make_plan({'symbols':['BTCUSDT'],'chains_per_node':8})
    a=proposals(p,ro.plan_seed(p))
    assert a==proposals(p,ro.plan_seed(p)) and len(a)==8
    families={item['family'] for item in a}
    assert families=={'spectral_entropy','skewness','excess_kurtosis','downside_tail'}
    hashes=set()
    for item in a:
        result=api.strategy_spec({'schema':'math.strategy.spec.request.v1','spec':item['spec']})
        doc=result['spec']
        assert len(doc['features'])==2 and doc['entry']['mode']=='threshold'
        assert doc['entry']['conditions'][1]['threshold_kind']=='train_quantile'
        assert doc['exit']['stop_loss_bps']>0 and doc['exit']['take_profit_bps']>0
        assert doc['exit']['max_holding_bars']>=25
        assert doc['exit']['take_profit_bps']>=100
        assert not result['trading_authorized'] and not result['execution_authority']
        hashes.add(result['spec_sha256'])
    assert len(hashes)==8


def test_full_strategy_screen_deferral_keeps_static_leakage_and_data_refusals():
    from grid.market_hypothesis_adapter import make_plan,proposals
    import market_compute_api as api
    p=make_plan({'symbols':['BTCUSDT']})
    raw=proposals(p,ro.plan_seed(p))[0]['spec']
    doc=api.strategy_spec({'schema':'math.strategy.spec.request.v1','spec':raw})['spec']
    window={'screen':{'end_ms':100,'first_test_ms':200}}
    passed,reasons,score,checks=ro.pre_review(p,doc,None,64,window,defer_multifeature=True)
    assert passed and not reasons and score is None and checks['evaluation_only']
    assert not ro.pre_review(p,doc,None,64,window,['NO_HISTORY'],defer_multifeature=True)[0]
    bad=dict(p,protocol={'embargo_bars':1})
    assert not ro.pre_review(bad,doc,None,64,window,defer_multifeature=True)[0]
    # Ordinary single-chain screens still refuse missing evidence.
    assert not ro.pre_review(p,doc,None,64,window)[0]


def test_cohort_identity_waits_for_complete_bars_and_refuses_missing_history(monkeypatch):
    import asyncio
    from grid import research_campaigns as campaigns
    from grid.market_hypothesis_adapter import prepare_plan
    boundary=[0,1000*300000-60000]
    async def bounds(pool,symbols):
        assert symbols==['BTCUSDT']
        return tuple(boundary) if boundary else None
    monkeypatch.setattr(campaigns,'history_bounds',bounds)
    async def scenario():
        raw={'symbols':['BTCUSDT']}
        first=await prepare_plan(NoPolicy(),raw)
        boundary[1]+=60000
        assert await prepare_plan(NoPolicy(),raw)==first
        boundary[1]+=240000
        next_plan=await prepare_plan(NoPolicy(),raw)
        assert next_plan['end_ms']==first['end_ms']+300000
        assert ro.plan_seed(next_plan)!=ro.plan_seed(first)
        boundary.clear()
        with pytest.raises(ro.OrchestratorRefused,match='NO_HISTORY'):
            await prepare_plan(NoPolicy(),raw)
    asyncio.run(scenario())


def test_training_does_not_double_weight_identical_campaign_and_experiment_outcomes():
    from grid.ml_dataset_builder import training_observations
    from datetime import datetime,timezone
    base={'source':'RESEARCH_EXPERIMENT','symbol':'BTCUSDT',
          'event_ts':datetime(2025,1,1,tzinfo=timezone.utc),'feature_ts':datetime(2025,1,1,tzinfo=timezone.utc),
          'label_end_ts':datetime(2025,1,2,tzinfo=timezone.utc),'split_group':'same-market-event',
          'features':{'momentum':1.0,'strategy:abc':1},'instrument_features':{},
          'target':{'simulated_net_return_bps':-5.0},'provenance':{'research_only':True}}
    campaign=dict(base,sample_id=1,source_key='campaign:1',source_revision='a')
    experiment=dict(base,sample_id=2,source_key='experiment:1',source_revision='b')
    different=dict(base,sample_id=3,target={'simulated_net_return_bps':2.0})
    rows=[campaign,experiment,different]
    out=training_observations(rows)
    assert out==[campaign,different] and len(rows)==3
    live=[dict(base,source='LIVE_GRID'),dict(base,source='LIVE_GRID')]
    assert training_observations(live)==live


def test_the_default_window_of_a_long_history_fits_a_campaign_and_ends_before_the_seal(monkeypatch):
    import asyncio
    from datetime import datetime, timezone
    from grid import market_hypothesis_adapter as adapter, research_campaigns as rc
    from grid.research_experiments import MAX_WINDOW_MINUTES
    seal=datetime(2026,1,1,tzinfo=timezone.utc)
    ms=lambda *a:int(datetime(*a,tzinfo=timezone.utc).timestamp()*1000)
    async def bounds(pool,symbols):
        return ms(2020,3,25),ms(2026,12,30)
    class Pool:
        async def fetchval(self,sql):
            return seal
    monkeypatch.setattr(rc,'history_bounds',bounds)
    for tf,step in (('5m',300_000),('1h',3_600_000)):
        plan=asyncio.run(adapter.prepare_plan(Pool(),{'symbols':['BTCUSDT'],'timeframes':[tf],'folds':4}))
        rows=(plan['end_ms']-plan['start_ms'])//60_000+1
        assert plan['end_ms']==ms(2026,1,1)-60_000 and plan['start_ms']>ms(2020,3,25)
        assert rows<=MAX_WINDOW_MINUTES and rows*60_000//step*.8/5<=rc.MAX_FOLD_BARS
        assert asyncio.run(adapter.prepare_plan(Pool(),{'symbols':['BTCUSDT'],'timeframes':[tf],'folds':4}))==plan
