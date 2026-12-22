"""Read-only lineage/receipt checks for the existing UNI persistence boundary.

No store, retry loop, import alias, journal engine or physical transaction.
Hashes verify supplied bytes; only the protected UNI receipt can establish custody.
"""
from hashlib import sha256
import json
import re
from .receipt_codec import canonical_json, canonical_evidence
from .contracts import historical_lineage_record, PAPER_POLICY_DEFAULTS
from .financial_dto import _decimal, parse_declared_decimal, decimal_text
from datetime import datetime, timedelta, timezone


def _digest(value):
    if type(value) is not str or re.fullmatch('[a-f0-9]{64}', value) is None:
        raise ValueError('RECEIPT_DIGEST_REQUIRED')
    return value


def _decode(raw, raw_sha256):
    if type(raw) is not bytes or not 0 < len(raw) <= 1048576:
        raise ValueError('RECEIPT_BYTE_BOUND')
    if sha256(raw).hexdigest() != _digest(raw_sha256):
        raise ValueError('RECEIPT_RAW_DIGEST_MISMATCH')
    def pairs(items):
        out = {}
        for key, val in items:
            if key in out:
                raise ValueError('RECEIPT_DUPLICATE_KEY')
            out[key] = val
        return out
    def reject(_):
        raise ValueError('RECEIPT_NONFINITE')
    try:
        row = json.loads(raw, object_pairs_hook=pairs, parse_constant=reject)
    except (ValueError, RecursionError, UnicodeError) as exc:
        raise ValueError('RECEIPT_DECODE_REFUSED') from exc
    if type(row) is not dict:
        raise ValueError('RECEIPT_OBJECT_REQUIRED')
    return row


_SYMBOL=re.compile(r'[A-Z0-9]{2,30}')
_POLICY=('notional','threshold','stop_pct','fee_rate','slippage_bps')
_STATE=('reference','last_trade_time','last_quote_available_time','enabled','policy')
_RESULT_FIELDS=frozenset(('schema','run_id','strategy','status','provenance','execution_authority',
                         'trading_authorized','source','request_sha256','execution_request_sha256',
                         'coverage','encoding','events_processed','fills','open_positions','state','result_sha256'))
_COMPARISON_FIELDS=frozenset(('schema','dataset_id','dataset_hash','strategy_name','setup','variant',
                             'fold','comparison_group','symbol'))


def _state_clock(value,as_of):
    if type(value) is not str or len(value)>32 or not value.endswith('+00:00'):
        raise ValueError('RECEIPT_STATE_CLOCK')
    stamp=datetime.fromisoformat(value)
    if stamp.isoformat()!=value or stamp>as_of:
        raise ValueError('RECEIPT_STATE_CLOCK')
    return stamp


def _symbol_map(value):
    if type(value) is not dict or len(value)>1024 or any(type(k) is not str or _SYMBOL.fullmatch(k) is None for k in value):
        raise ValueError('RECEIPT_STATE_SYMBOL_MAP')
    return value


