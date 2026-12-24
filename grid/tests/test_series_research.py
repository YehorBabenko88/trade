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
