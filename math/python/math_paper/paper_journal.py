"""Math-owned journal event semantics, separate from UNI physical persistence.

The original v2 ACKs have no implementation fingerprint. They can be checked
against independent raw hashes but cannot authorize restart/reexecution. The
original transition is retained for a future qualified same-lineage controller.
"""
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re
from .paper import ClosedMinute, ExecutionTrade, _serialize
from .receipt_codec import canonical_json
from .paper_receipts import _decode, _digest

_EVENT_SCHEMA = "terminan.paper.event.v2"
_ACK_SCHEMA = "terminan.paper.event.ack.v2"
_STRATEGY = "poc_next_minute"
_FIELDS = {"schema", "sequence", "kind", "event_time"}
_OPTIONS = {"enabled": {"enabled"}, "closed_minute": {"poc", "complete"},
            "trade": {"price"}, "gap": set()}


def _utc(value):
    if type(value) is not str or len(value) > 32 or not value.endswith("+00:00"):
        raise ValueError("UTC timestamp required")
    parsed = datetime.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("canonical UTC timestamp required")
    return parsed


def _price(value):
    if type(value) is not str or len(value) > 64:
        raise ValueError("paper price must be a bounded Decimal string")
    try:
        price = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid paper price") from exc
    if not price.is_finite() or price <= 0 or not -100 <= price.adjusted() <= 100:
        raise ValueError("invalid paper price")
    return price


def _validate(event):
    if (type(event) is not dict or event.get("schema") != _EVENT_SCHEMA
            or type(event.get("sequence")) is not int
            or not 1 <= event["sequence"] < 2**63
            or type(event.get("kind")) is not str
            or event["kind"] not in _OPTIONS
            or set(event) != _FIELDS | _OPTIONS[event["kind"]]):
        raise ValueError("invalid paper journal event")
    _utc(event["event_time"])
    if event["kind"] == "enabled" and type(event["enabled"]) is not bool:
        raise ValueError("invalid paper enabled flag")
    if event["kind"] == "closed_minute":
        if type(event["complete"]) is not bool:
            raise ValueError("invalid paper completeness flag")
        _price(event["poc"])
    if event["kind"] == "trade":
        _price(event["price"])


def _available_at(event):
    stamp = _utc(event["event_time"])
    return stamp + timedelta(minutes=1) if event["kind"] == "closed_minute" else stamp


def _apply_event(engine,symbol,event):
    """Existing transition, not called by stored-only verification."""
    stamp=_utc(event['event_time']);kind=event['kind']
    if kind=='enabled':engine.enabled=event['enabled']
    elif kind=='closed_minute':engine.on_closed_minute(symbol,ClosedMinute(stamp,_price(event['poc']),event['complete']))
    elif kind=='gap':engine.on_gap(symbol)
    else:
        fill=engine.on_trade(ExecutionTrade(symbol,stamp,_price(event['price'])))
        if fill is not None:
            engine.fills.clear();return _serialize(asdict(fill))
    return None



