"""Real API -> hypothesis search -> fleet jobs -> OOS trades -> CPU learning."""
import asyncio
import json
import os
import uuid

import pytest

from test_research_experiments_postgres import Grid,NBARS,OPERATOR,READ,STEP,T0
from test_research_orchestrator_postgres import drive_campaigns,run_experiments

pytestmark=pytest.mark.skipif(not os.environ.get('POSTGRES_DSN'),reason='native PostgreSQL required')


def test_market_adapter_campaigns_feed_real_training_without_revealing_holdout(tmp_path):
    async def scenario():
        from grid import research_orchestrator as ro
        from grid.simulation_learning import SimulationLearning
        from grid.ml_training_worker import TrainingWorker
        from grid.ml_boost_backend import TabularBoostBackend
        async with Grid(tmp_path) as g:
            # Use a development cohort before the existing archive seal.
            await g.pool.execute("UPDATE ohlcv_1m SET ts=ts-interval '1 year'")
            await g.pool.execute('UPDATE simulation_learning_policy SET min_new_samples=100000')
            start=T0-365*86400000
            request={'symbols':['BTCUSDT'],'start_ms':start,'end_ms':start+NBARS*STEP-60000,
                'folds':2,'chains_per_node':4,'budget':{'max_hypotheses':4,'cpu_seconds':3600},
                'protocol':{'min_trades':5,'bootstrap':50},
                'cost_model':{'taker_fee_rate':0.0002,'maker_fee_rate':0.0002,
                    'fallback_half_spread_bps':0.5,'fallback_slippage_bps':1.0,'funding':'none','perpetual':False}}
            async with g.http() as client:
                assert (await client.post('/research/v1/adapters/market',json=request,headers={'x-grid-token':READ})).status_code==401
                automatic_window={k:v for k,v in request.items() if k not in ('start_ms','end_ms')}
                response=await client.post('/research/v1/adapters/market',json=automatic_window,headers={'x-grid-token':OPERATOR})
                assert response.status_code==200,response.text
                first=response.json()
                oid=first['orchestration_id']
                assert first['progress']['state']=='FLEET_PAUSED',first
                assert first['plan']['start_ms']==start and first['plan']['end_ms']==request['end_ms']
                assert first['learning_policy']['train_before'].startswith('2026-01-01')
                assert await g.pool.fetchval('SELECT count(*) FROM research_campaigns')==0
                from grid.runtime_gate import set_runtime_state
                await set_runtime_state(g.pool,'ACTIVE','disposable-test-stand')
                replay=await client.post('/research/v1/adapters/market',json=request,headers={'x-grid-token':OPERATOR})
                assert replay.status_code==200 and replay.json()['orchestration_id']==oid
                assert replay.json()['created'] is False
                assert replay.json()['progress'].get('waiting')=='CAMPAIGNS_RUNNING',replay.json()
            assert await g.pool.fetchval('SELECT count(*) FROM research_orchestrator_proposals')==4
            assert await g.pool.fetchval('SELECT count(*) FROM research_campaigns')==4
            assert await g.pool.fetchval("SELECT count(*) FROM research_orchestrator_approvals WHERE action='submit'")==1
            assert await g.pool.fetchval("SELECT count(*) FROM research_attempts WHERE source='orchestrator'")==4
            await drive_campaigns(g,tmp_path)
            for _ in range(4):
                out=await ro.advance(g.pool,oid)
                if out.get('waiting')=='EXPERIMENTS_RUNNING':
                    await run_experiments(g)
                else:
                    break
            assert out.get('state') in ('DONE','WAITING'),out
            assert await g.pool.fetchval("SELECT count(*) FROM ml_jobs WHERE job_type='math.experiment.v1' AND status='done'")==8
            groups=await g.pool.fetch('SELECT summary FROM research_campaign_groups')
            assert len(groups)==4
            for group in groups:
                summary=json.loads(group['summary'])
                assert summary['oos']['folds']==2 and summary['oos']['trades']>0,summary
                assert summary['ablations'] and summary['baselines']
                assert summary['oos']['fees']>0 and summary['oos']['slippage_cost']>0
            assert await g.pool.fetchval("SELECT count(*) FROM research_orchestrator_approvals WHERE action IN ('reveal','forward')")==0
            assert await g.pool.fetchval("SELECT count(*) FROM research_experiments WHERE holdout_state<>'SEALED'")==0
            learner=SimulationLearning(g.pool)
            for _ in range(20):
                await learner.run_once()
                if not await g.pool.fetchval("SELECT count(*) FROM simulation_learning_outbox WHERE status='PENDING'"):
                    break
            count=await g.pool.fetchval("SELECT count(*) FROM ml_event_samples WHERE quality_status='GOOD'")
            assert count>=64
            targets=[json.loads(r['target'])['simulated_net_return_bps'] for r in await g.pool.fetch('SELECT target FROM ml_event_samples')]
            assert min(targets)<0   # Losing simulations are learning observations too.
            await g.pool.execute('UPDATE simulation_learning_policy SET min_new_samples=6')
            assert (await learner.run_once())['training_job']
            ds=await g.pool.fetchrow("SELECT * FROM dataset_snapshots WHERE purpose='SIMULATION_RESEARCH'")
            assert ds['sample_count']==count
            trained=await TrainingWorker(g.pool,TabularBoostBackend('lightgbm',threads=1),
                'market-adapter-test',artifact_store=g.store).train(ds['id'],
                    hyperparameters=json.loads(await g.pool.fetchval("SELECT payload FROM ml_jobs WHERE job_type='train'"))['hyperparameters'])
            assert trained['folds']>0
            assert await g.pool.fetchval('SELECT status FROM model_registry WHERE id=$1',uuid.UUID(trained['model_id']))=='CANDIDATE'
            assert (await learner.run_once())['inserted']==0
            assert not (await ro.advance(g.pool,oid)).get('error')
            assert trained['source_samples']==count and 0<trained['training_samples']<=count
            evidence={'hypotheses':4,'fold_jobs':8,'source_samples':count,
                      'training_samples':trained['training_samples'],'training_folds':trained['folds'],
                      'negative_labels':sum(t<0 for t in targets),'positive_labels':sum(t>0 for t in targets),
                      'market_data':'synthetic AR(1), PostgreSQL 18, 2025 development cohort',
                      'groups':[{'oos':json.loads(r['summary'])['oos'],
                                 'verdict':json.loads(r['summary'])['verdict']} for r in groups]}
            (tmp_path/'market-adapter-evidence.json').write_text(json.dumps(evidence,indent=2),encoding='utf8')
    asyncio.run(scenario())


