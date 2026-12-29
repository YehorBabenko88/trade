"""Closed strategy and Math outcomes feed immutable research-only datasets."""
import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from test_research_experiments_postgres import Grid, _experiment, _run

pytestmark = pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"), reason="native PostgreSQL required")


def test_closed_simulations_feed_training_once_without_holdout_or_live_mixing(tmp_path):
    async def scenario():
        from grid import research_experiments as rx
        from grid.simulation_learning import SimulationLearning
        from grid.ml_dataset_builder import DatasetBuilder
        async with Grid(tmp_path) as g:
            await g.pool.execute("UPDATE simulation_learning_policy SET min_new_samples=64,min_training_interval_seconds=0")
            start = datetime(2025, 1, 1, tzinfo=timezone.utc)
            for i in range(72):
                t = start + timedelta(hours=i)
                await g.pool.execute("""INSERT INTO strategy_journal_trades(strategy_id,strategy_version,
                    symbol,variant,level_id,timeframe,level_type,level_price,level_start,direction,
                    entry_ts,entry_price,notional,exit_ts,net_pnl)
                    VALUES('test','1','BTCUSDT','BASE',$1,'1h','LEVEL',99,$2,'long',$3,100,100,$4,$5)""",
                    i, t-timedelta(days=1), t, t+timedelta(minutes=30), 1.0 if i%2 else -1.0)
            # A sealed 2026 result must not become a training label.
            await g.pool.execute("""INSERT INTO strategy_journal_trades(strategy_id,strategy_version,symbol,
                variant,level_id,timeframe,level_type,level_price,level_start,direction,entry_ts,entry_price,
                notional,exit_ts,net_pnl) VALUES('test','1','BTCUSDT','SEALED',999,'1h','LEVEL',99,
                '2026-01-01','long','2026-01-02',100,100,'2026-01-03',1000)""")
            row, _ = await _experiment(g,start=int(start.timestamp()*1000))
            eid = row['experiment_id']
            attempt = await rx.claim(g.pool, eid)
            # Include every development trade, not just the UI preview.
            samples = [dict(symbol='BTCUSDT', side='short', signal_t=int(start.timestamp()*1000),
                            entry_t=int((start+timedelta(days=5,hours=i)).timestamp()*1000),
                            exit_t=int((start+timedelta(days=5,hours=i,minutes=30)).timestamp()*1000),
                            entry_price=100, entry_notional=100, net_pnl=-2 if i%2 else 2) for i in range(3)]
            await rx.publish(g.pool, eid, attempt, {'dev_verdict':'REJECTED', 'attempt_ledger':[],
                'window':{'holdout_start_ms':int(datetime(2026,1,1,tzinfo=timezone.utc).timestamp()*1000)},
                'trades_sample':samples[:1], 'learning_samples':samples})
            learner = SimulationLearning(g.pool)
            state = await learner.run_once()
            assert state['inserted'] == 75
            assert state['training_job']
            again = await learner.run_once()
            assert again['inserted'] == 0 and not again['training_job']
            assert await g.pool.fetchval("SELECT count(*) FROM ml_event_samples") == 75
            assert await g.pool.fetchval("SELECT count(*) FROM ml_jobs WHERE job_type='train'") == 1
            payload = json.loads(await g.pool.fetchval("SELECT payload FROM ml_jobs WHERE job_type='train'"))
            assert payload['hyperparameters']['target_key'] == 'simulated_net_return_bps'
            ds = await g.pool.fetchrow("SELECT * FROM dataset_snapshots WHERE purpose='SIMULATION_RESEARCH'")
            assert ds['sample_count'] == 75 and ds['status'] == 'READY'
            frozen = await g.pool.fetch("SELECT payload FROM dataset_sample_payloads WHERE dataset_id=$1", ds['id'])
            docs = [json.loads(r['payload']) for r in frozen]
            assert min(r['target']['simulated_net_return_bps'] for r in docs) < 0
            assert max(r['target']['simulated_net_return_bps'] for r in docs) > 0
            assert all('net_pnl' not in r['features'] and 'exit_price' not in r['features'] for r in docs)
            assert {r['source'] for r in docs} == {'STRATEGY_JOURNAL', 'RESEARCH_EXPERIMENT'}
            if __import__('importlib.util',fromlist=['find_spec']).find_spec('lightgbm'):
                from grid.ml_training_worker import TrainingWorker
                from grid.ml_boost_backend import TabularBoostBackend
                from grid.ml_evaluation_pipeline import promote_production
                import uuid
                trained=await TrainingWorker(g.pool,TabularBoostBackend('lightgbm',threads=1),
                    'feedback-test',artifact_store=g.store).train(ds['id'],hyperparameters=payload['hyperparameters'])
                mid=uuid.UUID(trained['model_id'])
                assert trained['folds']>0
                assert await g.pool.fetchval("SELECT status FROM model_registry WHERE id=$1",mid)=='CANDIDATE'
                await g.pool.execute("UPDATE model_registry SET status='ROBUSTNESS_PASSED' WHERE id=$1",mid)
                for stage in ('OOS','ROBUSTNESS'):
                    await g.pool.execute("""INSERT INTO model_evaluations(id,model_id,stage,dataset_id,metrics,passed)
                        VALUES($1,$2,$3,$4,'{}',true)""",uuid.uuid4(),mid,stage,ds['id'])
                with pytest.raises(ValueError,match='independent live'):
                    await promote_production(g.pool,mid)
            with pytest.raises(ValueError, match='no eligible'):
                await DatasetBuilder(g.pool).build('TRAIN', 'test', datetime.now(timezone.utc))
            # A stream of new labels cannot queue another training run while
            # the previous run is pending, or before its cooldown expires.
            await g.pool.execute("UPDATE simulation_learning_policy SET min_new_samples=6")
            await g.pool.execute("""INSERT INTO strategy_journal_trades(strategy_id,strategy_version,
                symbol,variant,level_id,timeframe,level_type,level_price,level_start,direction,
                entry_ts,entry_price,notional,exit_ts,net_pnl)
                SELECT strategy_id,strategy_version,symbol,'MORE',level_id+1000,timeframe,
                level_type,level_price,level_start,direction,entry_ts,entry_price,notional,exit_ts,net_pnl
                FROM strategy_journal_trades WHERE variant='BASE' ORDER BY entry_ts LIMIT 6""")
            assert not (await learner.run_once())['training_job']
            assert await g.pool.fetchval("SELECT count(*) FROM dataset_snapshots WHERE purpose='SIMULATION_RESEARCH'")==1
            await g.pool.execute("UPDATE ml_jobs SET status='done' WHERE job_type='train'")
            await g.pool.execute("UPDATE simulation_learning_policy SET min_training_interval_seconds=3600")
            assert not (await learner.run_once())['training_job']
            await g.pool.execute("UPDATE simulation_learning_policy SET min_training_interval_seconds=0")
            assert (await learner.run_once())['training_job']
    _run(scenario())


