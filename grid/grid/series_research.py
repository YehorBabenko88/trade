"""One bounded price-research job per pass; Math owns every computation."""
import asyncio,json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta,timezone
from . import minute_source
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

WINDOW_MINUTES=10080
# Wall-clock bound of one composition. The computation runs in this object's
# single worker thread; a thread cannot be killed, so on timeout the pass is
# abandoned (nothing is written) and no new composition starts until the
# worker is free again: at most one runaway computation exists per process.
COMPOSE_TIMEOUT_SECONDS=300
CPU_SAMPLE_SECONDS=0.2


class SeriesResearch:
    def __init__(self,pool,timeout_seconds=COMPOSE_TIMEOUT_SECONDS):
        self.pool=pool;self.cursor='';self.ready=False
        self.timeout=float(timeout_seconds)
        self.executor=ThreadPoolExecutor(max_workers=1,thread_name_prefix='series-composition')
        self.running=None  # future of the composition in flight

    async def _resources_busy(self,policy):
        import psutil
        # psutil.cpu_percent(interval=None) compares with the previous call and
        # returns 0.0 the first time; measure over a short interval instead.
        cpu=await asyncio.to_thread(psutil.cpu_percent,CPU_SAMPLE_SECONDS)
        return cpu>=policy['cpu_limit'] or psutil.virtual_memory().percent>=policy['ram_limit']

    async def _read(self):
        """Under the fleet lock: pick the symbol, fix the window, read the histories.

        Returns a result dict (nothing to compute) or (symbol, as_of, histories)."""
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
                # The window ends at the newest *stored* closed minute (grid.minute_source),
                # not at the wall clock: a minute that is not written yet is never part of it.
                closed=datetime.now(timezone.utc).replace(second=0,microsecond=0)-timedelta(minutes=1)
                end=await con.fetchval(minute_source.LATEST_SQL,symbol,closed)
                if end is None:return {'state':'NO_DATA','symbol':symbol}
                as_of=int((end+timedelta(minutes=1)).timestamp()*1000)
                # Restart/repeated passes cannot re-run the same closed window.
                if await con.fetchval('SELECT EXISTS(SELECT 1 FROM scientific_composition_runs WHERE symbol=$1 AND as_of_ms=$2)',symbol,as_of):return {'state':'CACHED'}
                peer=await con.fetchval("SELECT symbol FROM instruments WHERE status IN ('Trading','ACTIVE') AND symbol<>$1 ORDER BY symbol LIMIT 1",symbol)
                histories=[]
                start=int((end-timedelta(minutes=WINDOW_MINUTES-1)).timestamp()*1000)
                async with con.transaction(isolation='repeatable_read',readonly=True):
                    for s in (symbol,peer):
                        if s is not None:histories.append(await build_market_history(con,s,start,int(end.timestamp()*1000)))
                return symbol,as_of,histories
            finally:await con.execute('SELECT pg_advisory_unlock($1)',LOCK)

    async def _compose(self,request):
        from market_compute_api import compose_price_series
        loop=asyncio.get_running_loop()
        self.running=loop.run_in_executor(self.executor,compose_price_series,request)
        try:
            return await asyncio.wait_for(asyncio.shield(self.running),self.timeout)
        except asyncio.TimeoutError:
            return None

    async def _write(self,symbol,as_of,result):
        async with self.pool.acquire() as con:
            if not await con.fetchval('SELECT pg_try_advisory_lock($1)',LOCK):return {'state':'BUSY'}
            try:
                async with con.transaction():
                    inserted=await con.fetchval("""INSERT INTO scientific_composition_runs(run_id,symbol,as_of_ms,result)
                      VALUES($1,$2,$3,$4::jsonb) ON CONFLICT DO NOTHING RETURNING true""",
                      result['run_id'],symbol,as_of,json.dumps(result,allow_nan=False))
                    if not inserted:return {'state':'CACHED'}  # this window was stored meanwhile
                    for run in result['runs']:
                        if run['status']!='OOS_RESEARCH_CANDIDATE':continue
                        await register_hypothesis(con,HypothesisSpec('series-composition-v1',run['selected_method'],
                            {'1m':60000,'5m':300000,'15m':900000,'1h':3600000}[run['timeframe']],1,'series-composition-v1',
                            {'timeframe':run['timeframe'],'method':run['selected_method'],'window':result['parameters']['window']}))
                    # Research previews have a separate bounded lifetime; no
                    # qualified evidence or immutable provenance is deleted.
                    await con.execute("""DELETE FROM scientific_composition_runs WHERE symbol=$1 AND run_id IN (
                      SELECT run_id FROM scientific_composition_runs WHERE symbol=$1
                      ORDER BY as_of_ms DESC OFFSET 64)""",symbol)
                    await con.execute("""DELETE FROM scientific_composition_runs WHERE run_id IN (
                      SELECT run_id FROM scientific_composition_runs ORDER BY created_at DESC OFFSET 4096 LIMIT 256)""")
                return {'state':'COMPUTED','run_id':result['run_id'],'symbol':symbol}
            finally:await con.execute('SELECT pg_advisory_unlock($1)',LOCK)

    async def run_once(self):
        if not settings.scientific_composition_enabled:return {'state':'DISABLED'}
        allowed,reasons=await background_work_allowed(self.pool)
        if not allowed:return {'state':'PAUSED','reasons':reasons}
        policy=(await runtime_policy.read(self.pool))['policy']
        if not runtime_policy.allows(policy):return {'state':'PAUSED','reasons':['schedule']}
        if policy['enabled'] and await self._resources_busy(policy):
            return {'state':'PAUSED','reasons':['policy_resources']}
        if self.running is not None and not self.running.done():
            return {'state':'BUSY','reasons':['composition_running']}
        read=await self._read()
        if isinstance(read,dict):return read
        symbol,as_of,histories=read
        # The lock and the pool connection are released while Math computes.
        result=await self._compose({'schema':'math.series.composition.v1','histories':histories,'as_of_ms':as_of,
                                    'parameters':{'timeframes':['1m','5m','15m','1h']}})
        if result is None:return {'state':'TIMEOUT','symbol':symbol,'timeout_seconds':self.timeout}
        # A pause that began during the computation stops the write too.
        allowed,reasons=await background_work_allowed(self.pool)
        if not allowed:return {'state':'PAUSED','reasons':reasons}
        return await self._write(symbol,as_of,result)

async def latest(pool,symbol):
    async with pool.acquire() as con:
        if not await con.fetchval("SELECT to_regclass('scientific_composition_runs')"):return None
        raw=await con.fetchval('SELECT result FROM scientific_composition_runs WHERE symbol=$1 ORDER BY as_of_ms DESC LIMIT 1',symbol)
    return json.loads(raw) if isinstance(raw,str) else raw
