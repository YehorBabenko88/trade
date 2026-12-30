"""Closed strategy and Math outcomes feed immutable research-only datasets."""
import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from test_research_experiments_postgres import Grid, _experiment, _run

pytestmark = pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"), reason="native PostgreSQL required")


async def published(g):
    """What every publication does: its row of the journal's state changes."""
    await g.pool.execute("""INSERT INTO strategy_journal_state(strategy_id,strategy_version,symbol,first_ts,through,minutes,status)
        VALUES('test','1','BTCUSDT','2025-01-01','2026-02-01',1,'CURRENT') ON CONFLICT(strategy_id,strategy_version,symbol)
        DO UPDATE SET updated_at=clock_timestamp()""")


def test_closed_simulations_feed_training_once_without_holdout_or_live_mixing(tmp_path):
    async def scenario():
        from grid import research_experiments as rx
        from grid.simulation_learning import SimulationLearning
        from grid.ml_dataset_builder import DatasetBuilder
        async with Grid(tmp_path) as g:
            await g.pool.execute("UPDATE simulation_learning_policy SET min_new_samples=64,min_training_interval_seconds=0")
            start = datetime(2025, 1, 1, tzinfo=timezone.utc)
            for i in range(72):
                t = start + timedelta(days=4*i)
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
            await published(g)
            assert not (await learner.run_once())['training_job']
            assert await g.pool.fetchval("SELECT count(*) FROM dataset_snapshots WHERE purpose='SIMULATION_RESEARCH'")==1
            await g.pool.execute("UPDATE ml_jobs SET status='done' WHERE job_type='train'")
            await g.pool.execute("UPDATE simulation_learning_policy SET min_training_interval_seconds=3600")
            assert not (await learner.run_once())['training_job']
            await g.pool.execute("UPDATE simulation_learning_policy SET min_training_interval_seconds=0")
            assert (await learner.run_once())['training_job']
            # The worker's own way: claim over the transport, upload, finalize; then a gate reads the stored metrics.
            import uuid
            from grid import ml_transport as wire
            from grid.ml_evaluation_pipeline import apply_evaluation_gate
            await g.pool.execute("""UPDATE ml_jobs SET status='assigned',lease_owner='n1',lease_until=now()+interval '2 minutes'
                WHERE job_type='train' AND status='queued'""")
            job=await wire.claim(g.pool,'n1')
            lease=(uuid.UUID(job['id']),'n1',job['lease_generation'])
            assert (await wire.dataset_page(g.pool,*lease))['sample_count']>75
            saved=await wire.publish_artifact(g.pool,g.store,*lease,b'model',__import__('hashlib').sha256(b'model').hexdigest())
            done=await wire.finalize_model(g.pool,*lease,uuid.UUID(saved['artifact_id']),{'mae':1.0})
            model=await g.pool.fetchrow('SELECT status,hyperparameters FROM model_registry WHERE id=$1',uuid.UUID(done['model_id']))
            assert model['status']=='CANDIDATE' and json.loads(model['hyperparameters'])['target_key']=='simulated_net_return_bps'
            assert await apply_evaluation_gate(g.pool,uuid.UUID(done['model_id']),'TRAIN',{}) is False
    _run(scenario())


def test_corrections_and_deletions_replace_old_labels_and_a_restart_repeats_nothing(tmp_path):
    async def scenario():
        from grid.simulation_learning import SimulationLearning
        good="SELECT count(*) FROM ml_event_samples WHERE quality_status='GOOD'"
        async with Grid(tmp_path,max_size=2) as g:
            await g.pool.execute("""INSERT INTO strategy_journal_trades(strategy_id,strategy_version,symbol,
                variant,level_id,timeframe,level_type,level_price,level_start,direction,entry_ts,entry_price,
                notional,exit_ts,net_pnl) VALUES('test','1','BTCUSDT','A',1,'1h','LEVEL',99,
                '2025-01-01','LONG','2025-01-02',100,100,'2025-01-03',1)""")
            await published(g)
            assert (await SimulationLearning(g.pool).run_once())['inserted']==1
            await g.pool.execute("UPDATE service_leases SET lease_until=now()-interval '1 second' WHERE service_key='simulation-learning'")
            resumed=SimulationLearning(g.pool)
            assert (await resumed.run_once())['inserted']==0
            await g.pool.execute("UPDATE strategy_journal_trades SET net_pnl=-2")
            await published(g)
            assert (await resumed.run_once())['inserted']==1
            assert await g.pool.fetchval(good)==1
            target=json.loads(await g.pool.fetchval("SELECT target FROM ml_event_samples WHERE quality_status='GOOD'"))
            assert target['simulated_net_return_bps']==-200
            await g.pool.execute("UPDATE strategy_journal_trades SET net_pnl=NULL,exit_ts=NULL")
            await published(g)
            await resumed.run_once()
            assert await g.pool.fetchval(good)==0
    _run(scenario())