def test_feedback_corrections_invalidate_old_labels_and_resume_after_restart(tmp_path):
    async def scenario():
        from grid.simulation_learning import SimulationLearning
        async with Grid(tmp_path,max_size=1) as g:
            await g.pool.execute("""INSERT INTO strategy_journal_trades(strategy_id,strategy_version,symbol,
                variant,level_id,timeframe,level_type,level_price,level_start,direction,entry_ts,entry_price,
                notional,exit_ts,net_pnl) VALUES('test','1','BTCUSDT','A',1,'1h','LEVEL',99,
                '2025-01-01','long','2025-01-02',100,100,'2025-01-03',1)""")
            first=SimulationLearning(g.pool,batch_size=1)
            assert (await first.run_once())['inserted']==1
            await g.pool.execute("UPDATE strategy_journal_trades SET net_pnl=NULL,exit_ts=NULL WHERE strategy_id='test'")
            await g.pool.execute("UPDATE service_leases SET lease_until=now()-interval '1 second' WHERE service_key='simulation-learning'")
            resumed=SimulationLearning(g.pool,batch_size=1)
            await resumed.run_once()
            assert await g.pool.fetchval("SELECT count(*) FROM ml_event_samples WHERE quality_status='GOOD'")==0
            await g.pool.execute("UPDATE strategy_journal_trades SET net_pnl=-2,exit_ts='2025-01-03' WHERE strategy_id='test'")
            assert (await resumed.run_once())['inserted']==1
            assert (await resumed.run_once())['inserted']==0
            assert await g.pool.fetchval("SELECT count(*) FROM ml_event_samples WHERE quality_status='GOOD'")==1
            # Returning to an earlier payload is a new revision, not an old
            # already-consumed receipt. Identical repeated writes remain inert.
            await g.pool.execute("UPDATE strategy_journal_trades SET net_pnl=1 WHERE strategy_id='test'")
            assert (await resumed.run_once())['inserted']==1
            target=json.loads(await g.pool.fetchval("SELECT target FROM ml_event_samples WHERE quality_status='GOOD'"))
            assert target['simulated_net_return_bps']==100
            receipts=await g.pool.fetchval("SELECT count(*) FROM simulation_learning_outbox")
            await g.pool.execute("UPDATE strategy_journal_trades SET net_pnl=1 WHERE strategy_id='test'")
            assert (await resumed.run_once())['inserted']==0
            assert await g.pool.fetchval("SELECT count(*) FROM simulation_learning_outbox")==receipts
    _run(scenario())


def test_policy_cutoff_change_revisits_journal_and_excludes_newly_sealed_labels(tmp_path):
    async def scenario():
        from grid.simulation_learning import SimulationLearning
        from grid.migrations import apply_migrations
        async with Grid(tmp_path) as g:
            # Recreate an already-installed v86 database, then upgrade twice.
            await g.pool.execute("""DROP TRIGGER simulation_learning_policy_backfill ON simulation_learning_policy;
                DROP FUNCTION simulation_learning_policy_changed();
                DELETE FROM schema_migrations WHERE version=87""")
            await apply_migrations(g.pool)
            await apply_migrations(g.pool)
            learner=SimulationLearning(g.pool)
            await g.pool.execute("UPDATE simulation_learning_policy SET train_before='2025-01-01'")
            await learner.run_once()
            assert await g.pool.fetchval("SELECT backfill_done FROM simulation_learning_policy")
            for i in range(6):
                await g.pool.execute("""INSERT INTO strategy_journal_trades(strategy_id,strategy_version,symbol,
                    variant,level_id,timeframe,level_type,level_price,level_start,direction,entry_ts,entry_price,
                    notional,exit_ts,net_pnl) VALUES('test','1','BTCUSDT','A',$1,'1h','LEVEL',99,
                    '2025-02-01','long','2025-02-02',100,100,'2025-02-03',1)""",i)
            assert await g.pool.fetchval("SELECT count(*) FROM simulation_learning_outbox")==0
            await g.pool.execute("UPDATE simulation_learning_policy SET train_before='2025-03-01'")
            assert not await g.pool.fetchval("SELECT backfill_done FROM simulation_learning_policy")
            assert (await learner.run_once())['inserted']==6
            await g.pool.execute("UPDATE simulation_learning_policy SET train_before='2025-01-01',min_new_samples=6")
            assert not (await learner.run_once())['training_job']
            assert await g.pool.fetchval("SELECT count(*) FROM dataset_snapshots")==0
    _run(scenario())