def _verify_current_state(row):
    if (set(row) not in (_RESULT_FIELDS,_RESULT_FIELDS|{'comparison','receipt_checkpoint'})
            or type(row['strategy']) is not dict
            or set(row['strategy'])!={'id','version','fingerprint','implementation_identity','historical_lineage'}):
        raise ValueError('RECEIPT_CURRENT_CLOSED_RESULT_REQUIRED')
    source=row.get('source');state=row.get('state')
    if (type(source) is not dict or set(source)!={'snapshot_sha256','as_of_ms','units'} or
            type(source['as_of_ms']) is not int or not 0<=source['as_of_ms']<=4102444800000 or
            source['units']!={'price':'quote/base','volume':'base'}):
        raise ValueError('RECEIPT_SOURCE_STATE')
    _digest(source['snapshot_sha256'])
    as_of=datetime(1970,1,1,tzinfo=timezone.utc)+timedelta(milliseconds=source['as_of_ms'])
    if (type(state) is not dict or set(state)!=set(_STATE) or state['enabled'] is not True or
            type(state['policy']) is not dict or set(state['policy'])!=set(_POLICY) or
            row.get('status')!='OFFLINE_UNATTESTED' or row.get('provenance')!='CALLER_SUPPLIED_UNATTESTED'):
        raise ValueError('RECEIPT_FULL_STATE_REQUIRED')
    policy={k:_decimal(v) for k,v in state['policy'].items()}
    if policy['notional']<=0 or policy['stop_pct']<=0 or any(policy[k]<0 for k in ('threshold','fee_rate','slippage_bps')):
        raise ValueError('RECEIPT_STATE_POLICY')
    refs=_symbol_map(state['reference']);trades=_symbol_map(state['last_trade_time']);availability=_symbol_map(state['last_quote_available_time'])
    for value in refs.values():
        if type(value) is not list or len(value)!=2 or _decimal(value[1])<=0:
            raise ValueError('RECEIPT_REFERENCE_STATE')
        stamp=_state_clock(value[0],as_of)
        if stamp.second or stamp.microsecond or stamp+timedelta(minutes=1)>as_of:
            raise ValueError('RECEIPT_REFERENCE_CLOCK')
    for symbol,value in trades.items():_state_clock(value,as_of)
    for symbol,value in availability.items():
        if symbol not in trades:raise ValueError('RECEIPT_QUOTE_WATERMARK_WITHOUT_TRADE')
        _state_clock(value,as_of)
    if type(row.get('events_processed')) is not int or not 1<=row['events_processed']<=1024:
        raise ValueError('RECEIPT_EVENT_COUNT')
    fills=row.get('fills');positions=_symbol_map(row.get('open_positions'))
    if type(fills) is not list or len(fills)>row['events_processed'] or len(positions)>row['events_processed']:
        raise ValueError('RECEIPT_STATE_BOUND')
    for fill in fills:
        if (type(fill) is not dict or set(fill)!={'symbol','side','entry','exit','reason','gross','fees','net','exit_time','financial'}
                or type(fill['symbol']) is not str or fill['symbol'] not in trades or fill['side'] not in ('long','short') or
                type(fill['reason']) is not str or not 1<=len(fill['reason'])<=64 or fill['financial'] is not None):
            raise ValueError('RECEIPT_REPLAY_FILL_SHAPE')
        amounts={key:_decimal(fill[key]) for key in ('entry','exit','gross','fees','net')}
        if amounts['entry']<=0 or amounts['exit']<=0 or amounts['fees']<0 or _state_clock(fill['exit_time'],as_of)>_state_clock(trades[fill['symbol']],as_of):
            raise ValueError('RECEIPT_REPLAY_FILL_STATE')
    for symbol,position in positions.items():
        if (type(position) is not dict or set(position)!={'symbol','side','entry','target','stop','size','entry_time','entry_fee'} or
                symbol!=position['symbol'] or symbol not in trades or position['side'] not in ('long','short')):
            raise ValueError('RECEIPT_REPLAY_POSITION_SHAPE')
        amounts={key:_decimal(position[key]) for key in ('entry','target','stop','size','entry_fee')}
        if any(amounts[k]<=0 for k in ('entry','target','stop','size')) or amounts['entry_fee']<0 or _state_clock(position['entry_time'],as_of)>_state_clock(trades[symbol],as_of):
            raise ValueError('RECEIPT_REPLAY_POSITION_STATE')