def test_every_strategy_gives_the_same_number_of_trades_from_all_its_years(tmp_path):
    async def scenario():
        from grid.simulation_learning import SimulationLearning
        async with Grid(tmp_path) as g:
            await g.pool.execute("UPDATE simulation_learning_policy SET samples_per_strategy=100,min_new_samples=100000")
            for name,n in (('big',3000),('small',40),('even',100),('learned_filter',50)):
                await g.pool.execute("""INSERT INTO strategy_journal_trades(strategy_id,strategy_version,symbol,
                    variant,level_id,timeframe,level_type,level_price,level_start,direction,entry_ts,entry_price,
                    notional,exit_ts,net_pnl,exit_reason) SELECT $1,'1','BTCUSDT','V'||i%3,i,'1h','LEVEL',99,'2020-01-01','SHORT',
                    '2021-01-01'::timestamptz+i*1800*interval '1 day'/$2,100,100,'2021-01-01'::timestamptz+(i*1800/$2+1)*interval '1 day',1,
                    'TP' FROM generate_series(0,$2::int-1) i""",name,n)
            await g.pool.execute("""INSERT INTO strategy_signal_details(strategy_id,strategy_version,symbol,signal_id,detail)
                SELECT 'small','1','BTCUSDT',i,'{"values":{"delta_15m":0.25}}' FROM generate_series(0,39) i""")
            learner=SimulationLearning(g.pool)
            assert [(await learner.run_once())['inserted'] for _ in range(4)]==[100,100,40,0]
            rows=await g.pool.fetch("""SELECT features,event_ts FROM ml_event_samples WHERE quality_status='GOOD'""")
            big=[r for r in rows if 'strategy:big' in json.loads(r['features'])]
            assert len(big)==100 and {r['event_ts'].year for r in big}=={2021,2022,2023,2024,2025}
            small=[json.loads(r['features']) for r in rows if 'strategy:small' in json.loads(r['features'])]
            assert len(small)==40 and all(f['entry:delta_15m']==.25 and f['direction']==-1 for f in small)
    _run(scenario())


def test_open_losers_are_drawn_with_the_market_price_of_the_horizon(tmp_path):
    async def scenario():
        from grid.simulation_learning import SimulationLearning
        async with Grid(tmp_path) as g:
            await g.pool.execute("""INSERT INTO strategy_journal_trades(strategy_id,strategy_version,symbol,
                variant,level_id,timeframe,level_type,level_price,level_start,direction,entry_ts,entry_price,
                notional,exit_ts,gross_pnl,fees,net_pnl,exit_reason) VALUES
                ('test','1','BTCUSDT','A',1,'1h','LEVEL',99,'2024-01-01','LONG','2024-01-02',100,100,'2026-12-01',0,0,0,'END'),
                ('test','1','BTCUSDT','A',2,'1h','LEVEL',99,'2024-01-01','LONG','2025-12-20',100,100,'2025-12-21',9,0,9,'TP')""")
            await g.pool.execute("""INSERT INTO candles_1m(symbol,ts,close) VALUES
                ('BTCUSDT','2024-01-31 23:58',70),('BTCUSDT','2024-01-31 23:59',75),('BTCUSDT','2024-02-01 00:00',10)""")
            assert (await SimulationLearning(g.pool).run_once())['inserted']==1
            row=await g.pool.fetchrow("SELECT target,label_end_ts-event_ts AS held FROM ml_event_samples")
            assert json.loads(row['target'])['simulated_net_return_bps']==-2500 and row['held']==timedelta(days=30)
    _run(scenario())


def test_policy_cutoff_change_revisits_journal_and_excludes_newly_sealed_labels(tmp_path):
    async def scenario():
        from grid.simulation_learning import SimulationLearning
        from grid.migrations import apply_migrations
        async with Grid(tmp_path) as g:
            # Recreate an already-installed v86 database, then upgrade twice.
            await g.pool.execute("""DROP TRIGGER simulation_learning_policy_backfill ON simulation_learning_policy;
                DROP FUNCTION simulation_learning_policy_changed();
                DROP TABLE simulation_learning_journal;
                ALTER TABLE simulation_learning_policy DROP COLUMN samples_per_strategy;
                DELETE FROM schema_migrations WHERE version>=87""")
            await apply_migrations(g.pool)
            await apply_migrations(g.pool)
            learner=SimulationLearning(g.pool)
            await g.pool.execute("UPDATE simulation_learning_policy SET train_before='2025-01-01'")
            await learner.run_once()
            for i in range(6):
                await g.pool.execute("""INSERT INTO strategy_journal_trades(strategy_id,strategy_version,symbol,
                    variant,level_id,timeframe,level_type,level_price,level_start,direction,entry_ts,entry_price,
                    notional,exit_ts,net_pnl) VALUES('test','1','BTCUSDT','A',$1,'1h','LEVEL',99,
                    '2025-02-01','long','2025-02-02',100,100,'2025-02-03',1)""",i)
            await published(g)
            assert (await learner.run_once())['inserted']==0
            await g.pool.execute("UPDATE simulation_learning_policy SET train_before='2025-04-01'")
            assert await g.pool.fetchval("SELECT count(*) FROM simulation_learning_journal")==0
            assert (await learner.run_once())['inserted']==6
            await g.pool.execute("UPDATE simulation_learning_policy SET train_before='2025-01-01',min_new_samples=6")
            assert not (await learner.run_once())['training_job']
            assert await g.pool.fetchval("SELECT count(*) FROM dataset_snapshots")==0
    _run(scenario())
