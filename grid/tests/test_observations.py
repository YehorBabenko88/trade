import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from grid.observations import read_observations, read_paper_input

END=datetime(2026,1,1,0,2,10,tzinfo=timezone.utc)


def trade(i):
    return {'id':str(i),'t':int(END.timestamp()*1000)-i,'p':'100','v':'1','side':'Buy'}


def test_observations_deduplicate_bound_and_keep_book():
    rows=[{'event_ts':END,'event_type':'public_trade_batch','payload':{'trades':[trade(i) for i in range(300)]}},
          {'event_ts':END,'event_type':'public_trade_batch','payload':{'trades':[trade(0)]}},
          {'event_ts':END,'event_type':'orderbook_snapshot','payload':{'book':{'bids':[['99','1']],'asks':[['101','2']]}}}]
    result=asyncio.run(read_observations(AsyncMock(fetch=AsyncMock(return_value=rows)),'BTCUSDT',END-timedelta(minutes=1),END))
    assert len(result['trades'])==200 and result['truncated']
    assert result['book']['bids']==[['99','1']]
    assert result['coverage']=='UNKNOWN' and result['execution_authority'] is False


def test_bad_stored_payloads_do_not_break_reader():
    rows=[{'event_ts':END,'event_type':'public_trade_batch','payload':p} for p in ('{',{'trades':None},{'trades':[{'id':[]} ]})]
    result=asyncio.run(read_observations(AsyncMock(fetch=AsyncMock(return_value=rows)),'BTCUSDT',END,END))
    assert result['trades']==[] and result['book'] is None


def test_paper_input_uses_one_closed_minute_and_explicit_gap():
    con=AsyncMock()
    con.fetchval.return_value=Decimal('100')
    con.fetch.side_effect=[[{'price':Decimal('100'),'volume':Decimal('3')}],
                           [{'event_ts':END,'event_type':'public_trade_batch','payload':{'trades':[trade(0)]}}]]
    result=asyncio.run(read_paper_input(con,'BTCUSDT',END))
    request=result['request']
    assert [e['kind'] for e in request['events']]==['closed_minute','gap','trade']
    assert request['events'][0]['profile']==[{'price':'100','volume':'3'}]
    assert len(request['source']['snapshot_sha256'])==64
    assert con.fetchval.call_args.args[2]==END.replace(second=0)-timedelta(minutes=1)


def test_paper_refuses_missing_profile():
    con=AsyncMock();con.fetchval.return_value=None;con.fetch.return_value=[]
    with pytest.raises(ValueError,match='PROFILE_UNAVAILABLE'):
        asyncio.run(read_paper_input(con,'BTCUSDT',END))


def test_postgres_persisted_observations_and_replay():
    import os,json
    dsn=os.environ.get('POSTGRES_DSN')
    if not dsn:pytest.skip('POSTGRES_DSN required for native storage test')
    import asyncpg
    async def run():
        con=await asyncpg.connect(dsn)
        try:
            await con.execute('''CREATE TEMP TABLE market_events(id bigserial,event_ts timestamptz,symbol text,event_type text,payload jsonb);
                CREATE TEMP TABLE candles_1m(symbol text,ts timestamptz,close numeric);
                CREATE TEMP TABLE footprint_1m(symbol text,ts timestamptz,price numeric,volume numeric);''')
            await con.execute('INSERT INTO candles_1m VALUES ($1,$2,100)','BTCUSDT',END.replace(second=0)-timedelta(minutes=1))
            await con.execute('INSERT INTO footprint_1m VALUES ($1,$2,100,3)','BTCUSDT',END.replace(second=0)-timedelta(minutes=1))
            for kind,payload in [('public_trade_batch',{'trades':[trade(0)]}),
                                 ('orderbook_snapshot',{'book':{'bids':[['99','1']],'asks':[['101','2']]}})]:
                await con.execute('INSERT INTO market_events(event_ts,symbol,event_type,payload) VALUES ($1,$2,$3,$4::jsonb)',END,'BTCUSDT',kind,json.dumps(payload))
            async with con.transaction(isolation='repeatable_read',readonly=True):
                obs=await read_observations(con,'BTCUSDT',END-timedelta(minutes=1),END)
                replay=await read_paper_input(con,'BTCUSDT',END)
            assert obs['book']['bids']==[['99','1']] and obs['trades']==[trade(0)]
            assert replay['request']['events'][-1]['price']=='100'
        finally:await con.close()
    asyncio.run(run())
