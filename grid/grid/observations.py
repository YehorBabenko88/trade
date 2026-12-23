"""Bounded persisted observations; recency never certifies complete coverage."""
import json
import hashlib
from datetime import datetime,timezone

SQL='''(SELECT id,event_ts,event_type,payload FROM market_events
WHERE symbol=$1 AND event_ts>=$2 AND event_ts<=$3
AND event_type='orderbook_snapshot' ORDER BY event_ts DESC,id DESC LIMIT 1)
UNION ALL
(SELECT id,event_ts,event_type,payload FROM market_events
WHERE symbol=$1 AND event_ts>=$2 AND event_ts<=$3
AND event_type='public_trade_batch' ORDER BY event_ts DESC,id DESC LIMIT 51)
ORDER BY event_ts DESC,id DESC'''

async def read_observations(connection,symbol,start,end):
    rows=await connection.fetch(SQL,symbol,start,end)
    start_ms,end_ms=int(start.timestamp()*1000),int(end.timestamp()*1000)
    trades=[];book=None;seen=set();batches=0
    truncated=sum(r['event_type']=='public_trade_batch' for r in rows)>50
    for row in rows:
        value=row['payload']
        if isinstance(value,str):
            try:value=json.loads(value)
            except ValueError:continue
        if type(value) is not dict:continue
        if row['event_type']=='orderbook_snapshot' and book is None:
            levels=value.get('book')
            if type(levels) is dict:
                if not all(type(levels.get(s)) is list for s in ('bids','asks')):continue
                book={'t':int(row['event_ts'].timestamp()*1000),'bids':levels.get('bids',[])[:50],
                      'asks':levels.get('asks',[])[:50],'sequence':value.get('sequence'),
                      'quality':value.get('_quality')}
        if row['event_type']=='public_trade_batch':
            batches+=1
            if batches>50:continue
            if type(value.get('trades')) is not list:continue
            candidates=[t for t in value['trades'][:1024] if type(t) is dict and type(t.get('t')) is int]
            for trade in sorted(candidates,key=lambda t:t['t'],reverse=True):
                if (type(trade) is not dict or type(trade.get('id')) is not str
                    or type(trade.get('t')) is not int or trade.get('id') in seen):continue
                if not start_ms<=trade['t']<=end_ms:continue
                if len(trades)>=200:truncated=True;break
                seen.add(trade.get('id'));trades.append(trade)
    trades.sort(key=lambda t:(t['t'],t['id']))
    now=int(datetime.now(timezone.utc).timestamp()*1000)
    return {'schema':'grid.market.observations.v1','symbol':symbol,'book':book,'trades':trades,
            'book_age_ms':max(0,now-book['t']) if book else None,
            'trades_age_ms':max(0,now-trades[-1]['t']) if trades else None,
            'coverage':'UNKNOWN','truncated':truncated,'execution_authority':False,
            'source':'persisted_normalized_observations','start_ms':int(start.timestamp()*1000),'end_ms':int(end.timestamp()*1000)}


async def read_paper_input(connection, symbol, end):
    """One repeatable snapshot for an explicitly unattested offline replay.

    The profile is a *single closed minute*, never a multi-minute footprint.
    Raw trades remain observations, not proof of complete exchange capture.
    """
    from datetime import timedelta
    minute=end.replace(second=0,microsecond=0)-timedelta(minutes=1)
    close=await connection.fetchval(
        'SELECT close FROM candles_1m WHERE symbol=$1 AND ts=$2',symbol,minute)
    levels=await connection.fetch('''SELECT price,volume FROM footprint_1m
        WHERE symbol=$1 AND ts=$2 ORDER BY price LIMIT 1001''',symbol,minute)
    observed=await read_observations(connection,symbol,minute+timedelta(minutes=1),end)
    events=[]
    if close is not None and 0<len(levels)<=1000:
        events.append({'kind':'closed_minute','event_ms':int((minute+timedelta(minutes=1)).timestamp()*1000),
                       'symbol':symbol,'profile':[{'price':str(r['price']),'volume':str(r['volume'])} for r in levels],
                       'close':str(close)})
    else:
        raise ValueError('CLOSED_MINUTE_PROFILE_UNAVAILABLE')
    # Unknown capture continuity is visible both in metadata and engine events.
    events.append({'kind':'gap','event_ms':events[0]['event_ms'],'symbol':symbol})
    events.extend({'kind':'trade','event_ms':t['t'],'symbol':symbol,'price':t['p']} for t in observed['trades'])
    events.sort(key=lambda e:e['event_ms'])
    as_of=int(end.timestamp()*1000)
    snapshot={'symbol':symbol,'as_of_ms':as_of,'events':events}
    digest=hashlib.sha256(json.dumps(snapshot,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    request={'schema':'terminan.paper.replay.v1','run_id':'grid-'+digest[:24],
             'source':{'snapshot_sha256':digest,'as_of_ms':as_of,'units':{'price':'quote/base','volume':'base'}},
             'parameters':{},'events':events}
    return {'schema':'grid.paper-input.v1','coverage':'UNKNOWN','execution_authority':False,
            'truncated':observed['truncated'],'request':request}
