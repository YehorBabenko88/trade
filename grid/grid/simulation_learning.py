"""Bounded, durable feedback from simulated trades to research-only ML jobs.

Simulated returns are labels, never entry features or live qualification.
The initial cutoff preserves the archive audit's sealed 2026 period.
"""
from __future__ import annotations

import json
import math
import time
import uuid
from datetime import datetime, timezone

SOURCES = ('STRATEGY_JOURNAL', 'RESEARCH_EXPERIMENT')
TARGET = 'simulated_net_return_bps'
PURPOSE = 'SIMULATION_RESEARCH'
MAX_PACKET = 20_000

SCHEMA = [
"ALTER TABLE ml_event_samples ADD COLUMN source text NOT NULL DEFAULT 'LIVE_GRID'",
"ALTER TABLE ml_event_samples ADD COLUMN source_key text",
"ALTER TABLE ml_event_samples ADD COLUMN source_revision text",
"ALTER TABLE ml_event_samples ADD COLUMN source_entity text",
"ALTER TABLE ml_event_samples ADD COLUMN provenance jsonb NOT NULL DEFAULT '{}'::jsonb",
"CREATE UNIQUE INDEX ml_sample_source_key ON ml_event_samples(source,source_key,source_revision) WHERE source_key IS NOT NULL",
"CREATE INDEX ml_sample_source_time ON ml_event_samples(source,event_ts) WHERE quality_status='GOOD' AND target_ready",
"CREATE INDEX ml_sample_source_entity ON ml_event_samples(source,source_entity)",
"""CREATE TABLE simulation_learning_policy(
 name text PRIMARY KEY, enabled boolean NOT NULL DEFAULT true,
 train_before timestamptz NOT NULL, min_new_samples integer NOT NULL DEFAULT 1024 CHECK(min_new_samples>=6),
 max_training_samples integer NOT NULL DEFAULT 5000 CHECK(max_training_samples BETWEEN 64 AND 100000),
 min_training_interval_seconds integer NOT NULL DEFAULT 3600 CHECK(min_training_interval_seconds>=0),
 last_training_at timestamptz,
 last_sample_id bigint NOT NULL DEFAULT 0, backfill_after jsonb, backfill_done boolean NOT NULL DEFAULT false)""",
"INSERT INTO simulation_learning_policy(name,train_before) VALUES('default','2026-01-01T00:00:00Z')",
"""CREATE TABLE simulation_learning_outbox(
 id bigserial UNIQUE, source text NOT NULL, source_key text NOT NULL, revision text NOT NULL,
 payload jsonb, cursor integer NOT NULL DEFAULT 0, status text NOT NULL DEFAULT 'PENDING',
 inserted integer NOT NULL DEFAULT 0, rejected integer NOT NULL DEFAULT 0,
 created_at timestamptz NOT NULL DEFAULT now(), completed_at timestamptz,
 PRIMARY KEY(source,source_key,revision))""",
"CREATE INDEX simulation_learning_pending ON simulation_learning_outbox(created_at) WHERE status='PENDING'",
"""CREATE FUNCTION simulation_journal_key(s text,v text,t timestamptz,l bigint,i text,r text)
 RETURNS text LANGUAGE sql IMMUTABLE AS $$ SELECT jsonb_build_array(s,v,
 (extract(epoch FROM t)*1000)::bigint,l,i,r)::text $$""",
"""CREATE FUNCTION simulation_journal_feedback() RETURNS trigger LANGUAGE plpgsql SET timezone='UTC' AS $$
 DECLARE entry_key text; fingerprint text;
 BEGIN
 IF EXISTS(
   SELECT 1 FROM simulation_learning_policy WHERE name='default' AND enabled
   AND NEW.entry_ts<train_before) THEN
   entry_key:=simulation_journal_key(NEW.symbol,NEW.variant,NEW.entry_ts,
     NEW.level_id,NEW.strategy_id,NEW.strategy_version);
   fingerprint:=md5(to_jsonb(NEW)::text);
   IF COALESCE((SELECT left(revision,32) FROM simulation_learning_outbox
     WHERE source='STRATEGY_JOURNAL' AND source_key=entry_key ORDER BY id DESC LIMIT 1),'')<>fingerprint THEN
     INSERT INTO simulation_learning_outbox(source,source_key,revision,payload)
     VALUES('STRATEGY_JOURNAL',entry_key,
       fingerprint||':'||nextval('simulation_learning_outbox_id_seq')::text,to_jsonb(NEW));
   END IF;
 END IF;
 RETURN NEW;
 END $$""",
"""CREATE TRIGGER strategy_journal_learning AFTER INSERT OR UPDATE ON strategy_journal_trades
 FOR EACH ROW EXECUTE FUNCTION simulation_journal_feedback()""",
"""CREATE UNIQUE INDEX simulation_learning_snapshot_key ON dataset_snapshots((criteria->>'feedback_key'))
 WHERE purpose='SIMULATION_RESEARCH' AND status<>'FAILED'""",
]

