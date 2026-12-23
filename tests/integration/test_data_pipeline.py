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
                CREATE TABLE candles_1m(symbol text,ts timestamptz,close numeric,buy_volume numeric,sell_volume numeric,trade_count integer);
                CREATE TABLE footprint_1m(symbol text,ts timestamptz,price numeric,volume numeric);
                CREATE TABLE ohlcv_1m(symbol text,ts timestamptz,open numeric,high numeric,low numeric,close numeric,volume numeric,turnover numeric);
                CREATE TABLE derivatives_metrics(symbol text,ts timestamptz,open_interest numeric,funding_rate numeric,mark_price numeric,index_price numeric,extra jsonb);''')
            await con.execute("INSERT INTO candles_1m VALUES ('BTCUSDT',$1,100,1,0,1)",minute)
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