@pytest.mark.parametrize('point',['propose:market_adapter','await_submit'])
def test_adapter_restart_replays_proposals_and_auto_authorization_once(tmp_path,point):
    async def scenario():
        from grid import research_orchestrator as ro
        from grid.market_hypothesis_adapter import make_plan
        async with Grid(tmp_path) as g:
            plan=make_plan({'symbols':['BTCUSDT'],'start_ms':T0,'end_ms':T0+NBARS*STEP-60000,
                'folds':2,'chains_per_node':1,'cost_model':{'funding':'none','perpetual':False}})
            oid,_=await ro.create_orchestration(g.pool,plan,'test-operator')
            with pytest.raises(ro.SimulatedCrash):
                await ro.advance(g.pool,oid,crash_after=[point])
            assert (await ro.advance(g.pool,oid))['state']=='BUSY'
            assert await g.pool.fetchval('SELECT count(*) FROM research_orchestrator_proposals')==1
            await g.pool.execute("UPDATE research_orchestrations SET owner_until=now()-interval '1 second'")
            resumed=await ro.advance(g.pool,oid)
            assert resumed.get('waiting')=='CAMPAIGNS_RUNNING',resumed
            assert await g.pool.fetchval('SELECT count(*) FROM research_orchestrator_proposals')==1
            assert await g.pool.fetchval("SELECT count(*) FROM research_attempts WHERE source='orchestrator'")==1
            assert await g.pool.fetchval('SELECT count(*) FROM research_orchestrator_approvals')==1
            assert await g.pool.fetchval('SELECT count(*) FROM research_campaigns')==1
    asyncio.run(scenario())