def verify_stored_receipt(raw, *, raw_sha256, run_id, request_sha256, strategy_id,
                          strategy_version, expected_fingerprint):
    """Verify historical bytes unchanged, not runtime equivalence or authority."""
    for value in (run_id,strategy_id,strategy_version):
        if type(value) is not str or re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',value) is None:
            raise ValueError('RECEIPT_IDENTITY_REQUIRED')
    row = _decode(raw, raw_sha256)
    strategy = row.get('strategy')
    if (row.get('run_id') != run_id or row.get('request_sha256') != _digest(request_sha256)
            or type(strategy) is not dict or strategy.get('id') != strategy_id
            or strategy.get('version') != strategy_version
            or strategy.get('fingerprint') != _digest(expected_fingerprint)):
        raise ValueError('LINEAGE_MISMATCH')
    # Preserve the original encoder for historical receipts. New receipts use
    # their explicit versioned profile. Do not repair/rewrite either raw object.
    result_digest = _digest(row.get('result_sha256'))
    payload = {key: val for key, val in row.items() if key != 'result_sha256'}
    if row.get('schema') in ('math.paper.result.v3','math.paper.result.v4'):
        identity = strategy.get('implementation_identity')
        lineage = strategy.get('historical_lineage')
        if (type(identity) is not dict or identity.get('schema') != 'math.paper.implementation.v1'
                or identity.get('id') != strategy_id or identity.get('version') != strategy_version
                or identity.get('fingerprint') != expected_fingerprint
                or type(lineage) is not dict or lineage.get('schema') != 'math.paper.historical-lineage.v1'
                or lineage.get('implementation_fingerprint') != expected_fingerprint
                or lineage.get('relationship') != 'SOURCE_MIGRATION_PARITY_NOT_ESTABLISHED'
                or row.get('encoding') != 'math.paper.ascii-safe-int.v1'
                or row.get('coverage') != 'UNKNOWN'):
            raise ValueError('LINEAGE_MISMATCH')
        expected_lineage={**historical_lineage_record(strategy_id,strategy_version),
                          'implementation_fingerprint':expected_fingerprint}
        if lineage!=expected_lineage:
            raise ValueError('LINEAGE_HISTORICAL_PIN_MISMATCH')
        if set(identity)!={'schema','encoding','id','version','requirements','impl','source_sha256','feature_versions','fingerprint'} or identity['encoding']!='math.paper.ascii-safe-int.v1':
            raise ValueError('LINEAGE_IMPLEMENTATION_SHAPE')
        _digest(identity['source_sha256'])
        if canonical_evidence(row)!=raw:
            raise ValueError('RECEIPT_NONCANONICAL_RAW')
        preimage = {key: val for key,val in identity.items() if key != 'fingerprint'}
        if sha256(canonical_evidence(preimage)).hexdigest() != expected_fingerprint:
            raise ValueError('LINEAGE_IMPLEMENTATION_DIGEST_MISMATCH')
        request_identity = {'schema':'math.paper.execution-request.v1',
                            'request_sha256':request_sha256,
                            'implementation_fingerprint':expected_fingerprint}
        if row['schema']=='math.paper.result.v4':
            request_identity.update(schema='math.paper.execution-request.v2',result_schema=row['schema'])
            _verify_current_state(row)
        if sha256(canonical_evidence(request_identity)).hexdigest() != row.get('execution_request_sha256'):
            raise ValueError('LINEAGE_EXECUTION_REQUEST_DIGEST_MISMATCH')
        encode = canonical_evidence
    elif row.get('schema') == 'terminan.paper.result.v2':
        encode = canonical_json
    else:
        raise ValueError('RECEIPT_SCHEMA_NOT_QUALIFIED')
    if sha256(encode(payload)).hexdigest() != result_digest:
        raise ValueError('RECEIPT_RESULT_DIGEST_MISMATCH')
    if row.get('execution_authority') is not False or row.get('trading_authorized') is not False:
        raise ValueError('RECEIPT_AUTHORITY_REFUSED')
    return {'mode': 'VERIFY_STORED_ONLY', 'raw': raw,
            'raw_sha256': raw_sha256, 'runtime_parity': 'NOT_EVALUATED',
            'custody': 'NOT_ATTESTED', 'execution_authority': False}