def verify_stored_journal(rows, *, source_id, run_id, symbol, checkpoint):
    """Check exact v2 event/ACK bytes and independent hashes without reexecution.

    Each row is (event bytes, event SHA256, ACK bytes, ACK SHA256). Supplied
    hashes/checkpoint are not authenticity; UNI must authenticate the snapshot.
    No resume token, new ACK, active journal, or simulated fill is produced.
    """
    if (type(checkpoint) is not int or not 0 <= checkpoint <= 4096
            or type(rows) not in (tuple, list) or len(rows) != checkpoint):
        raise ValueError('JOURNAL_CHECKPOINT_BOUND')
    for value in (source_id, run_id):
        if type(value) is not str or re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', value) is None:
            raise ValueError('JOURNAL_IDENTITY')
    if type(symbol) is not str or re.fullmatch(r'[A-Z0-9]{2,30}', symbol) is None:
        raise ValueError('JOURNAL_SYMBOL')
    watermark = None
    verified = []
    remaining = 4194304  # bounded stored-only REVIEW profile, not a history cap
    for sequence, item in enumerate(rows, 1):
        if type(item) not in (tuple, list) or len(item) != 4:
            raise ValueError('JOURNAL_RAW_ROW')
        event_raw, event_sha, ack_raw, ack_sha = item
        if type(event_raw) is not bytes or type(ack_raw) is not bytes:
            raise ValueError('JOURNAL_RAW_BYTES_REQUIRED')
        remaining -= len(event_raw)+len(ack_raw)
        if remaining < 0:raise ValueError('JOURNAL_REVIEW_BYTE_BOUND')
        event = _decode(event_raw, event_sha)
        ack = _decode(ack_raw, ack_sha)
        _validate(event)
        if set(ack) != {'schema','source_id','run_id','symbol','strategy_id','strategy_version','checkpoint','event_sha256','event_time','ingested_at','fill','fill_id','provenance','execution_authority','trading_authorized'} or ack.get('provenance')!='CALLER_SUPPLIED_UNATTESTED':
            raise ValueError('JOURNAL_ACK_SHAPE')
        if ack['fill'] is not None and (type(ack['fill']) is not dict or set(ack['fill']) != {'symbol','side','entry','exit','reason','gross','fees','net','exit_time'}):
            raise ValueError('JOURNAL_HISTORICAL_FILL_SHAPE')
        if canonical_json(event) != event_raw or canonical_json(ack) != ack_raw:
            raise ValueError('JOURNAL_NONCANONICAL_RAW')
        available = _available_at(event)
        if (event['sequence'] != sequence or (watermark is not None and available < watermark)
                or ack.get('schema') != _ACK_SCHEMA or ack.get('source_id') != source_id
                or ack.get('run_id') != run_id or ack.get('symbol') != symbol
                or ack.get('strategy_id') != _STRATEGY or ack.get('strategy_version') != '2'
                or type(ack.get('checkpoint')) is not int or ack['checkpoint'] != sequence
                or ack.get('event_sha256') != event_sha or ack.get('event_time') != event['event_time']
                or ack.get('execution_authority') is not False or ack.get('trading_authorized') is not False
                or 'fill' not in ack or ack.get('fill_id') != ([source_id, run_id, sequence] if ack['fill'] is not None else None)):
            raise ValueError('JOURNAL_LINEAGE_OR_SEQUENCE_MISMATCH')
        _utc(ack['ingested_at'])
        if ack['fill'] is not None:
            fill=ack['fill']
            if (event['kind']!='trade' or fill['symbol']!=symbol or fill['side'] not in ('long','short')
                    or type(fill['reason']) is not str or not 1<=len(fill['reason'])<=64
                    or fill['exit_time']!=event['event_time']):
                raise ValueError('JOURNAL_HISTORICAL_FILL_IDENTITY')
            _price(fill['entry']);_price(fill['exit'])
            for key in ('gross','fees','net'):
                value=fill[key]
                if type(value) is not str or len(value)>128:
                    raise ValueError('JOURNAL_HISTORICAL_FILL_AMOUNT')
                try:number=Decimal(value)
                except InvalidOperation as exc:raise ValueError('JOURNAL_HISTORICAL_FILL_AMOUNT') from exc
                if not number.is_finite() or (key=='fees' and number<0):
                    raise ValueError('JOURNAL_HISTORICAL_FILL_AMOUNT')
        watermark = available
        verified.append((event_raw, event_sha, ack_raw, ack_sha))
    return {'mode': 'VERIFY_STORED_ONLY', 'checkpoint': checkpoint,
            'watermark': watermark.isoformat() if watermark else None,
            'rows': tuple(verified), 'runtime_parity': 'NOT_EVALUATED',
            'resumable': False, 'custody': 'NOT_ATTESTED', 'execution_authority': False}


