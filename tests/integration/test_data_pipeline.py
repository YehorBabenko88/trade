"""Synthetic observations, native PostgreSQL, Grid ASGI and real Math HTTP.

Run explicitly with POSTGRES_DSN pointing to a disposable database. No exchange
access, orders, or claim of production source authenticity.
"""
import asyncio
import json
import os
from pathlib import Path
import sys
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest

ROOT=Path(__file__).resolve().parents[2]
for path in ('grid','math/python','terminan'):
    sys.path.insert(0,str(ROOT/path))


def test_persisted_grid_snapshot_reaches_math_and_terminal(monkeypatch):
    dsn=os.environ.get('POSTGRES_DSN')
    if not dsn:pytest.skip('disposable POSTGRES_DSN required')
    import asyncpg
    from fastapi import FastAPI,HTTPException
    from fastapi.testclient import TestClient
    from grid.market_api import build_router
    import math_service
    from terminan import data
    from terminan.paper import replay_paper

    schema='pipeline_lab_'+uuid.uuid4().hex
    now=datetime.now(timezone.utc)
    minute=now.replace(second=0,microsecond=0)-timedelta(minutes=1)
    trade={'id':'synthetic-one','t':int(now.timestamp()*1000),'p':'100','v':'1','side':'Buy'}
    async def setup():
        con=await asyncpg.connect(dsn)
        try:
            await con.execute(f'CREATE SCHEMA {schema}')
            await con.execute(f'SET search_path TO {schema}')
            await con.execute('''CREATE TABLE market_events(id bigserial,symbol text,event_ts timestamptz,event_type text,payload jsonb);
                CREATE TABLE candles_1m(symbol text,ts timestamptz,open numeric,high numeric,low numeric,close numeric,buy_volume numeric,sell_volume numeric,trade_count integer,
                  delta numeric,poc_price numeric,quality_status text NOT NULL DEFAULT 'GOOD',quality_reasons jsonb NOT NULL DEFAULT '[]');
                CREATE TABLE archive_compaction_manifests(symbol text,archive_date date,status text,derived_candles integer);
                CREATE TABLE footprint_1m(symbol text,ts timestamptz,price numeric,volume numeric);
                CREATE TABLE ohlcv_1m(symbol text,ts timestamptz,open numeric,high numeric,low numeric,close numeric,volume numeric,turnover numeric);
                CREATE TABLE derivatives_metrics(symbol text,ts timestamptz,open_interest numeric,funding_rate numeric,mark_price numeric,index_price numeric,extra jsonb);
                CREATE TABLE instruments(symbol text PRIMARY KEY,status text NOT NULL,tick_size numeric);
                INSERT INTO instruments VALUES('BTCUSDT','Trading',0.1);''')
            await con.execute("INSERT INTO candles_1m(symbol,ts,close,buy_volume,sell_volume,trade_count) VALUES ('BTCUSDT',$1,100,1,0,1)",minute)
            await con.execute("INSERT INTO footprint_1m VALUES ('BTCUSDT',$1,100,1)",minute)
            for i in range(60):
                await con.execute("INSERT INTO ohlcv_1m VALUES ('BTCUSDT',$1,100,101,99,100,1,100)",minute-timedelta(minutes=i))
            for kind,payload in [('public_trade_batch',{'trades':[trade]}),
                                 ('orderbook_snapshot',{'book':{'bids':[['99','2']],'asks':[['101','3']]}})]:
                await con.execute("INSERT INTO market_events(symbol,event_ts,event_type,payload) VALUES ('BTCUSDT',$1,$2,$3::jsonb)",now,kind,json.dumps(payload))
        finally:await con.close()
    async def cleanup():
        con=await asyncpg.connect(dsn)
        try:await con.execute(f'DROP SCHEMA {schema} CASCADE')
        finally:await con.close()
    pool=None
    @asynccontextmanager
    async def lifespan(app):
        nonlocal pool
        pool=await asyncpg.create_pool(dsn,min_size=1,max_size=2,server_settings={'search_path':schema})
        try:yield
        finally:await pool.close()
    def authenticate(token):
        if token!='fixture-grid-token':raise HTTPException(401,'unauthorized')
    app=FastAPI(lifespan=lifespan)
    app.include_router(build_router(lambda:pool,authenticate))
    server=math_service.make_server('x'*40,'127.0.0.1',0)
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    monkeypatch.setenv('TERMINAN_MATH_URL',f'http://127.0.0.1:{server.server_address[1]}')
    monkeypatch.setenv('TERMINAN_MATH_TOKEN','x'*40)
    monkeypatch.delenv('TERMINAN_PAPER_LEDGER',raising=False)
    asyncio.run(setup());thread.start()
    try:
        with TestClient(app) as client:
            def grid_get(route,**params):
                response=client.get('/market/v1/'+route,params=params,headers={'x-grid-token':'fixture-grid-token'})
                response.raise_for_status()
                return response.json()
            monkeypatch.setattr(data,'grid_get',grid_get)
            monkeypatch.setattr(data,'grid_endpoint',lambda:'fixture')
            for route in ('observations','paper-input','history'):
                assert client.get('/market/v1/'+route,params={'symbol':'BTCUSDT'}).status_code==401
            observed=data.observations('BTCUSDT')
            assert observed['trades']==[trade] and observed['book']['bids']==[['99','2']]
            report=data.strategy_readiness('BTCUSDT')
            assert report['strategies'] and all(s['ready'] for s in report['strategies'])
            snapshot=data.paper_input('BTCUSDT')
            receipt=replay_paper(snapshot['request'])
            assert receipt['events_processed']==3
            assert receipt['fills']==[] and receipt['open_positions']=={}
            assert receipt['status']=='OFFLINE_UNATTESTED' and not receipt['execution_authority']
    finally:
        server.shutdown();server.server_close();thread.join(5)
        asyncio.run(cleanup())


