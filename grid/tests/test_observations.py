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
    con.fetch.side_effect=[[{'price':Decimal('100'),'volume':Decimal('3')}],[],
                           [{'event_ts':END,'event_type':'public_trade_batch','payload':{'trades':[trade(0)]}}]]
    result=asyncio.run(read_paper_input(con,'BTCUSDT',END))
    request=result['request']
    assert result['coverage']=='UNKNOWN' and result['capture']['reason']=='no_capture_evidence'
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


# ---- capture continuity -------------------------------------------------
from grid.continuity import TradeCapture
from grid.observations import assess_capture,SILENCE_MS

W0=600_000;W1=660_000   # a one-minute window


def stream(start=W0-40_000,stop=W1+2_000,step=2_000,cap=None,batch_every=2):
    """Records of a healthy collector: a batch every 2 s, markers every 5 s."""
    cap=cap or TradeCapture('pc1');out=[(start,'public_trade_capture',cap.start(start))]
    t=start;n=0
    while t<stop:
        t+=step;n+=1
        if n%batch_every==0:
            out.append((t,'public_trade_batch',cap.batch()));cap.commit()
        if cap.due(t):out.append((t,'public_trade_capture',cap.heartbeat(t)))
    return out,cap


def test_one_open_segment_with_every_batch_is_continuous():
    records,_=stream()
    verdict=assess_capture(records,W0,W1)
    assert verdict['coverage']=='CONTINUOUS' and verdict['covered_until_ms']==W1
    assert verdict['batches']>0 and verdict['scope']=='LOCAL_CAPTURE_NOT_EXCHANGE_ATTESTED'


def test_a_lost_batch_is_a_gap():
    records,_=stream()
    lost=next(i for i,r in enumerate(records) if r[1]=='public_trade_batch' and r[0]>W0+10_000)
    del records[lost]
    verdict=assess_capture(records,W0,W1)
    assert verdict['coverage']=='GAP' and verdict['reason']=='missing_batches' and verdict['missing_batches']==1


def test_reconnect_inside_window_is_a_gap():
    first,_=stream(stop=W0+20_000)
    second,_=stream(start=W0+21_000)
    assert assess_capture(first+second,W0,W1)['reason']=='capture_restarted'
    # A window that starts after the reconnect is continuous again.
    assert assess_capture(first+second,W0+60_000,W1+2_000)['coverage']=='CONTINUOUS'


def test_capture_started_inside_window_is_a_gap():
    records,_=stream(start=W0+5_000)
    assert assess_capture(records,W0,W1)['reason']=='capture_started_inside_window'


def test_dropped_frame_breaks_the_segment():
    records,cap=stream(stop=W0+30_000)
    records.append((W0+30_500,'public_trade_capture',cap.broken(W0+30_500,'invalid_public_trade_frame')))
    rest,_=stream(start=W0+30_600)
    verdict=assess_capture(records+rest,W0,W1)
    assert verdict['coverage']=='GAP' and verdict['reason']=='capture_restarted'
    only_old=assess_capture(records,W0,W0+30_600)
    assert only_old['coverage']=='GAP' and only_old['reason']=='invalid_public_trade_frame'


def test_silent_collector_is_a_gap():
    records,_=stream(batch_every=10**9)   # an idle symbol: markers only
    assert assess_capture(records,W0,W1)['coverage']=='CONTINUOUS'
    quiet=[r for r in records if not W0+20_000<r[0]<W0+20_000+SILENCE_MS+5_000]
    assert assess_capture(quiet,W0,W1)['reason']=='capture_silent'
    # Evidence that stops long before the window end is not continuity either.
    early=[r for r in records if r[0]<=W0+30_000]
    assert assess_capture(early,W0,W1)['reason']=='capture_silent'