POLICY_SCHEMA = [
"""CREATE FUNCTION simulation_learning_policy_changed() RETURNS trigger LANGUAGE plpgsql AS $$
 BEGIN
 IF NEW.train_before IS DISTINCT FROM OLD.train_before THEN
   NEW.backfill_after:=NULL;
   NEW.backfill_done:=false;
 END IF;
 RETURN NEW;
 END $$""",
"""CREATE TRIGGER simulation_learning_policy_backfill BEFORE UPDATE ON simulation_learning_policy
 FOR EACH ROW EXECUTE FUNCTION simulation_learning_policy_changed()""",
]


def _doc(v):
    return json.loads(v) if isinstance(v, str) else v


def _time(v):
    if isinstance(v, str):
        v = datetime.fromisoformat(v.replace('Z', '+00:00'))
    if not isinstance(v, datetime) or v.tzinfo is None:
        raise ValueError('aware timestamp required')
    return v.astimezone(timezone.utc)


def _sample(symbol, side, entry, end, price, notional, net, cutoff, extra=None, feature_time=None):
    try:
        entry, end, cutoff = _time(entry), _time(end), _time(cutoff)
        ft = _time(feature_time) if feature_time is not None else entry
        price, notional, net = float(price), float(notional), float(net)
        if not (ft <= entry <= end < cutoff and price > 0 and notional > 0):
            return None
        if not all(math.isfinite(x) for x in (price, notional, net)):
            return None
        direction = 1 if side in ('long', 'buy') else -1 if side in ('short', 'sell') else 0
        if not direction:
            return None
        features = {'direction': direction, 'entry_price': price}
        for key, value in (extra or {}).items():
            if value is not None and type(value) in (int, float) and math.isfinite(value):
                features[key] = value
        value = net/notional*10_000
        if not math.isfinite(value):
            return None
        return dict(symbol=symbol,feature_ts=ft,event_ts=entry,label_end_ts=end,features=features,
                    target={TARGET:value},split_group=f'simulation:{symbol}:{entry.isoformat()}')
    except (ValueError,TypeError,OverflowError):
        return None


def journal_sample(row, cutoff):
    if row.get('exit_reason') == 'END':
        return None  # censored mark-to-market positions are not closed outcomes
    extras = {k: row.get(k) for k in ('level_price','vol_24h','trend_7d','take_profit','stop_loss')}
    if row.get('strategy_id'):
        extras['strategy:'+str(row['strategy_id'])[:100]]=1
    return _sample(row.get('symbol'),row.get('direction'),row.get('entry_ts'),row.get('exit_ts'),
                   row.get('entry_price'),row.get('notional'),row.get('net_pnl'),cutoff,extras)