def verify_cached_journal_ack(rows, *, source_id, run_id, symbol, checkpoint,
                              retry_event_raw, retry_event_sha256):
    """Resolve an exact historical retry from verified immutable bytes only.

    This is before any enabled/implementation check because an old identical
    ACK is not a new execution. No physical store or reexecution is invoked.
    UNI must authenticate the snapshot and terminal before returning it as a
    durable ACK. A new sequence never obtains admission from this function.
    """
    state=verify_stored_journal(rows,source_id=source_id,run_id=run_id,
                                symbol=symbol,checkpoint=checkpoint)
    event=_decode(retry_event_raw,retry_event_sha256);_validate(event)
    if canonical_json(event)!=retry_event_raw:
        raise ValueError('JOURNAL_NONCANONICAL_RETRY')
    sequence=event['sequence']
    if sequence>checkpoint:
        raise RuntimeError('JOURNAL_NEW_EVENT_REQUIRES_UNI_TERMINAL')
    stored_event,stored_digest,ack_raw,ack_digest=state['rows'][sequence-1]
    if retry_event_raw!=stored_event or retry_event_sha256!=stored_digest:
        raise ValueError('JOURNAL_SEQUENCE_CONFLICT')
    return {'mode':'VERIFY_STORED_ONLY','raw':ack_raw,'raw_sha256':ack_digest,
            'checkpoint':checkpoint,'sequence':sequence,'watermark':state['watermark'],
            'custody':'NOT_ATTESTED','resumable':False,'runtime_parity':'NOT_EVALUATED',
            'execution_authority':False,'trading_authorized':False}


def verify_original_cached_journal_ack(rows, *, original_rows, source_id, run_id,
                                        symbol, checkpoint, retry_event_raw,
                                        retry_event_sha256):
    """Bound stored ACK lookup against a separately acquired original snapshot.

    Historical event and ACK bytes/hashes are unchanged. No writes, replay,
    new sequence, retry to execution, terminal claim, active restart or second
    lifecycle. UNI must authenticate the snapshot/attempt and physical terminal.
    The result remains VERIFY_STORED_ONLY and NOT_ATTESTED.
    """
    if (type(checkpoint) is not int or not 0<=checkpoint<=4096
            or type(rows) not in (tuple,list) or type(original_rows) not in (tuple,list)
            or len(rows)!=checkpoint or len(original_rows)!=checkpoint):
        raise ValueError('JOURNAL_ORIGINAL_CHECKPOINT_BOUND')
    remaining=4194304
    for supplied,original in zip(rows,original_rows):
        for item in (supplied,original):
            if (type(item) not in (tuple,list) or len(item)!=4 or type(item[0]) is not bytes
                    or type(item[2]) is not bytes or not 0<len(item[0])<=1048576 or not 0<len(item[2])<=1048576):
                raise ValueError('JOURNAL_ORIGINAL_ROW_BYTES')
            _digest(item[1]);_digest(item[3])
        remaining-=len(supplied[0])+len(supplied[2])
        if remaining<0:raise ValueError('JOURNAL_REVIEW_BYTE_BOUND')
        if tuple(supplied)!=tuple(original):raise ValueError('JOURNAL_ORIGINAL_BYTES_MISMATCH')
    return verify_cached_journal_ack(rows,source_id=source_id,run_id=run_id,symbol=symbol,
        checkpoint=checkpoint,retry_event_raw=retry_event_raw,retry_event_sha256=retry_event_sha256)


_REFERENCE_ASSOCIATION='math.paper.reference-journal-association.v1.review'


