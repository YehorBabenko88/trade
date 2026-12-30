"""Bounded, durable feedback from simulated trades to research-only ML jobs.

Simulated returns are labels, never entry features or live qualification.
The initial cutoff preserves the archive audit's sealed 2026 period.

The journal holds more than ten million closed trades. Copying each of them one
by one would take weeks and a model of the newest samples would see one strategy
only. Every (strategy, version, symbol) therefore gives the SAME number of its
trades, drawn by a hash of the trade's key: the draw is spread evenly over
its variants and years and is repeated only when that journal changed. The model
of ALL trades is ``math/scripts/strategy_audit/run_learning.py``.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from datetime import datetime, timedelta, timezone

SOURCES = ('STRATEGY_JOURNAL', 'RESEARCH_EXPERIMENT')
TARGET = 'simulated_net_return_bps'
PURPOSE = 'SIMULATION_RESEARCH'
MAX_PACKET = 20_000
DRAW_TIMEOUT = 300                     # seconds: one ordered pass over the trades of one strategy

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

SAMPLING_SCHEMA = [
"DROP TRIGGER IF EXISTS strategy_journal_learning ON strategy_journal_trades",
"DROP FUNCTION IF EXISTS simulation_journal_feedback()",
"""CREATE TABLE simulation_learning_journal(
 strategy_id text NOT NULL, strategy_version text NOT NULL, symbol text NOT NULL,
 mark text NOT NULL, samples integer NOT NULL, sampled_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(strategy_id,strategy_version,symbol))""",
"ALTER TABLE simulation_learning_policy ADD COLUMN samples_per_strategy integer NOT NULL DEFAULT 2500 CHECK(samples_per_strategy BETWEEN 1 AND 20000)",
"UPDATE simulation_learning_policy SET max_training_samples=100000",
"UPDATE simulation_learning_outbox SET status='SUPERSEDED',payload=NULL,completed_at=now() WHERE source='STRATEGY_JOURNAL' AND status='PENDING'",
"UPDATE ml_event_samples SET quality_status='SUPERSEDED' WHERE source='STRATEGY_JOURNAL' AND quality_status='GOOD'",
"""CREATE OR REPLACE FUNCTION simulation_learning_policy_changed() RETURNS trigger LANGUAGE plpgsql AS $$
 BEGIN
 IF NEW.train_before IS DISTINCT FROM OLD.train_before THEN
   DELETE FROM simulation_learning_journal;
 END IF;
 RETURN NEW;
 END $$""",
]

# Every strategy of the journal by its index, without reading its trades.
JOURNALS = """WITH RECURSIVE k AS (
 (SELECT strategy_id,strategy_version,symbol FROM strategy_journal_trades
  ORDER BY strategy_id,strategy_version,symbol LIMIT 1)
 UNION ALL
 SELECT n.* FROM k, LATERAL (SELECT t.strategy_id,t.strategy_version,t.symbol FROM strategy_journal_trades t
  WHERE (t.strategy_id,t.strategy_version,t.symbol)>(k.strategy_id,k.strategy_version,k.symbol)
  ORDER BY t.strategy_id,t.strategy_version,t.symbol LIMIT 1) n)
 SELECT k.*,s.first_ts,s.through,s.updated_at,j.mark FROM k
 LEFT JOIN strategy_journal_state s USING(strategy_id,strategy_version,symbol)
 LEFT JOIN simulation_learning_journal j USING(strategy_id,strategy_version,symbol)"""

# A strategy without a stop closes its winners and keeps its losers: learning from closed trades only would teach that it
# never loses. Every trade is therefore judged at its exit or after this time at the market, and is drawn when that is over.
HORIZON = timedelta(days=30)
# These journals write the exit level of an order after the exit: which one is there tells the result.
EXITS_KNOWN_AFTERWARDS = ('grid_baskets',)
# Made of other strategies' trades, chosen by their results: learning from them would feed on itself.
DERIVED = ('moving_exits','learned_filter')

DRAW = """SELECT t.*,simulation_journal_key(t.symbol,t.variant,t.entry_ts,t.level_id,t.strategy_id,t.strategy_version) AS key,
 d.detail->'values' AS known,c.close AS horizon_close FROM (SELECT * FROM strategy_journal_trades
 WHERE strategy_id=$1 AND strategy_version=$2 AND symbol=$3 AND entry_ts<$4::timestamptz-interval '30 days'
 AND exit_ts IS NOT NULL AND net_pnl IS NOT NULL
 ORDER BY hashtextextended(variant||':'||level_id||':'||extract(epoch FROM entry_ts),0),variant,level_id,entry_ts LIMIT $5) t
 LEFT JOIN strategy_signal_details d ON d.symbol=t.symbol AND d.strategy_id=t.strategy_id
 AND d.strategy_version=t.strategy_version AND d.signal_id=t.level_id
 LEFT JOIN LATERAL (SELECT close FROM candles_1m WHERE symbol=t.symbol AND ts<t.entry_ts+interval '30 days'
 AND ts>=t.entry_ts+interval '29 days' ORDER BY ts DESC LIMIT 1) c ON t.exit_ts>t.entry_ts+interval '30 days'"""


def journal_mark(row, cutoff, walked, now=None):
    """Changes exactly when the trades before the cutoff may have changed.

    A walked journal only appends, a published one changes with its publication.
    A journal that is still filled from the archive is drawn again every week."""
    state=f"{cutoff.isoformat()}|{row['first_ts']}"
    if row['updated_at'] is None or (walked and row['through']<cutoff):
        return state+'|week '+'-'.join(map(str,(now or datetime.now(timezone.utc)).isocalendar()[:2]))
    return state if walked else state+f"|{row['updated_at']}"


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
        side = str(side).lower()                     # the journal stores LONG / SHORT
        direction = 1 if side in ('long', 'buy') else -1 if side in ('short', 'sell') else 0
        if not direction:
            return None
        features = {'direction': direction}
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


def _at_horizon(row, until):
    """The trade valued at the market when the horizon is over, with the share of its costs up to then."""
    entry,notional=float(row['entry_price']),float(row['notional'])
    way={'long':1,'short':-1}[str(row['direction']).lower()]
    costs=float(row['gross_pnl'])-float(row['net_pnl'])
    held=HORIZON/(_time(row['exit_ts'])-_time(row['entry_ts']))
    gross=way*(float(row['horizon_close'])/entry-1)*notional
    return {**row,'exit_ts':until,'net_pnl':gross-costs*held}


def journal_sample(row, cutoff):
    try:
        until=_time(row['entry_ts'])+HORIZON
        if _time(row['exit_ts'])>until:
            row=_at_horizon(row,until)
        elif row.get('exit_reason') == 'END':
            return None  # the data ended before the outcome or the horizon
    except (KeyError,ValueError,TypeError,ZeroDivisionError):
        return None
    # Distances, not prices: a price would tell the model the year instead of the situation.
    extras = {k: row.get(k) for k in ('vol_24h','trend_7d')}
    try:
        for name in ('level_price','take_profit','stop_loss'):
            if name!='level_price' and row.get('strategy_id') in EXITS_KNOWN_AFTERWARDS:
                continue
            if row.get(name) is not None:
                extras[name+'_distance_bps'] = (float(row[name])/float(row['entry_price'])-1)*10_000
    except (KeyError,TypeError,ValueError,ZeroDivisionError):
        return None
    for name, value in (_doc(row.get('known')) or {}).items():
        extras['entry:'+str(name)[:100]] = value
    if row.get('strategy_id'):
        extras['strategy:'+str(row['strategy_id'])[:100]]=1
    # The outcome counts from the end of the horizon on, however early it was: near a border the early ones are the winners.
    return _sample(row.get('symbol'),row.get('direction'),row.get('entry_ts'),until,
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

    async def _sample_journal(self, policy):
        """Draws the trades of ONE journal that changed; the others wait for the next passes."""
        from .strategy_journal import WALKED
        cutoff=policy['train_before']
        for row in await self.pool.fetch(JOURNALS):
            if row['strategy_id'] in DERIVED:
                continue
            key=(row['strategy_id'],row['strategy_version'],row['symbol'])
            mark=journal_mark(row,cutoff,key[:2] in WALKED)
            if mark!=row['mark']:
                break
        else:
            return 0,0
        entity=json.dumps(key);revision=hashlib.sha256(mark.encode()).hexdigest()
        async with self.pool.acquire() as con:
            async with con.transaction():
                rows=await con.fetch(DRAW,*key,cutoff,policy['samples_per_strategy'],timeout=DRAW_TIMEOUT)
                samples=[]
                for r in rows:
                    sample=journal_sample(dict(r),cutoff)
                    if sample is None:
                        continue
                    provenance={'source_key':r['key'],'revision':revision,'train_before':cutoff.isoformat(),
                                'research_only':True,'trading_authorized':False}
                    samples.append((sample['symbol'],sample['feature_ts'],sample['event_ts'],json.dumps(sample['features']),
                        json.dumps(sample['target']),sample['split_group'],sample['label_end_ts'],r['key'],
                        revision,json.dumps(provenance),entity))
                await con.execute("""UPDATE ml_event_samples SET quality_status='SUPERSEDED'
                    WHERE source='STRATEGY_JOURNAL' AND source_entity=$1 AND quality_status='GOOD'""",entity)
                await con.executemany("""INSERT INTO ml_event_samples(symbol,sample_type,feature_ts,event_ts,features,target,
                    target_ready,quality_status,split_group,label_end_ts,source,source_key,source_revision,provenance,source_entity)
                    VALUES($1,'SIMULATION_OUTCOME',$2,$3,$4::jsonb,$5::jsonb,true,'GOOD',$6,$7,'STRATEGY_JOURNAL',$8,$9,$10::jsonb,$11)
                    ON CONFLICT(source,source_key,source_revision) WHERE source_key IS NOT NULL
                    DO UPDATE SET quality_status='GOOD',features=EXCLUDED.features,target=EXCLUDED.target,
                    label_end_ts=EXCLUDED.label_end_ts""",samples,timeout=DRAW_TIMEOUT)
                await con.execute("""INSERT INTO simulation_learning_journal(strategy_id,strategy_version,symbol,mark,samples)
                    VALUES($1,$2,$3,$4,$5) ON CONFLICT(strategy_id,strategy_version,symbol)
                    DO UPDATE SET mark=EXCLUDED.mark,samples=EXCLUDED.samples,sampled_at=now()""",*key,mark,len(samples))
        return len(samples),len(rows)-len(samples)

    async def run_once(self):
        from .ml_concurrency import acquire_service_lease
        if not await acquire_service_lease(self.pool,'simulation-learning',self.owner,DRAW_TIMEOUT+60,{}):
            return {'state':'OBSERVING','inserted':0,'training_job':False}
        policy = await self.pool.fetchrow("SELECT * FROM simulation_learning_policy WHERE name='default'")
        if not policy or not policy['enabled']:
            return {'state':'DISABLED','inserted':0,'training_job':False}
        drawn,dropped = await self._sample_journal(policy)
        inserted,rejected,left = drawn,dropped,self.batch_size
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
            'threads':1,'ram_limit_mb':2048,'timeout_seconds':900,'research_only':True,
            'hyperparameters':{'target_key':TARGET,'n_estimators':50,'max_depth':4}},f'train:{dataset}')
        await self.pool.execute("UPDATE simulation_learning_policy SET last_sample_id=GREATEST(last_sample_id,$1),last_training_at=now() WHERE name='default'",high)
        return bool(created)
