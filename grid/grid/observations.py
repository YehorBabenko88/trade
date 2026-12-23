"""Bounded persisted observations and the collector's capture continuity.

Recency alone never certifies coverage. ``CONTINUOUS`` is granted only when one
capture segment of the collector (see ``continuity.TradeCapture``) was open
before the window, every persisted batch number of it is present, and capture
markers never fell silent. That proves local capture continuity, not that the
exchange delivered every execution (its public feed has no per-symbol sequence).
"""
import json
import hashlib
from datetime import datetime,timezone,timedelta
from decimal import Decimal,InvalidOperation

LOOKBACK_MS=30000      # evidence searched before the window start
SILENCE_MS=15000       # markers are written every 5 s; longer silence is a gap
SKEW_MS=1000           # exchange trade time vs collector clock
MAX_CAPTURE_RECORDS=20000
MAX_REPLAY_EVENTS=1024 # Math paper replay limit, closed minute included
CAPTURE_SCOPE='LOCAL_CAPTURE_NOT_EXCHANGE_ATTESTED'

CAPTURE_SQL='''SELECT event_ts,event_type,
  CASE WHEN event_type='public_trade_batch' THEN payload->'_capture' ELSE payload END AS cap
FROM market_events WHERE symbol=$1 AND event_type IN ('public_trade_batch','public_trade_capture')
AND event_ts>=$2 AND event_ts<=$3 ORDER BY event_ts,id LIMIT $4'''


def _ms(value):return int(value.timestamp()*1000)


def _at(ms):return datetime.fromtimestamp(ms/1000,timezone.utc)


def _verdict(coverage,reason=None,**extra):
    return {'coverage':coverage,'reason':reason,'scope':CAPTURE_SCOPE,**extra}


def assess_capture(records,start_ms,end_ms):
    """Decide capture continuity of [start_ms, end_ms] from (t_ms, kind, cap) records."""
    if len(records)>MAX_CAPTURE_RECORDS:return _verdict('UNKNOWN','too_many_capture_records')
    parsed=[]
    for t,kind,cap in records:
        if isinstance(cap,str):
            try:cap=json.loads(cap)
            except ValueError:cap=None
        valid=(type(cap) is dict and type(cap.get('segment')) is str and 0<len(cap['segment'])<=64
               and type(cap.get('seq')) is int and cap['seq']>=0 and type(cap.get('opened_ms')) is int)
        if not valid:
            if kind=='public_trade_batch' and start_ms<=t<=end_ms:
                return _verdict('UNKNOWN','batches_without_capture_marks')
            continue
        parsed.append({'t':t,'batch':kind=='public_trade_batch','segment':cap['segment'],'seq':cap['seq'],
                       'opened':cap['opened_ms'],'state':cap.get('state','OPEN'),'reason':cap.get('reason')})
    current=[r for r in parsed if r['t']<=end_ms]
    if not current:return _verdict('UNKNOWN','no_capture_evidence')
    segment=max(current,key=lambda r:r['t'])['segment']
    if any(r['segment']!=segment and r['t']>=start_ms for r in parsed):
        return _verdict('GAP','capture_restarted')
    own=[r for r in parsed if r['segment']==segment]
    broken=[r for r in own if r['state']!='OPEN']
    if broken:return _verdict('GAP',str(broken[0]['reason'] or 'capture_broken')[:64])
    opened=own[0]['opened']
    if any(r['opened']!=opened for r in own):return _verdict('GAP','inconsistent_capture_marks')
    if opened>start_ms-SKEW_MS:return _verdict('GAP','capture_started_inside_window',opened_ms=opened)
    anchors=[r for r in own if r['t']<start_ms-SKEW_MS]
    if not anchors:return _verdict('GAP','capture_silent')
    low=max(r['seq'] for r in anchors)
    high=max(r['seq'] for r in own if r['t']<=end_ms)
    numbers={r['seq'] for r in own if r['batch']}
    missing=sum(1 for n in range(low+1,high+1) if n not in numbers)
    if missing:return _verdict('GAP','missing_batches',missing_batches=missing)
    times=sorted(r['t'] for r in own if max(r['t'] for r in anchors)<=r['t']<=end_ms)
    if any(b-a>SILENCE_MS for a,b in zip(times,times[1:])) or end_ms-times[-1]>SILENCE_MS:
        return _verdict('GAP','capture_silent')
    return _verdict('CONTINUOUS',segment=segment,opened_ms=opened,covered_until_ms=min(end_ms,times[-1]),
                    batches=high-low)


async def capture_coverage(connection,symbol,start_ms,end_ms):
    rows=await connection.fetch(CAPTURE_SQL,symbol,_at(start_ms-LOOKBACK_MS),_at(end_ms+5000),
                                MAX_CAPTURE_RECORDS+1)
    return assess_capture([(_ms(r['event_ts']),r['event_type'],r['cap']) for r in rows],start_ms,end_ms)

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


async def read_observations_with_coverage(connection,symbol,start,end):
    result=await read_observations(connection,symbol,start,end)
    verdict=await capture_coverage(connection,symbol,_ms(start),_ms(end))
    result['coverage']=verdict['coverage'];result['capture']=verdict
    return result