def _verify_cached_request(row, request_raw, request_sha256):
    if type(request_raw) is not bytes or not 0<len(request_raw)<=262144:
        raise ValueError('RECEIPT_EXACT_REQUEST_BYTES_REQUIRED')
    request=_decode(request_raw,request_sha256)
    if canonical_evidence(request)!=request_raw:
        raise ValueError('RECEIPT_REQUEST_NONCANONICAL')
    required={'schema','run_id','source','parameters','events'}
    if (set(request) not in (required,required|{'strategy'},required|{'comparison'},required|{'strategy','comparison'})
            or request['schema']!='terminan.paper.replay.v2' or request['run_id']!=row['run_id']
            or request['source']!=row['source']):
        raise ValueError('RECEIPT_REQUEST_SOURCE_OR_IDENTITY_MISMATCH')
    strategy=row['strategy'];choice=request.get('strategy',{'id':'poc_next_minute','version':'2'})
    if choice!={'id':strategy['id'],'version':strategy['version']} or choice!={'id':'poc_next_minute','version':'2'}:
        raise ValueError('RECEIPT_REQUEST_STRATEGY_MISMATCH')
    params=request['parameters']
    if type(params) is not dict or not set(params)<=set(PAPER_POLICY_DEFAULTS) or any(type(v) is not str for v in params.values()):
        raise ValueError('RECEIPT_REQUEST_POLICY')
    expected_policy={key:decimal_text(parse_declared_decimal(params.get(key,default)))
                     for key,default in PAPER_POLICY_DEFAULTS.items()}
    if row['state']['policy']!=expected_policy:
        raise ValueError('RECEIPT_REQUEST_POLICY_MISMATCH')
    events=request['events']
    if type(events) is not list or not 1<=len(events)<=1024 or len(events)!=row['events_processed']:
        raise ValueError('RECEIPT_REQUEST_EVENT_COUNT')
    source=row['source'];epoch=datetime(1970,1,1,tzinfo=timezone.utc)
    as_of=epoch+timedelta(milliseconds=source['as_of_ms'])
    prior=-1;last_trade={};trade_clocks=set();last_ref={};symbols=set();required_refs=set()
    for event in events:
        if type(event) is not dict or type(event.get('kind')) is not str:
            raise ValueError('RECEIPT_REQUEST_EVENT_SHAPE')
        kind=event['kind'];common={'kind','event_ms','symbol'};clock=event.get('event_ms');symbol=event.get('symbol')
        if type(clock) is not int or not 0<=clock<=source['as_of_ms'] or clock<prior or type(symbol) is not str or _SYMBOL.fullmatch(symbol) is None:
            raise ValueError('RECEIPT_REQUEST_EVENT_CLOCK_OR_SYMBOL')
        prior=clock;symbols.add(symbol);stamp=epoch+timedelta(milliseconds=clock)
        if kind=='trade':
            if set(event)!=common|{'price'} or parse_declared_decimal(event['price'])<=0:
                raise ValueError('RECEIPT_REQUEST_TRADE')
            last_trade[symbol]=stamp.isoformat();trade_clocks.add((symbol,stamp.isoformat()))
            # A later same-symbol trade may consume the reference. This
            # structural check does not replay the trade or compute its side.
            if symbol in last_ref and stamp.replace(second=0,microsecond=0)==datetime.fromisoformat(last_ref[symbol])+timedelta(minutes=1):
                required_refs.discard(symbol)
        elif kind=='closed_minute':
            if set(event)!=common|{'profile','close'} or clock<60000 or clock%60000:
                raise ValueError('RECEIPT_REQUEST_MINUTE')
            last_ref[symbol]=(stamp-timedelta(minutes=1)).isoformat()
            required_refs.add(symbol)
        elif kind=='gap':
            if set(event)!=common:raise ValueError('RECEIPT_REQUEST_GAP')
            last_ref.pop(symbol,None)
            required_refs.discard(symbol)
        else:raise ValueError('RECEIPT_REQUEST_EVENT_KIND')
    state=row['state']
    # v4 replay admits only trades/closed minutes/gaps, never quote execution.
    # Every successful enabled trade updates the event watermark; availability
    # of a quote cannot appear in this result. No arithmetic reexecution.
    if state['last_trade_time']!=last_trade or state['last_quote_available_time']!={}: 
        raise ValueError('RECEIPT_REQUEST_WATERMARK_MISMATCH')
    # A successful closed minute sets a reference. Without a subsequent
    # same-symbol trade or gap it cannot disappear. Never recompute its POC.
    if not required_refs.issubset(state['reference']):
        raise ValueError('RECEIPT_REQUEST_REFERENCE_REQUIRED')
    for symbol,ref in state['reference'].items():
        if symbol not in symbols or ref[0]!=last_ref.get(symbol):raise ValueError('RECEIPT_REQUEST_REFERENCE_MISMATCH')
    for fill in row['fills']:
        if (fill['symbol'],fill['exit_time']) not in trade_clocks:raise ValueError('RECEIPT_REQUEST_FILL_CLOCK')
    for symbol,position in row['open_positions'].items():
        if (symbol,position['entry_time']) not in trade_clocks:raise ValueError('RECEIPT_REQUEST_POSITION_CLOCK')
    if 'comparison' not in request:
        if 'comparison' in row:raise ValueError('RECEIPT_REQUEST_COMPARISON_MISMATCH')
    else:
        declared=request['comparison'];comparison=row.get('comparison');checkpoint=row.get('receipt_checkpoint')
        if (type(declared) is not dict or set(declared)!=_COMPARISON_FIELDS
                or declared['schema']!='terminan.market_data.comparison.v1' or declared['strategy_name']!='poc_next_minute'
                or declared['setup']!='POC' or declared['variant']!='BASE' or type(declared['fold']) is not int or not 0<=declared['fold']<=1000
                or type(declared['symbol']) is not str or symbols!={declared['symbol']}
                or declared['comparison_group']!=row['run_id']+':'+declared['symbol']+':POC'):
            raise ValueError('RECEIPT_REQUEST_COMPARISON_SHAPE')
        _digest(declared['dataset_hash'])
        if type(declared['dataset_id']) is not str or re.fullmatch(r'[A-Za-z0-9_.:-]{1,64}',declared['dataset_id']) is None:
            raise ValueError('RECEIPT_REQUEST_COMPARISON_ID')
        requirements=strategy['implementation_identity']['requirements']
        if type(requirements) is not list or any(type(x) is not list or len(x)!=3 or type(x[0]) is not str or type(x[1]) is not list or any(type(t) is not str for t in x[1]) or type(x[2]) is not bool for x in requirements):
            raise ValueError('RECEIPT_REQUEST_COMPARISON_REQUIREMENTS')
        expected_comparison={**declared,'status':'CALLER_SUPPLIED_UNATTESTED','dataset_qualified':False,
                             'strategy_executed':'poc_next_minute',
                             'history_requirements':[{'dataset':x[0],'timeframes':x[1],'required':x[2],'coverage_verified':False} for x in requirements]}
        expected_checkpoint={'state':'COMPLETE_RESULT_ONLY','resumable':False,'events_processed':len(events),'request_sha256':request_sha256}
        if canonical_evidence(comparison)!=canonical_evidence(expected_comparison) or canonical_evidence(checkpoint)!=canonical_evidence(expected_checkpoint):
            raise ValueError('RECEIPT_REQUEST_COMPARISON_MISMATCH')