def verify_original_reference_journal_ack(rows, *, original_rows, source_id, run_id,
        symbol, checkpoint, retry_event_raw, retry_event_sha256, association_raw,
        original_association_raw, original_association_sha256, result_raw, reference_binding):
    """Existing journal stored-only lookup with a versioned original association.

    This is the narrow complete single-symbol, enabled-from-start offline lane.
    Old v2 event/ACK bytes and digests stay unchanged. No writes, new sequence,
    migration, admission or resume. An independently authenticated original
    association and terminal remain UNI obligations, not a local hash grant.
    """
    from .receipt_codec import canonical_evidence
    from .paper_receipts import verify_reference_lifecycle
    if (type(checkpoint) is not int or not 2<=checkpoint<=1025
            or type(association_raw) is not bytes or type(original_association_raw) is not bytes
            or not 0<len(association_raw)<=4096 or association_raw!=original_association_raw):
        raise ValueError('REFERENCE_JOURNAL_ORIGINAL_ASSOCIATION')
    association=_decode(association_raw,original_association_sha256)
    if canonical_evidence(association)!=association_raw:
        raise ValueError('REFERENCE_JOURNAL_NONCANONICAL')
    ack=verify_original_cached_journal_ack(rows,original_rows=original_rows,source_id=source_id,
        run_id=run_id,symbol=symbol,checkpoint=checkpoint,retry_event_raw=retry_event_raw,
        retry_event_sha256=retry_event_sha256)
    if type(reference_binding) is not dict:
        raise ValueError('REFERENCE_JOURNAL_BINDING')
    verified=verify_reference_lifecycle(result_raw,**reference_binding)
    request_raw=reference_binding['original_request_raw'];request=json.loads(request_raw)
    result=json.loads(result_raw);trace=json.loads(reference_binding['original_lifecycle_raw'])
    pins=[{'sequence':i,'event_sha256':r[1],'ack_sha256':r[3]} for i,r in enumerate(original_rows,1)]
    expected={'schema':_REFERENCE_ASSOCIATION,'source_id':source_id,'run_id':run_id,'symbol':symbol,
              'checkpoint':checkpoint,'context_sha256':reference_binding['original_context_sha256'],
              'request_sha256':sha256(request_raw).hexdigest(),'result_sha256':sha256(result_raw).hexdigest(),
              'lifecycle_sha256':verified['lifecycle_sha256'],
              'journal_pins_sha256':sha256(canonical_evidence(pins)).hexdigest()}
    if canonical_evidence(association)!=canonical_evidence(expected):
        raise ValueError('REFERENCE_JOURNAL_ASSOCIATION_MISMATCH')
    events=request['events']
    if request['run_id']!=run_id or result['run_id']!=run_id or len(events)+1!=checkpoint or any(e['symbol']!=symbol for e in events):
        raise ValueError('REFERENCE_JOURNAL_ROSTER')
    initial=json.loads(original_rows[0][0]);initial_ack=json.loads(original_rows[0][2])
    if initial['kind']!='enabled' or initial['enabled'] is not True or initial_ack['fill'] is not None:
        raise ValueError('REFERENCE_JOURNAL_INITIAL_ENABLED')
    epoch=datetime(1970,1,1,tzinfo=timezone.utc)
    exits={e['exit_sequence'] for e in trace['entries'] if e['exit_sequence'] is not None}
    saved_fills=iter(result['fills']);last_bar=None
    for seq,(event,jrow) in enumerate(zip(events,original_rows[1:]),1):
        saved=json.loads(jrow[0]);saved_ack=json.loads(jrow[2]);kind=event['kind']
        stamp=epoch+timedelta(milliseconds=event['event_ms'])
        expected_time=stamp-timedelta(minutes=1) if kind=='closed_minute' else stamp
        if saved['kind']!=kind or _utc(saved['event_time'])!=expected_time:
            raise ValueError('REFERENCE_JOURNAL_EVENT_MISMATCH')
        if kind=='trade' and _price(saved['price'])!=_price(event['price']):
            raise ValueError('REFERENCE_JOURNAL_PRICE_MISMATCH')
        if kind=='closed_minute':
            if saved['complete'] is not True:raise ValueError('REFERENCE_JOURNAL_INCOMPLETE_BAR')
            last_bar=(seq,saved['poc'])
        fill=saved_ack['fill']
        if (fill is not None)!=(seq in exits):raise ValueError('REFERENCE_JOURNAL_FILL_SEQUENCE')
        if fill is not None:
            original=next(saved_fills,None)
            if original is None or any(fill[k]!=original[k] for k in ('symbol','side','reason','exit_time')) or any(Decimal(fill[k])!=Decimal(original[k]) for k in ('entry','exit','gross','fees','net')):
                raise ValueError('REFERENCE_JOURNAL_FILL_MISMATCH')
    if next(saved_fills,None) is not None:raise ValueError('REFERENCE_JOURNAL_FILL_ROSTER')
    # The still-retained final POC can be compared without recalculation.
    if symbol in result['state']['reference']:
        if last_bar is None or _price(last_bar[1])!=_price(result['state']['reference'][symbol][1]):
            raise ValueError('REFERENCE_JOURNAL_REFERENCE_VALUE')
    return {**ack,'reference_lifecycle':verified['reference_lifecycle'],
            'association_sha256':original_association_sha256,'reference_authority':False,
            'reference_state':verified['reference_state'],'publication':'BLOCKED','resumable':False}