def test_unmarked_batches_and_no_evidence_stay_unknown():
    assert assess_capture([],W0,W1)['coverage']=='UNKNOWN'
    records,_=stream()
    records.append((W0+1_000,'public_trade_batch',None))
    assert assess_capture(records,W0,W1)['reason']=='batches_without_capture_marks'
    forged=[(t,k,dict(c,seq=True) if c else c) for t,k,c in records]
    assert assess_capture(forged,W0,W1)['coverage']=='UNKNOWN'


def test_postgres_continuous_capture_replays_every_trade_without_gap():
    import os
    dsn=os.environ.get('POSTGRES_DSN')
    if not dsn:pytest.skip('POSTGRES_DSN required for native storage test')
    import asyncpg
    end=datetime(2026,1,1,0,2,30,tzinfo=timezone.utc);minute=end.replace(second=0)-timedelta(minutes=1)
    m0=int(minute.timestamp()*1000);end_ms=int(end.timestamp()*1000)
    async def setup(con,lose_batch=False,profile_volume='12'):
        await con.execute('''CREATE TEMP TABLE market_events(id bigserial,event_ts timestamptz,symbol text,event_type text,payload jsonb);
            CREATE TEMP TABLE candles_1m(symbol text,ts timestamptz,close numeric);
            CREATE TEMP TABLE footprint_1m(symbol text,ts timestamptz,price numeric,volume numeric);''')
        await con.execute('INSERT INTO candles_1m VALUES ($1,$2,100)','BTCUSDT',minute)
        await con.execute('INSERT INTO footprint_1m VALUES ($1,$2,100,$3::numeric)','BTCUSDT',minute,profile_volume)
        cap=TradeCapture('pc1');rows=[(m0-20_000,'public_trade_capture',cap.start(m0-20_000))]
        n=0
        for t in range(m0-19_000,end_ms,1_000):
            if t>=m0 and n<1500:   # 12 base in the closed minute, then a busy tape
                count=1 if t<m0+60_000 else 30
                trades=[{'id':f'{t}-{i}','t':t,'p':str(100+i%3),'v':'0.2','side':'Buy'} for i in range(count)]
                n+=count;rows.append((t,'public_trade_batch',{'trades':trades,'_capture':cap.batch()}));cap.commit()
            if cap.due(t):rows.append((t,'public_trade_capture',cap.heartbeat(t)))
        if lose_batch:rows=[r for r in rows if not (r[1]=='public_trade_batch' and r[2]['_capture']['seq']==5)]
        for t,kind,payload in rows:
            await con.execute('INSERT INTO market_events(event_ts,symbol,event_type,payload) VALUES ($1,$2,$3,$4::jsonb)',
                              datetime.fromtimestamp(t/1000,timezone.utc),'BTCUSDT',kind,json.dumps(payload))
    async def paper(**kw):
        con=await asyncpg.connect(dsn)
        try:
            await setup(con,**kw)
            async with con.transaction(isolation='repeatable_read',readonly=True):
                return await read_paper_input(con,'BTCUSDT',end)
        finally:await con.close()
    import json
    good=asyncio.run(paper())
    kinds=[e['kind'] for e in good['request']['events']]
    assert good['coverage']=='CONTINUOUS' and 'gap' not in kinds and kinds[0]=='closed_minute'
    trades=[e for e in good['request']['events'] if e['kind']=='trade']
    assert len(good['request']['events'])<=1024 and good['truncated'] is True
    as_of=good['request']['source']['as_of_ms']
    assert all(m0+60_000<=e['event_ms']<=as_of for e in trades)
    # Cut at a millisecond boundary: every captured trade up to as_of is present.
    assert len(trades)==(as_of-(m0+60_000))//1000*30+30
    lost=asyncio.run(paper(lose_batch=True))
    assert lost['coverage']=='GAP' and lost['capture']['reason']=='missing_batches'
    assert [e['kind'] for e in lost['request']['events']][:2]==['closed_minute','gap']
    mismatch=asyncio.run(paper(profile_volume='11'))
    assert mismatch['coverage']=='GAP' and mismatch['capture']['reason']=='profile_does_not_match_capture'
    assert 'gap' in [e['kind'] for e in mismatch['request']['events']]