def research_sample(row, cutoff):
    try:
        stamp = lambda k: datetime.fromtimestamp(row[k]/1000, timezone.utc)
        return _sample(row.get('symbol'),row.get('side'),stamp('entry_t'),stamp('exit_t'),
                       row.get('entry_price'),row.get('entry_notional',row.get('notional')),
                       row.get('net_pnl'),cutoff,row.get('entry_features'),stamp('signal_t'))
    except (KeyError,ValueError,TypeError,OverflowError):
        return None


async def enqueue_research(con, eid, result, *, version=None, spec_sha=None):
    rows = result.get('learning_samples')
    if rows is None:
        return  # old result previews are not a complete learning export
    if type(rows) is not list:
        raise ValueError('invalid learning export')
    if version is None:
        record = await con.fetchrow('SELECT data_version,spec_sha256 FROM research_experiments WHERE experiment_id=$1',eid)
        version = _doc(record['data_version']);spec_sha=record['spec_sha256']
    for at in range(0,len(rows),MAX_PACKET):
        payload = json.dumps({'trades':rows[at:at+MAX_PACKET],'start_ms':version['start_ms'],
                             'holdout_start_ms':version['holdout_start_ms'],'spec_sha256':spec_sha},
                             allow_nan=False,sort_keys=True,separators=(',',':'))
        await con.execute("""INSERT INTO simulation_learning_outbox(source,source_key,revision,payload)
            VALUES('RESEARCH_EXPERIMENT',$1,md5($2),$2::jsonb) ON CONFLICT DO NOTHING""",eid+':'+str(at),payload)