def verify_current_cached_receipt(raw, *, raw_sha256, run_id, request_sha256,
                                  strategy_id, strategy_version, implementation_fingerprint,
                                  execution_request_sha256, request_raw=None):
    """Exact current request/result relation, still only VERIFY_STORED_ONLY.

    No positive cache grant from caller-supplied raw hashes or comparison; the
    independent protected UNI terminal must authenticate both byte snapshots.
    """
    row = _decode(raw, raw_sha256)
    if (row.get('schema') != 'math.paper.result.v4'
            or row.get('execution_request_sha256') != _digest(execution_request_sha256)):
        raise ValueError('LINEAGE_MISMATCH')
    result=verify_stored_receipt(raw, raw_sha256=raw_sha256, run_id=run_id,
        request_sha256=request_sha256, strategy_id=strategy_id,
        strategy_version=strategy_version, expected_fingerprint=implementation_fingerprint)
    _verify_cached_request(row,request_raw,request_sha256)
    return result


def verify_original_cached_receipt(raw, *, original_result_raw, original_request_raw,
                                   raw_sha256, run_id, request_sha256, strategy_id,
                                   strategy_version, implementation_fingerprint,
                                   execution_request_sha256, request_raw):
    """Additional stored-only binding to independently provided original bytes.

    No recomputation, hash rewriting or runtime authority. UNI must supply the
    immutable authenticated original request/result/terminal association; matching
    caller-supplied bytes alone still establish NOT_ATTESTED, not parity.
    """
    if (type(raw) is not bytes or type(original_result_raw) is not bytes
            or not 0<len(raw)<=1048576 or not 0<len(original_result_raw)<=1048576
            or type(request_raw) is not bytes or type(original_request_raw) is not bytes
            or not 0<len(request_raw)<=262144 or not 0<len(original_request_raw)<=262144):
        raise ValueError('RECEIPT_ORIGINAL_BYTE_BOUND')
    if raw!=original_result_raw or request_raw!=original_request_raw:
        raise ValueError('RECEIPT_ORIGINAL_BYTES_MISMATCH')
    return verify_current_cached_receipt(raw,raw_sha256=raw_sha256,run_id=run_id,
        request_sha256=request_sha256,strategy_id=strategy_id,strategy_version=strategy_version,
        implementation_fingerprint=implementation_fingerprint,
        execution_request_sha256=execution_request_sha256,request_raw=request_raw)


