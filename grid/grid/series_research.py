"""One bounded price-research job per pass; Math owns every computation."""
import asyncio,json
from datetime import datetime,timedelta,timezone
from .background_guard import background_work_allowed
from .compute_history import build_market_history
from .scientific_hypotheses import HypothesisSpec
from .scientific_memory import register_hypothesis
from . import runtime_policy
from .config import settings

SCHEMA=['''CREATE TABLE IF NOT EXISTS scientific_composition_runs(
 run_id text PRIMARY KEY,symbol text NOT NULL,as_of_ms bigint NOT NULL,
 result jsonb NOT NULL,created_at timestamptz NOT NULL DEFAULT now())''',
 '''CREATE INDEX IF NOT EXISTS composition_symbol_time_idx ON scientific_composition_runs(symbol,as_of_ms DESC)''']
LOCK=0x53524331

class SeriesResearch:
    def __init__(self,pool):self.pool=pool;self.cursor='';self.ready=False
    async def run_once(self):
        if not settings.scientific_composition_enabled:return {'state':'DISABLED'}
        allowed,reasons=await background_work_allowed(self.pool)
        if not allowed:return {'state':'PAUSED','reasons':reasons}
        policy=(await runtime_policy.read(self.pool))['policy']
        if not runtime_policy.allows(policy):return {'state':'PAUSED','reasons':['schedule']}
        if policy['enabled']:
            import psutil
            if psutil.cpu_percent(interval=None)>=policy['cpu_limit'] or psutil.virtual_memory().percent>=policy['ram_limit']:
                return {'state':'PAUSED','reasons':['policy_resources']}
        async with self.pool.acquire() as con:
            if not await con.fetchval('SELECT pg_try_advisory_lock($1)',LOCK):return {'state':'BUSY'}
            try:
                if not self.ready:
                    for sql in SCHEMA:await con.execute(sql)
                    self.ready=True
                symbol=await con.fetchval("SELECT symbol FROM instruments WHERE status IN ('Trading','ACTIVE') AND symbol>$1 ORDER BY symbol LIMIT 1",self.cursor)
                if symbol is None:
                    self.cursor=''
                    symbol=await con.fetchval("SELECT symbol FROM instruments WHERE status IN ('Trading','ACTIVE') ORDER BY symbol LIMIT 1")
                if symbol is None:return {'state':'NO_SYMBOLS'}
                self.cursor=symbol
                end=datetime.now(timezone.utc).replace(second=0,microsecond=0)-timedelta(minutes=1)
                as_of=int((end+timedelta(minutes=1)).timestamp()*1000)
                # Restart/repeated passes cannot re-run the same closed window.
                if await con.fetchval('SELECT EXISTS(SELECT 1 FROM scientific_composition_runs WHERE symbol=$1 AND as_of_ms=$2)',symbol,as_of):return {'state':'CACHED'}
                peer=await con.fetchval("SELECT symbol FROM instruments WHERE status IN ('Trading','ACTIVE') AND symbol<>$1 ORDER BY symbol LIMIT 1",symbol)
                histories=[]
                async with con.transaction(isolation='repeatable_read',readonly=True):
                    for s in (symbol,peer):
                        if s is not None:histories.append(await build_market_history(con,s,int((end-timedelta(minutes=10079)).timestamp()*1000),int(end.timestamp()*1000)))
                from market_compute_api import compose_price_series
                result=await asyncio.to_thread(compose_price_series,{
                    'schema':'math.series.composition.v1','histories':histories,'as_of_ms':as_of,
                    'parameters':{'timeframes':['1m','5m','15m','1h']}})
                async with con.transaction():
                    await con.execute('''INSERT INTO scientific_composition_runs(run_id,symbol,as_of_ms,result)
                      VALUES($1,$2,$3,$4::jsonb) ON CONFLICT DO NOTHING''',result['run_id'],symbol,as_of,json.dumps(result,allow_nan=False))
                    for run in result['runs']:
                        if run['status']!='OOS_RESEARCH_CANDIDATE':continue
                        await register_hypothesis(con,HypothesisSpec('series-composition-v1',run['selected_method'],
                            {'1m':60000,'5m':300000,'15m':900000,'1h':3600000}[run['timeframe']],1,'series-composition-v1',
                            {'timeframe':run['timeframe'],'method':run['selected_method'],'window':result['parameters']['window']}))
                    # Research previews have a separate bounded lifetime; no
                    # qualified evidence or immutable provenance is deleted.
                    await con.execute('''DELETE FROM scientific_composition_runs WHERE symbol=$1 AND run_id IN (
                      SELECT run_id FROM scientific_composition_runs WHERE symbol=$1
                      ORDER BY as_of_ms DESC OFFSET 64)''',symbol)
                    await con.execute('''DELETE FROM scientific_composition_runs WHERE run_id IN (
                      SELECT run_id FROM scientific_composition_runs ORDER BY created_at DESC OFFSET 4096 LIMIT 256)''')
                return {'state':'COMPUTED','run_id':result['run_id'],'symbol':symbol}
            finally:await con.execute('SELECT pg_advisory_unlock($1)',LOCK)

async def latest(pool,symbol):
    async with pool.acquire() as con:
        if not await con.fetchval("SELECT to_regclass('scientific_composition_runs')"):return None
        raw=await con.fetchval('SELECT result FROM scientific_composition_runs WHERE symbol=$1 ORDER BY as_of_ms DESC LIMIT 1',symbol)
    return json.loads(raw) if isinstance(raw,str) else raw