class SimulationLearning:
    def __init__(self, pool, batch_size=256):
        self.pool,self.batch_size = pool,max(1,min(1000,int(batch_size)))
        self.owner = 'simulation-learning:'+uuid.uuid4().hex
        self.last_run = 0.0
        self.state = {'state':'NOT_RUN'}

    async def _backfill(self):
        async with self.pool.acquire() as con:
            async with con.transaction():
                await con.execute("SET LOCAL TIME ZONE 'UTC'")
                p = await con.fetchrow("SELECT * FROM simulation_learning_policy WHERE name='default' FOR UPDATE")
                if p['backfill_done']:
                    return
                after = _doc(p['backfill_after']) or [None,None,None,None,None,None]
                after[2] = _time(after[2]) if after[2] else None
                rows = await con.fetch("""SELECT t.*,to_jsonb(t)::text AS payload,
                    simulation_journal_key(symbol,variant,entry_ts,level_id,strategy_id,strategy_version) AS key
                    FROM strategy_journal_trades t WHERE $1::text IS NULL OR
                    (symbol,variant,entry_ts,level_id,strategy_id,strategy_version)>
                    ($1::text,$2::text,$3::timestamptz,$4::bigint,$5::text,$6::text)
                    ORDER BY symbol,variant,entry_ts,level_id,strategy_id,strategy_version LIMIT $7 FOR SHARE OF t""",
                    *after,self.batch_size)
                for r in rows:
                    if r['exit_ts'] is not None and r['exit_ts'] < p['train_before'] and r['net_pnl'] is not None:
                        await con.execute("""INSERT INTO simulation_learning_outbox(source,source_key,revision,payload)
                            SELECT 'STRATEGY_JOURNAL',$1,md5($2),$2::jsonb
                            WHERE NOT EXISTS(SELECT 1 FROM simulation_learning_outbox
                                WHERE source='STRATEGY_JOURNAL' AND source_key=$1)
                            ON CONFLICT DO NOTHING""",r['key'],r['payload'])
                if rows:
                    r=rows[-1]
                    after=[r['symbol'],r['variant'],r['entry_ts'].isoformat(),r['level_id'],r['strategy_id'],r['strategy_version']]
                await con.execute("""UPDATE simulation_learning_policy SET backfill_after=$1::jsonb,backfill_done=$2
                    WHERE name='default'""",json.dumps(after,default=str),len(rows)<self.batch_size)

    async def run_once(self):
        from .ml_concurrency import acquire_service_lease
        if not await acquire_service_lease(self.pool,'simulation-learning',self.owner,120,{}):
            return {'state':'OBSERVING','inserted':0,'training_job':False}
        policy = await self.pool.fetchrow("SELECT * FROM simulation_learning_policy WHERE name='default'")
        if not policy or not policy['enabled']:
            return {'state':'DISABLED','inserted':0,'training_job':False}
        await self._backfill()
        inserted,rejected,left = 0,0,self.batch_size
        async with self.pool.acquire() as con:
            async with con.transaction():
                packets = await con.fetch("""SELECT * FROM simulation_learning_outbox WHERE status='PENDING'
                    ORDER BY id LIMIT $1 FOR UPDATE SKIP LOCKED""",self.batch_size)
                for packet in packets:
                    if left <= 0:
                        break
                    payload=_doc(packet['payload'])
                    trades=[payload] if packet['source']=='STRATEGY_JOURNAL' else payload['trades']
                    newer=await con.fetchval("""SELECT 1 FROM simulation_learning_outbox WHERE source=$1
                        AND source_key=$2 AND id>$3 LIMIT 1""",packet['source'],packet['source_key'],packet['id'])
                    if newer:
                        await con.execute("""UPDATE ml_event_samples SET quality_status='SUPERSEDED'
                            WHERE source=$1 AND source_entity=$2 AND source_revision=$3""",
                            packet['source'],packet['source_key'],packet['revision'])
                        await con.execute("""UPDATE simulation_learning_outbox SET status='SUPERSEDED',payload=NULL,
                            completed_at=now() WHERE id=$1""",packet['id'])
                        continue
                    await con.execute("""UPDATE ml_event_samples SET quality_status='SUPERSEDED'
                        WHERE source=$1 AND source_entity=$2 AND source_revision<>$3 AND quality_status='GOOD'""",
                        packet['source'],packet['source_key'],packet['revision'])
                    cutoff=policy['train_before']
                    if packet['source']=='RESEARCH_EXPERIMENT':
                        cutoff=min(cutoff,datetime.fromtimestamp(payload['holdout_start_ms']/1000,timezone.utc))
                    first=int(packet['cursor']); end=min(len(trades),first+left)
                    count,bad=0,0
                    for i in range(first,end):
                        sample=(journal_sample if packet['source']=='STRATEGY_JOURNAL' else research_sample)(trades[i],cutoff)
                        if sample is not None and packet['source']=='RESEARCH_EXPERIMENT' and trades[i]['entry_t']<payload['start_ms']:
                            sample=None
                        if sample is None:
                            bad+=1
                            continue
                        if packet['source']=='RESEARCH_EXPERIMENT':
                            sample['features']['strategy:'+payload['spec_sha256']]=1
                        key=packet['source_key']+':'+str(i)
                        await con.execute("""UPDATE ml_event_samples SET quality_status='SUPERSEDED'
                            WHERE source=$1 AND source_key=$2 AND source_revision<>$3 AND quality_status='GOOD'""",
                            packet['source'],key,packet['revision'])
                        provenance={'source_key':packet['source_key'],'revision':packet['revision'],
                                    'train_before':cutoff.isoformat(),'research_only':True,'trading_authorized':False}
                        tag=await con.execute("""INSERT INTO ml_event_samples(symbol,sample_type,feature_ts,event_ts,
                            features,target,target_ready,quality_status,split_group,label_end_ts,source,source_key,
                            source_revision,provenance,source_entity) VALUES($1,'SIMULATION_OUTCOME',$2,$3,$4::jsonb,$5::jsonb,
                            true,'GOOD',$6,$7,$8,$9,$10,$11::jsonb,$12) ON CONFLICT DO NOTHING""",
                            sample['symbol'],sample['feature_ts'],sample['event_ts'],json.dumps(sample['features']),
                            json.dumps(sample['target']),sample['split_group'],sample['label_end_ts'],packet['source'],
                            key,packet['revision'],json.dumps(provenance),packet['source_key'])
                        count+=tag.endswith(' 1')
                    done=end==len(trades)
                    await con.execute("""UPDATE simulation_learning_outbox SET cursor=$4,inserted=inserted+$5,
                        rejected=rejected+$6,status=CASE WHEN $7 THEN 'DONE' ELSE 'PENDING' END,
                        payload=CASE WHEN $7 THEN NULL ELSE payload END,completed_at=CASE WHEN $7 THEN now() END
                        WHERE source=$1 AND source_key=$2 AND revision=$3""",packet['source'],packet['source_key'],
                        packet['revision'],end,count,bad,done)
                    inserted+=count;rejected+=bad;left-=end-first
        job=await self._snapshot(policy)
        self.last_run=time.monotonic()
        self.state={'state':'OK','inserted':inserted,'rejected':rejected,'training_job':job}
        return self.state

    async def _snapshot(self, policy):
        from .ml_dataset_builder import DatasetBuilder
        from .ml_lifecycle_reconciler import _enqueue_once
        if policy['last_training_at'] is not None and (datetime.now(timezone.utc)-policy['last_training_at']).total_seconds()<policy['min_training_interval_seconds']:
            return False
        if await self.pool.fetchval("""SELECT 1 FROM ml_jobs WHERE job_type='train'
            AND status IN ('queued','assigned','running') AND payload->>'research_only'='true' LIMIT 1"""):
            return False
        row=await self.pool.fetchrow("""SELECT count(*) AS n,max(sample_id) AS high FROM ml_event_samples
            WHERE source=ANY($1::text[]) AND quality_status='GOOD' AND sample_id>$2
            AND label_end_ts<$3""",list(SOURCES),policy['last_sample_id'],policy['train_before'])
        if row['n'] < policy['min_new_samples']:
            return False
        high=int(row['high']); key=f"simulation-feedback:{high}"
        await self.pool.execute("""UPDATE dataset_snapshots SET status='FAILED' WHERE purpose=$1
            AND criteria->>'feedback_key'=$2 AND status='BUILDING' AND created_at<now()-interval '10 minutes'""",PURPOSE,key)
        ds=await self.pool.fetchrow("SELECT id,status FROM dataset_snapshots WHERE purpose=$1 AND criteria->>'feedback_key'=$2 AND status<>'FAILED'",PURPOSE,key)
        low=await self.pool.fetchval("""SELECT min(sample_id) FROM (SELECT sample_id FROM ml_event_samples
            WHERE source=ANY($1::text[]) AND quality_status='GOOD' AND sample_id<=$2
            AND label_end_ts<$4 ORDER BY sample_id DESC LIMIT $3) s""",list(SOURCES),high,
            policy['max_training_samples'],policy['train_before'])
        criteria={'sources':list(SOURCES),'feedback_key':key,'sample_id_max':high,'sample_id_min':int(low),
                  'target_key':TARGET,'backend':'lightgbm'}
        if ds is None:
            made=await DatasetBuilder(self.pool).build(PURPOSE,'simulation-learning',policy['train_before'],criteria)
            dataset=uuid.UUID(made['id'])
        elif ds['status']=='READY':
            dataset=ds['id']
        else:
            return False
        created=await _enqueue_once(self.pool,'train',{'dataset_id':str(dataset),'backend':'lightgbm',
            'threads':1,'ram_limit_mb':512,'timeout_seconds':900,'research_only':True,
            'hyperparameters':{'target_key':TARGET,'n_estimators':50,'max_depth':4}},f'train:{dataset}')
        await self.pool.execute("UPDATE simulation_learning_policy SET last_sample_id=GREATEST(last_sample_id,$1),last_training_at=now() WHERE name='default'",high)
        return bool(created)