# Versioned lineage sidecar for the existing journal. No second journal/store.
_REFERENCE_LIFECYCLE='math.paper.reference-lifecycle.v1.review'


def _reference_identity(row, bar, sequence, context_sha256, request_sha256):
    return {'schema':_REFERENCE_LIFECYCLE,'bar_sequence':sequence,'bar':bar,'source':row['source'],
            'policy':row['state']['policy'],'strategy':row['strategy']['fingerprint'],
            'context_sha256':context_sha256,'request_sha256':request_sha256}


def verify_reference_lifecycle(raw, *, original_lifecycle_raw, lifecycle_raw,
                               original_result_raw, original_request_raw, original_context_sha256, **binding):
    """Verify original event identities and explicit consumption evidence.

    This is structural stored-only review. ACTIVE is a historical declaration,
    never an authenticated current state or a resume grant. Durable publication
    requires UNI's original association; no new state is persisted here.
    """
    result=verify_original_cached_receipt(raw,original_result_raw=original_result_raw,
        original_request_raw=original_request_raw,**binding)
    if (type(lifecycle_raw) is not bytes or type(original_lifecycle_raw) is not bytes
            or not 0<len(lifecycle_raw)<=262144 or lifecycle_raw!=original_lifecycle_raw):
        raise ValueError('REFERENCE_ORIGINAL_LIFECYCLE_REQUIRED')
    trace=_decode(lifecycle_raw,sha256(lifecycle_raw).hexdigest())
    if canonical_evidence(trace)!=lifecycle_raw or set(trace)!={'schema','request_sha256','result_sha256','entries','context_sha256'} or trace['schema']!=_REFERENCE_LIFECYCLE:
        raise ValueError('REFERENCE_LIFECYCLE_SCHEMA')
    if trace['request_sha256']!=sha256(original_request_raw).hexdigest() or trace['result_sha256']!=sha256(raw).hexdigest():
        raise ValueError('REFERENCE_LIFECYCLE_ORIGINAL_IDENTITY')
    # The protected original context must bind the entire sidecar separately.
    if _digest(trace['context_sha256'])!=_digest(original_context_sha256):
        raise ValueError('REFERENCE_ORIGINAL_CONTEXT')
    row=json.loads(raw);events=json.loads(original_request_raw)['events'];entries=trace['entries']
    if type(entries) is not list or len(entries)>len(events):raise ValueError('REFERENCE_LIFECYCLE_BOUND')
    transitions={};exit_indices=set();entry_indices=set();last=0
    epoch=datetime(1970,1,1,tzinfo=timezone.utc)
    def stamp(i):return (epoch+timedelta(milliseconds=events[i-1]['event_ms'])).isoformat()
    for e in entries:
        if type(e) is not dict or set(e)!={'bar_sequence','entry_sequence','entry_time','exit_sequence','exit_time','state','reference_sha256'}:
            raise ValueError('REFERENCE_LIFECYCLE_ENTRY')
        b,i,x=e['bar_sequence'],e['entry_sequence'],e['exit_sequence'];state=e['state']
        if type(b) is not int or not last<b<=len(events) or events[b-1]['kind']!='closed_minute':raise ValueError('REFERENCE_BAR_SEQUENCE')
        last=b;bar=events[b-1];sym=bar['symbol'];start=bar['event_ms']
        identity=_reference_identity(row,bar,b,trace['context_sha256'],trace['request_sha256'])
        if e['reference_sha256']!=sha256(canonical_evidence(identity)).hexdigest():raise ValueError('REFERENCE_IDENTITY')
        if state not in ('PENDING','ACTIVE','CONSUMED','INVALIDATED','UNKNOWN'):raise ValueError('REFERENCE_STATE')
        if state=='CONSUMED':
            if type(i) is not int or not b<i<=len(events) or i in entry_indices:raise ValueError('REFERENCE_ENTRY_SEQUENCE')
            entry=events[i-1]
            if entry['kind']!='trade' or entry['symbol']!=sym or not start<=entry['event_ms']<start+60000:raise ValueError('REFERENCE_ENTRY_WINDOW')
            if any(z['symbol']==sym and z['kind'] in ('closed_minute','gap') for z in events[b:i-1]):raise ValueError('REFERENCE_INVALIDATED_BEFORE_ENTRY')
            if e['entry_time']!=stamp(i):raise ValueError('REFERENCE_ENTRY_TIME')
            entry_indices.add(i)
            if x is not None:
                if type(x) is not int or not i<x<=len(events) or x in exit_indices:raise ValueError('REFERENCE_EXIT_SEQUENCE')
                ex=events[x-1]
                if ex['kind']!='trade' or ex['symbol']!=sym:raise ValueError('REFERENCE_EXIT_EVENT')
                if e['exit_time']!=stamp(x):raise ValueError('REFERENCE_EXIT_TIME')
                exit_indices.add(x)
            elif e['exit_time'] is not None:raise ValueError('REFERENCE_UNCLOSED_EXIT')
            transitions[b]=(i,x,sym)
        elif any(v is not None for v in (i,x,e['entry_time'],e['exit_time'])):raise ValueError('REFERENCE_UNCONSUMED_ENTRY')
    # Every published bar must have a disposition. Validate terminal reference
    # presence without inferring consumption from an eligible neutral trade.
    bars={i for i,z in enumerate(events,1) if z['kind']=='closed_minute'}
    if bars!={e['bar_sequence'] for e in entries}:raise ValueError('REFERENCE_LIFECYCLE_ROSTER')
    if entry_indices & exit_indices:raise ValueError('REFERENCE_DUPLICATE_EVENT_EFFECT')
    expected_refs={};open_positions={};fills=[]
    by_bar={e['bar_sequence']:e for e in entries};by_entry={i:(b,x,sym) for b,(i,x,sym) in transitions.items()};by_exit={x:(i,sym) for i,x,sym in transitions.values() if x is not None}
    for i,z in enumerate(events,1):
        sym=z['symbol']
        if z['kind']=='closed_minute':expected_refs[sym]=i
        elif z['kind']=='gap':expected_refs.pop(sym,None)
        elif i in by_entry:
            b,x,_=by_entry[i]
            if sym in open_positions or expected_refs.get(sym)!=b:raise ValueError('REFERENCE_ENTRY_STATE')
            expected_refs.pop(sym);open_positions[sym]=i
        elif i in by_exit:
            entry,_=by_exit[i]
            if open_positions.get(sym)!=entry:raise ValueError('REFERENCE_EXIT_STATE')
            del open_positions[sym];fills.append((sym,stamp(i)))
    if [(f['symbol'],f['exit_time']) for f in row['fills']]!=fills or {s:p['entry_time'] for s,p in row['open_positions'].items()}!={s:stamp(i) for s,i in open_positions.items()}:
        raise ValueError('REFERENCE_FILL_POSITION_LINEAGE')
    if set(expected_refs)!=set(row['state']['reference']):raise ValueError('REFERENCE_TERMINAL_ROSTER')
    for sym,b in expected_refs.items():
        if by_bar[b]['state'] not in ('ACTIVE','PENDING','UNKNOWN') or row['state']['reference'][sym][0]!=(epoch+timedelta(milliseconds=events[b-1]['event_ms']-60000)).isoformat():raise ValueError('REFERENCE_TERMINAL_STATE')
    for e in entries:
        if e['state'] in ('ACTIVE','PENDING') and e['bar_sequence'] not in expected_refs.values():raise ValueError('REFERENCE_STALE_ACTIVE')
    return {**result,'reference_lifecycle':_REFERENCE_LIFECYCLE,'lifecycle_sha256':sha256(lifecycle_raw).hexdigest(),
            'reference_authority':False,'publication':'BLOCKED','resumable':False,
            'reference_state':'UNKNOWN' if any(e['state']=='UNKNOWN' for e in entries) else 'NOT_ATTESTED'}