_SEGMENT_TRADES='''FROM market_events e CROSS JOIN LATERAL jsonb_array_elements(e.payload->'trades') x
 WHERE e.symbol=$1 AND e.event_type='public_trade_batch' AND e.payload->'_capture'->>'segment'=$2
 AND e.event_ts>=$3 AND e.event_ts<=$4 AND jsonb_typeof(x->'t')='number'
 AND (x->>'t')::bigint>=$5 AND (x->>'t')::bigint<=$6'''
PROFILE_SQL='''SELECT count(*) AS n,coalesce(sum(v),0) AS volume FROM (
 SELECT DISTINCT ON (x->>'id') (x->>'v')::numeric AS v '''+_SEGMENT_TRADES+''') q'''
TRADES_SQL='''SELECT id,t,p FROM (
 SELECT DISTINCT ON (x->>'id') x->>'id' AS id,(x->>'t')::bigint AS t,x->>'p' AS p '''+_SEGMENT_TRADES+'''
 AND jsonb_typeof(x->'p')='string') q ORDER BY t,id LIMIT $7'''


async def _continuous_trades(connection,symbol,verdict,minute,levels):
    """Every captured execution after the closed minute, or (None, reason)."""
    segment=verdict['segment'];minute_ms=_ms(minute);boundary=minute_ms+60000
    # The stored profile must be the one built from this capture: same volume.
    row=await connection.fetchrow(PROFILE_SQL,symbol,segment,minute,_at(boundary+60000),minute_ms,boundary-1)
    try:
        profile=sum((Decimal(str(r['volume'])) for r in levels),Decimal(0))
        captured=Decimal(str(row['volume']))
    except (InvalidOperation,TypeError,KeyError):return None,None,'profile_unreadable'
    if not row['n'] or abs(profile-captured)>max(profile*Decimal('1e-9'),Decimal('1e-12')):
        return None,None,'profile_does_not_match_capture'
    as_of=verdict['covered_until_ms']
    if as_of<boundary:return None,None,'capture_not_past_closed_minute'
    rows=await connection.fetch(TRADES_SQL,symbol,segment,_at(boundary),_at(as_of+60000),boundary,as_of,MAX_REPLAY_EVENTS)
    trades=[(r['id'],int(r['t']),r['p']) for r in rows]
    if len(trades)>MAX_REPLAY_EVENTS-1:
        # Cut at a millisecond boundary: everything up to as_of stays complete.
        cut=trades[MAX_REPLAY_EVENTS-1][1]
        trades=[t for t in trades[:MAX_REPLAY_EVENTS-1] if t[1]<cut];as_of=cut-1
        if as_of<boundary:return None,None,'replay_event_limit'
    return trades,as_of,None


async def read_paper_input(connection, symbol, end):
    """One repeatable snapshot for an offline replay.

    The profile is a *single closed minute*, never a multi-minute footprint.
    With proven capture continuity from the start of that minute the replay
    carries every captured execution up to ``as_of`` and no gap, so the
    simulation may open positions. Otherwise a ``gap`` follows the profile and
    Math opens no new position on it.
    """
    minute=end.replace(second=0,microsecond=0)-timedelta(minutes=1)
    close=await connection.fetchval(
        'SELECT close FROM candles_1m WHERE symbol=$1 AND ts=$2',symbol,minute)
    levels=await connection.fetch('''SELECT price,volume FROM footprint_1m
        WHERE symbol=$1 AND ts=$2 ORDER BY price LIMIT 1001''',symbol,minute)
    if close is None or not 0<len(levels)<=1000:
        raise ValueError('CLOSED_MINUTE_PROFILE_UNAVAILABLE')
    boundary=int((minute+timedelta(minutes=1)).timestamp()*1000)
    events=[{'kind':'closed_minute','event_ms':boundary,
             'symbol':symbol,'profile':[{'price':str(r['price']),'volume':str(r['volume'])} for r in levels],
             'close':str(close)}]
    verdict=await capture_coverage(connection,symbol,_ms(minute),_ms(end))
    trades=None;as_of=_ms(end);truncated=False
    if verdict['coverage']=='CONTINUOUS':
        trades,proven,reason=await _continuous_trades(connection,symbol,verdict,minute,levels)
        if trades is None:verdict=_verdict('GAP' if reason=='profile_does_not_match_capture' else 'UNKNOWN',reason)
        else:truncated=proven<as_of;as_of=proven
    if trades is None:
        observed=await read_observations(connection,symbol,minute+timedelta(minutes=1),end)
        # Unproven capture continuity is visible both in metadata and engine events.
        events.append({'kind':'gap','event_ms':boundary,'symbol':symbol})
        events.extend({'kind':'trade','event_ms':t['t'],'symbol':symbol,'price':t['p']} for t in observed['trades'])
        truncated=observed['truncated']
    else:
        events.extend({'kind':'trade','event_ms':t,'symbol':symbol,'price':p} for _,t,p in trades)
    events.sort(key=lambda e:e['event_ms'])
    snapshot={'symbol':symbol,'as_of_ms':as_of,'events':events}
    digest=hashlib.sha256(json.dumps(snapshot,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    request={'schema':'terminan.paper.replay.v1','run_id':'grid-'+digest[:24],
             'source':{'snapshot_sha256':digest,'as_of_ms':as_of,'units':{'price':'quote/base','volume':'base'}},
             'parameters':{},'events':events}
    return {'schema':'grid.paper-input.v1','coverage':verdict['coverage'],'capture':verdict,
            'execution_authority':False,'truncated':truncated,'request':request}