@pytest.mark.parametrize('lose_batch',[False,True])
def test_capture_continuity_decides_whether_math_may_open_a_position(monkeypatch,lose_batch):
    """Continuous capture: no gap, Math opens a simulated position.

    A lost persisted batch: Grid adds a gap and Math opens nothing.
    """
    dsn=os.environ.get('POSTGRES_DSN')
    if not dsn:pytest.skip('disposable POSTGRES_DSN required')
    import asyncpg
    from fastapi import FastAPI,HTTPException
    from fastapi.testclient import TestClient
    from grid.continuity import TradeCapture
    from grid import market_api
    import math_service
    from terminan import data
    from terminan.paper import replay_paper

    class CaptureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 1, 12, 1, 10, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(market_api, 'datetime', CaptureClock)
    now = CaptureClock.now(timezone.utc)
    minute=now.replace(second=0,microsecond=0)-timedelta(minutes=1)
    m0=int(minute.timestamp()*1000);boundary=m0+60000;now_ms=int(now.timestamp()*1000)
    schema='pipeline_lab_'+uuid.uuid4().hex
    cap=TradeCapture('pc1');rows=[(m0-30000,'public_trade_capture',cap.start(m0-30000))]
    executions={m0+20000:('a','100'),m0+40000:('b','100'),boundary+500:('c','102')}
    for t in range(m0-29000,now_ms-500,1000):
        hit=[k for k in executions if t<=k<t+1000]
        for k in hit:
            ident,price=executions[k]
            rows.append((k,'public_trade_batch',{'trades':[{'id':ident,'t':k,'p':price,'v':'1','side':'Buy'}],'_capture':cap.batch()}));cap.commit()
        if cap.due(t):rows.append((t,'public_trade_capture',cap.heartbeat(t)))
    rows.append((now_ms-200,'public_trade_capture',cap.heartbeat(now_ms-200)))
    if lose_batch:rows=[r for r in rows if not (r[1]=='public_trade_batch' and r[2]['trades'][0]['id']=='b')]
    async def setup():
        con=await asyncpg.connect(dsn)
        try:
            await con.execute(f'CREATE SCHEMA {schema}')
            await con.execute(f'SET search_path TO {schema}')
            await con.execute('''CREATE TABLE market_events(id bigserial,symbol text,event_ts timestamptz,event_type text,payload jsonb);
                CREATE TABLE candles_1m(symbol text,ts timestamptz,open numeric,high numeric,low numeric,close numeric,buy_volume numeric,sell_volume numeric);
                CREATE TABLE footprint_1m(symbol text,ts timestamptz,price numeric,volume numeric);
                CREATE TABLE instruments(symbol text PRIMARY KEY,status text NOT NULL,tick_size numeric);
                INSERT INTO instruments VALUES('BTCUSDT','Trading',0.1);''')
            await con.execute("INSERT INTO candles_1m(symbol,ts,close) VALUES ('BTCUSDT',$1,100)",minute)
            await con.execute("INSERT INTO footprint_1m VALUES ('BTCUSDT',$1,100,2)",minute)
            for t,kind,payload in rows:
                await con.execute("INSERT INTO market_events(symbol,event_ts,event_type,payload) VALUES ('BTCUSDT',$1,$2,$3::jsonb)",
                                  datetime.fromtimestamp(t/1000,timezone.utc),kind,json.dumps(payload))
        finally:await con.close()
    async def cleanup():
        con=await asyncpg.connect(dsn)
        try:await con.execute(f'DROP SCHEMA {schema} CASCADE')
        finally:await con.close()
    pool=None
    @asynccontextmanager
    async def lifespan(app):
        nonlocal pool
        pool=await asyncpg.create_pool(dsn,min_size=1,max_size=2,server_settings={'search_path':schema})
        try:yield
        finally:await pool.close()
    def authenticate(token):
        if token!='fixture-grid-token':raise HTTPException(401,'unauthorized')
    app=FastAPI(lifespan=lifespan)
    app.include_router(market_api.build_router(lambda:pool,authenticate))
    server=math_service.make_server('x'*40,'127.0.0.1',0)
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    monkeypatch.setenv('TERMINAN_MATH_URL',f'http://127.0.0.1:{server.server_address[1]}')
    monkeypatch.setenv('TERMINAN_MATH_TOKEN','x'*40)
    monkeypatch.delenv('TERMINAN_PAPER_LEDGER',raising=False)
    asyncio.run(setup());thread.start()
    try:
        with TestClient(app) as client:
            def grid_get(route,**params):
                response=client.get('/market/v1/'+route,params=params,headers={'x-grid-token':'fixture-grid-token'})
                response.raise_for_status()
                return response.json()
            monkeypatch.setattr(data,'grid_get',grid_get)
            monkeypatch.setattr(data,'grid_endpoint',lambda:'fixture')
            observed=data.observations('BTCUSDT')
            snapshot=data.paper_input('BTCUSDT')
            kinds=[e['kind'] for e in snapshot['request']['events']]
            receipt=replay_paper(snapshot['request'])
            assert receipt['status']=='OFFLINE_UNATTESTED' and not receipt['execution_authority']
            if lose_batch:
                assert observed['coverage']=='GAP' and observed['capture']['reason']=='missing_batches'
                assert snapshot['coverage']=='GAP' and kinds[:2]==['closed_minute','gap']
                assert receipt['open_positions']=={}
            else:
                assert observed['coverage']=='CONTINUOUS'
                assert snapshot['coverage']=='CONTINUOUS' and kinds==['closed_minute','trade']
                assert receipt['open_positions']['BTCUSDT']['side']=='short'
    finally:
        server.shutdown();server.server_close();thread.join(5)
        asyncio.run(cleanup())
