import json,math
from datetime import datetime,timedelta,timezone
from test_history_analysis import env

def test_real_trading_instruments_flow_into_durable_compositions(env,monkeypatch):
    from grid import series_research as owner
    from grid.instrument_lifecycle import ensure_instrument_schema
    loop,pool=env;end=datetime(2026,1,2,tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls,*args):return end
    async def allowed(*args):return True,[]
    monkeypatch.setattr(owner,'datetime',Clock)
    monkeypatch.setattr(owner,'background_work_allowed',allowed)
    async def scenario():
        await ensure_instrument_schema(pool)
        for symbol in ('BTCUSDT','ETHUSDT'):
            await pool.execute("INSERT INTO instruments(symbol,status) VALUES($1,'Trading')",symbol)
            rows=[];price=100
            for i in range(480):
                opening=price;price*=math.exp(.001*math.sin(i/6))
                rows.append((symbol,end-timedelta(minutes=480-i),str(opening),str(max(opening,price)*1.001),
                             str(min(opening,price)*.999),str(price)))
            await pool.executemany('''INSERT INTO ohlcv_1m(symbol,ts,open,high,low,close,volume)
              VALUES($1,$2,$3::text::numeric,$4::text::numeric,$5::text::numeric,$6::text::numeric,1)''',rows)
        result=await owner.SeriesResearch(pool).run_once()
        assert result['state']=='COMPUTED'
        stored=await owner.latest(pool,'BTCUSDT')
        assert stored['schema']=='math.series.composition.result.v1'
        assert len(stored['runs'])==8 and stored['execution_authority'] is False
        assert (await owner.SeriesResearch(pool).run_once())['state']=='CACHED'
        assert await pool.fetchval('SELECT count(*) FROM scientific_composition_runs')==1
    loop.run_until_complete(scenario())

def test_composition_does_no_work_when_resource_gate_pauses(monkeypatch):
    import asyncio
    from grid import series_research as owner
    async def paused(*args):return False,['runtime_gate']
    monkeypatch.setattr(owner,'background_work_allowed',paused)
    assert asyncio.run(owner.SeriesResearch(None).run_once())['state']=='PAUSED'


def _seed(pool, end, minutes=480, symbols=('BTCUSDT','ETHUSDT')):
    async def go():
        from grid.instrument_lifecycle import ensure_instrument_schema
        await ensure_instrument_schema(pool)
        for symbol in symbols:
            await pool.execute("INSERT INTO instruments(symbol,status) VALUES($1,'Trading')",symbol)
            rows=[];price=100
            for i in range(minutes):
                opening=price;price*=math.exp(.001*math.sin(i/6))
                rows.append((symbol,end-timedelta(minutes=minutes-i),str(opening),str(max(opening,price)*1.001),
                             str(min(opening,price)*.999),str(price)))
            await pool.executemany('''INSERT INTO ohlcv_1m(symbol,ts,open,high,low,close,volume)
              VALUES($1,$2,$3::text::numeric,$4::text::numeric,$5::text::numeric,$6::text::numeric,1)''',rows)
    return go()


def _clock(owner,monkeypatch,now):
    class Clock(datetime):
        @classmethod
        def now(cls,*args):return now
    async def allowed(*args):return True,[]
    monkeypatch.setattr(owner,'datetime',Clock)
    monkeypatch.setattr(owner,'background_work_allowed',allowed)


def test_window_ends_at_the_last_stored_minute_not_the_wall_clock(env,monkeypatch):
    """G-1: ten minutes not written yet are not part of the window."""
    from grid import series_research as owner
    loop,pool=env;stored_end=datetime(2026,1,2,tzinfo=timezone.utc)
    _clock(owner,monkeypatch,stored_end+timedelta(minutes=10))
    seen={}
    import market_compute_api
    real=market_compute_api.compose_price_series
    def spy(request):
        seen['as_of']=request['as_of_ms'];seen['ends']=[h['end_ms'] for h in request['histories']]
        return real(request)
    monkeypatch.setattr(market_compute_api,'compose_price_series',spy)
    loop.run_until_complete(_seed(pool,stored_end))
    result=loop.run_until_complete(owner.SeriesResearch(pool).run_once())
    assert result['state']=='COMPUTED'
    last=int((stored_end-timedelta(minutes=1)).timestamp()*1000)
    assert seen=={'as_of':last+60000,'ends':[last,last]}
    assert loop.run_until_complete(pool.fetchval('SELECT as_of_ms FROM scientific_composition_runs'))==last+60000


def test_composition_timeout_releases_lock_and_connection_and_blocks_reentry(env,monkeypatch):
    """G-1: Math runs in a worker with a deadline; the lock and the pool
    connection are not held while it computes; a timed-out run writes nothing."""
    import threading
    from grid import series_research as owner
    loop,pool=env;end=datetime(2026,1,2,tzinfo=timezone.utc)
    _clock(owner,monkeypatch,end)
    loop.run_until_complete(_seed(pool,end,minutes=60))
    import market_compute_api
    release=threading.Event();started=threading.Event();held=[]
    def slow(request):
        started.set()
        release.wait(10)
        return {'run_id':'x','runs':[],'parameters':{'window':1}}
    monkeypatch.setattr(market_compute_api,'compose_price_series',slow)
    research=owner.SeriesResearch(pool,timeout_seconds=0.3)

    async def scenario():
        task=asyncio.ensure_future(research.run_once())
        while not started.is_set():await asyncio.sleep(0.01)
        # While Math computes: the fleet lock is free and the pool can serve.
        async with pool.acquire() as con:
            held.append(await con.fetchval('SELECT pg_try_advisory_lock($1)',owner.LOCK))
            await con.execute('SELECT pg_advisory_unlock($1)',owner.LOCK)
        first=await task
        second=await research.run_once()  # the worker is still busy
        release.set()
        while not research.running.done():await asyncio.sleep(0.01)
        return first,second
    import asyncio
    first,second=loop.run_until_complete(scenario())
    assert held==[True]
    assert first['state']=='TIMEOUT' and second=={'state':'BUSY','reasons':['composition_running']}
    assert loop.run_until_complete(pool.fetchval('SELECT count(*) FROM scientific_composition_runs'))==0


def test_cpu_gate_measures_an_interval_instead_of_the_first_zero(monkeypatch):
    """G-1: psutil.cpu_percent(interval=None) is 0.0 on its first call."""
    import asyncio,psutil
    from types import SimpleNamespace
    from grid import series_research as owner
    calls=[]
    def cpu(interval=None):
        calls.append(interval);return 0.0 if interval is None else 97.0
    async def allowed(*args):return True,[]
    async def read(pool):return {'policy':{'enabled':True,'cpu_limit':80,'ram_limit':99}}
    monkeypatch.setattr(owner,'background_work_allowed',allowed)
    monkeypatch.setattr(owner.runtime_policy,'read',read)
    monkeypatch.setattr(owner.runtime_policy,'allows',lambda p:True)
    monkeypatch.setattr(psutil,'cpu_percent',cpu)
    monkeypatch.setattr(psutil,'virtual_memory',lambda:SimpleNamespace(percent=10))
    result=asyncio.run(owner.SeriesResearch(None).run_once())
    assert result=={'state':'PAUSED','reasons':['policy_resources']}
    assert calls==[owner.CPU_SAMPLE_SECONDS]
