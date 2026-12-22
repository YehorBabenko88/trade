"""Math-produced sealed historical research run records (handoff API 1.1).

Provenance: donor YehorBabenko88/strattester, branch
agent7/gateway-canonical-owned-copy-20261111 (head dfb5a29), path
strattester/research/provenance.py, blob 410173bb39d9eff1cffd505a15f03ec714ba9fa9 (latest change 931f85f,
"restore producer-owned sealed research handoff with strict row validation").
Record schema, canonical digest, row-quality rules and validation reasons are
kept byte-compatible with the donor. Ownership changes:

* ``producer`` is ``'math'`` (the compute owner). ``validate`` also accepts the
  legacy ``'strattester'`` producer so historical records still replay.
* The donor ``snapshot_inputs`` read Strattester's SQLite market store
  directly. Math never reads a market store: ``freeze_inputs`` receives exact
  window rows from a caller-supplied adapter over Grid's versioned history
  API (``history.frozen_rows``) and applies the donor's grid/quality checks.

Digests establish integrity, not trust. Records never carry execution
authority; the consumer (Grid ``grid/research_handoff.accept_handoff``)
still admits them only against an owner-pinned receipt policy.
"""
from dataclasses import asdict, dataclass, is_dataclass
from hashlib import sha256
from types import MappingProxyType, SimpleNamespace
import json
import math
import re
import time
import uuid

from .research_execution import execute_frozen_strategy, require_execution_permission, step_ms

PRODUCER = 'math'
ACCEPTED_PRODUCERS = frozenset((PRODUCER, 'strattester'))
API_VERSION = {'major': 1, 'minor': 1}
_TIMEFRAME = '[1-9][0-9]*[mhd]'


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(value):
    return sha256(canonical(value)).hexdigest()


def _row_time(row):
    return row.get('open_time', row.get('ts', row.get('funding_time')))


def row_quality(dataset, row):
    if dataset == 'public_trades':
        dataset = 'public_trade_aggregates'
    if dataset not in ('candles', 'mark_price', 'index_price', 'premium_index',
                       'open_interest', 'funding', 'long_short_ratio', 'public_trade_aggregates'):
        return False

    def finite(value):
        return type(value) in (int, float) and abs(value) <= 1e100 and math.isfinite(value)
    if dataset in ('candles', 'mark_price', 'index_price', 'premium_index', 'open_interest'):
        if type(row.get('complete')) not in (bool, int) or row['complete'] != 1:
            return False
    if dataset in ('candles', 'mark_price', 'index_price', 'premium_index'):
        if not all(finite(row.get(k)) for k in ('open', 'high', 'low', 'close')):
            return False
        if not row['low'] <= row['open'] <= row['high'] or not row['low'] <= row['close'] <= row['high']:
            return False
    if dataset == 'candles':
        if min(row[k] for k in ('open', 'high', 'low', 'close')) <= 0:
            return False
        if not finite(row.get('volume')) or row['volume'] < 0:
            return False
        if row.get('turnover') is not None and (not finite(row['turnover']) or row['turnover'] < 0):
            return False
    fields = {'open_interest': ('value',), 'funding': ('rate',),
              'long_short_ratio': ('buy_ratio', 'sell_ratio', 'long_short_ratio'),
              'public_trade_aggregates': ('buy_volume', 'sell_volume', 'turnover', 'trade_count')}
    for key in fields.get(dataset, ()):
        if not finite(row.get(key)) or (dataset != 'funding' and row[key] < 0):
            return False
    return True


def validate(record):
    """Return None for a well-formed sealed record, else the donor reason code."""
    try:
        if not isinstance(record, dict) or not isinstance(record.get('producer_epoch'), str): return 'RECORD_INVALID'
        if type(record['api_version']['major']) is not int or type(record['api_version']['minor']) is not int or record['api_version'] != API_VERSION: return 'VERSION_UNSUPPORTED'
        if record['mode'] != 'HISTORICAL' or record['execution_authority'] is not False: return 'MODE_INVALID'
        if record['completion_receipt'] != digest({k: v for k, v in record.items() if k != 'completion_receipt'}): return 'RECEIPT_INVALID'
        if record['producer'] not in ACCEPTED_PRODUCERS: return 'IDENTITY_INVALID'
        uuid.UUID(record['producer_epoch'])
        d = record['dataset']
        if d['coverage'] != 'COMPLETE' or d['missing_data'] != []: return 'GAP'
        if not re.fullmatch('[0-9a-f]{64}', d['fingerprint']): return 'DATASET_INVALID'
        if d['fingerprint'] != digest(dict(dataset={k: v for k, v in d.items() if k != 'fingerprint'}, rows=record['input_snapshot'])): return 'DATASET_DIGEST_INVALID'
        if not isinstance(record['input_snapshot'], list) or not record['input_snapshot']: return 'DATASET_INVALID'
        for key in ('start_ms', 'end_ms'):
            if type(d[key]) is not int or d[key] < 0: return 'BOUNDS_INVALID'
        if d['start_ms'] > d['end_ms']: return 'BOUNDS_INVALID'
        descriptors = []
        for entry in record['input_snapshot']:
            if not isinstance(entry, dict) or not re.fullmatch(_TIMEFRAME, entry['timeframe']): return 'DATASET_INVALID'
            step = step_ms(entry['timeframe'])
            if d['start_ms'] % step or d['end_ms'] % step: return 'BOUNDS_INVALID'
            rows = entry['rows']
            if len(rows) != (d['end_ms'] - d['start_ms']) // step + 1: return 'GAP'
            for i, row in enumerate(rows):
                timestamp = _row_time(row)
                if type(timestamp) is not int or timestamp != d['start_ms'] + i * step: return 'GAP'
                if row.get('symbol', d['symbol']) != d['symbol'] or row.get('timeframe', entry['timeframe']) != entry['timeframe']: return 'DATASET_INVALID'
                if not row_quality(entry['dataset'], row): return 'DATA_QUALITY_INVALID'
            descriptors.append(dict(dataset=entry['dataset'], timeframe=entry['timeframe'], count=len(rows)))
        if descriptors != d['datasets'] or len({(x['dataset'], x['timeframe']) for x in descriptors}) != len(descriptors): return 'DATASET_INVALID'
        if d['timeframe'] != ','.join(sorted({x['timeframe'] for x in descriptors})): return 'DATASET_INVALID'
        if d['market_type'] not in ('spot', 'linear', 'inverse'): return 'MARKET_TYPE_INVALID'
        for key in ('source_identity', 'symbol', 'timeframe'):
            if not isinstance(d[key], str) or not d[key]: return 'IDENTITY_MISSING'
        for key in ('producer_identity', 'producer_epoch', 'source_revision', 'model', 'execution_assumptions'):
            if not record[key]: return 'IDENTITY_MISSING'
        if not re.fullmatch('[0-9a-f]{40}', record['source_revision']): return 'REVISION_INVALID'
        s = record['strategy']
        if not s['id'] or not s['version'] or not re.fullmatch('[0-9a-f]{64}', s['fingerprint']) or not isinstance(s['parameters'], dict): return 'STRATEGY_INVALID'
        if type(record['completed_at_ms']) is not int or record['completed_at_ms'] < 0: return 'COMPLETION_INVALID'
        if record['completed_at_ms'] < max(d['end_ms'] + step_ms(x['timeframe']) for x in descriptors): return 'COMPLETION_INVALID'
        if not isinstance(record['model'], dict) or not isinstance(record['execution_assumptions'], dict): return 'ASSUMPTIONS_INVALID'
        if not isinstance(record['metrics'], (dict, list, tuple)): return 'METRICS_INVALID'
        model = record['model']; assumptions = record['execution_assumptions']
        if not isinstance(model.get('kind'), str) or not model['kind'] or not isinstance(model.get('version'), str) or not model['version']: return 'MODEL_VERSION_MISSING'
        if not isinstance(assumptions.get('execution'), str) or not assumptions['execution']: return 'ASSUMPTIONS_INVALID'
        for key in ('fees', 'slippage'):
            if type(assumptions.get(key)) not in (int, float) or assumptions[key] < 0: return 'ASSUMPTIONS_INVALID'
        uuid.UUID(record['run_id']); canonical(record['metrics'])
        return None
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        return 'RECORD_INVALID'


@dataclass(frozen=True)
class FrozenCandle:
    """Detached candle view handed to strategies (attribute access like the donor Candle)."""
    symbol: str
    timeframe: str
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    turnover: float | None = None
    complete: bool = True


@dataclass(frozen=True, slots=True, init=False)
class FrozenDatasets:
    """Read interface over detached immutable input records, never a mutable source."""
    research_snapshot_active = True

    symbol: str
    entries: object

    def __init__(self, symbol, entries):
        # The receipt payload remains independently editable by its caller.
        # Encode rows and aggregates once; no mutable aliases enter the view.
        sealed = {}
        for key, entry in entries.items():
            dataset, _ = key
            rows = tuple(canonical(row) for row in entry['rows'])
            objects = (tuple(entry['objects']) if dataset == 'candles'
                       else tuple(canonical(row) for row in entry['objects']))
            sealed[key] = MappingProxyType(dict(
                rows=rows, objects=objects, times=tuple(entry['times'])))
        object.__setattr__(self, 'symbol', symbol)
        object.__setattr__(self, 'entries', MappingProxyType(sealed))

    def _entry(self, symbol, dataset, timeframe):
        if symbol != self.symbol:
            raise ValueError('snapshot symbol mismatch')
        return self.entries[(dataset, timeframe)]


    def evaluate_timed_history(self, symbol, start_ms, end_ms, decision_ms, request, *, cancel):
        """Opt-in local adapter to the existing timed history evaluator.

        The caller supplies source pins, not rows. Use only the exact frozen
        1m candle window; never infer source clocks or authenticate the pins.
        This is not a remote endpoint or a resource/authority grant.
        """
        from history_contract import evaluate_timed_request

        if (type(request) is not dict or 'rows' in request or
                type(decision_ms) is not int or
                type(request.get('decision_ms')) is not int or
                request['decision_ms'] != decision_ms):
            raise ValueError('TIMED_REQUEST_BINDING')
        market = request.get('market')
        if type(market) is not dict or market.get('symbol') != symbol:
            raise ValueError('TIMED_MARKET_BINDING')
        if (type(start_ms) is not int or type(end_ms) is not int or
                not 0 <= start_ms <= end_ms <= 2**53-1 or
                start_ms % 60000 or end_ms % 60000):
            raise ValueError('TIMED_WINDOW_BINDING')
        count = (end_ms - start_ms) // 60000 + 1
        if not 20 <= count <= 2000:
            raise ValueError('ROWS_OR_TRAIN')
        if cancel():
            raise InterruptedError('research cancelled')
        try:
            entry = self._entry(symbol, 'candles', '1m')
        except KeyError as exc:
            raise ValueError('TIMED_WINDOW_BINDING') from exc
        times, sealed = entry['times'], entry['rows']
        if (len(times) != count or len(sealed) != count or
                times[0] != start_ms or times[-1] != end_ms):
            raise ValueError('TIMED_WINDOW_BINDING')

        fields = ('open', 'high', 'low', 'close', 'volume', 'event_start_ms',
                  'event_end_ms', 'source_event_start_ms', 'source_event_end_ms',
                  'available_at_ms', 'watermark_ms', 'revision', 'source_receipt_hash')
        rows = []
        for i, raw in enumerate(sealed):
            if cancel():
                raise InterruptedError('research cancelled')
            row = json.loads(raw)
            if (times[i] != start_ms + i * 60000 or
                    type(row.get('event_start_ms')) is not int or
                    row['event_start_ms'] != times[i] or
                    any(key not in row for key in fields)):
                raise ValueError('TIMED_ROW_BINDING')
            rows.append({key: row[key] for key in fields})
        if cancel():
            raise InterruptedError('research cancelled')
        result = evaluate_timed_request(dict(request, rows=rows))
        if cancel():
            raise InterruptedError('research cancelled')
        return result

    def iter_candles(self, symbol, timeframe, start_ms=None, end_ms=None):
        return iter(x for x in self._entry(symbol, 'candles', timeframe)['objects']
                    if (start_ms is None or x.open_time >= start_ms) and (end_ms is None or x.open_time <= end_ms))

    def iter_public_trade_aggregates(self, symbol, timeframe, start_ms=None, end_ms=None):
        entry = self.entries.get(('public_trade_aggregates', timeframe)) or self.entries.get(('public_trades', timeframe))
        if symbol != self.symbol or entry is None:
            raise ValueError('snapshot mismatch')
        return (json.loads(raw) for raw, t in zip(entry['objects'], entry['times'])
                if (start_ms is None or t >= start_ms) and (end_ms is None or t <= end_ms))

    def coverage(self, symbol, dataset, timeframe='1m', **kwargs):
        times = [t for t in self._entry(symbol, dataset, timeframe)['times']
                 if (kwargs.get('start_ms') is None or t >= kwargs['start_ms'])
                 and (kwargs.get('end_ms') is None or t <= kwargs['end_ms'])]
        return SimpleNamespace(count=len(times), gaps=(), earliest=times[0] if times else None, latest=times[-1] if times else None)

    def validate_range(self, symbol, dataset, timeframe, start_ms, end_ms, step_ms):
        entry = self._entry(symbol, dataset, timeframe)
        selected = [(t, raw) for t, raw in zip(entry['times'], entry['rows'])
                    if start_ms <= t <= end_ms]
        if step_ms <= 0 or end_ms < start_ms or (end_ms - start_ms) % step_ms:
            return False
        return (len(selected) == (end_ms - start_ms) // step_ms + 1
                and all(t == start_ms + i * step_ms and
                        _row_time(row := json.loads(raw)) == t and row_quality(dataset, row)
                        for i, (t, raw) in enumerate(selected)))


_SUPPORTED = frozenset(('candles', 'mark_price', 'index_price', 'premium_index', 'open_interest',
                        'funding', 'long_short_ratio', 'public_trades', 'public_trade_aggregates'))


def freeze_inputs(definition, history, symbol, start_ms, end_ms, *, cancelled=lambda: False):
    """Freeze every declared dataset from adapter-supplied exact window rows.

    ``history.frozen_rows(symbol, dataset, timeframe, start_ms, end_ms)`` is the
    versioned history adapter boundary; it returns an ordered sequence of row
    mappings. Rows are deep-copied through canonical JSON so the frozen record
    cannot alias caller state. Gaps, off-grid rows, bad quality or identity
    mismatches fail closed exactly like the donor snapshot.
    """
    if type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms <= end_ms <= 2**53-1:
        raise ValueError('BOUNDS_INVALID')
    # Validate the complete descriptor roster before any adapter effect.
    # Exact repeated windows share one read; no resource tariff is implied.
    windows = {}
    for req in definition.requirements:
        dataset = getattr(req.dataset, 'value', req.dataset)
        if dataset not in _SUPPORTED:
            raise ValueError('DATASET_ADAPTER_UNAVAILABLE')
        for tf in req.timeframes or ('1m',):
            if not re.fullmatch(_TIMEFRAME, tf):
                raise ValueError('TIMEFRAME_INVALID')
            step = step_ms(tf)
            if start_ms % step or end_ms % step:
                raise ValueError('BOUNDS_UNALIGNED')
            expected = (end_ms - start_ms) // step + 1
            windows.setdefault((dataset, tf), (step, expected))
    entries = {}
    for (dataset, tf), (step, expected) in windows.items():
        if cancelled():
            raise RuntimeError('CANCELLED')
        supplied = history.frozen_rows(symbol, dataset, tf, start_ms, end_ms)
        if cancelled():
            raise RuntimeError('CANCELLED')
        # Refuse the wrong cardinality before walking or copying the adapter
        # sequence. This is a structural check, not a resource reservation.
        try:
            supplied_count = len(supplied)
        except TypeError as exc:
            raise ValueError('DATASET_INVALID') from exc
        if supplied_count != expected:
            raise ValueError('GAP')
        if not all(isinstance(x, dict) for x in supplied):
            raise ValueError('DATASET_INVALID')
        rows = json.loads(canonical(list(supplied)))
        times = [_row_time(x) for x in rows]
        if (len(times) != expected or any(type(t) is not int or t != start_ms + i * step for i, t in enumerate(times))
                or any(not row_quality(dataset, x) for x in rows)):
            raise ValueError('GAP')
        if any(x.get('symbol', symbol) != symbol or x.get('timeframe', tf) != tf for x in rows):
            raise ValueError('DATASET_IDENTITY_MISMATCH')
        if dataset == 'candles':
            objects = tuple(FrozenCandle(symbol, tf, x['open_time'] if 'open_time' in x else x['ts'],
                                         x['open'], x['high'], x['low'], x['close'], x['volume'],
                                         x.get('turnover')) for x in rows)
        elif dataset in ('public_trades', 'public_trade_aggregates'):
            objects = tuple(dict(x) for x in rows)
        else:
            objects = ()
        entries[(dataset, tf)] = {'objects': objects, 'rows': rows, 'times': times}
    if not entries:
        raise ValueError('DATASET_MISSING')
    if cancelled():
        raise RuntimeError('CANCELLED')
    return (FrozenDatasets(symbol, entries),
            [dict(dataset=k[0], timeframe=k[1], rows=v['rows']) for k, v in sorted(entries.items())])


def execute_owned(definition, history, symbol, start_ms, end_ms, result_store, *, source_identity,
                  market_type, producer_identity, source_revision, model, execution_assumptions,
                  parameters=None, checkpoint=None, lease_validator=lambda: True, cancelled=lambda: False,
                  research_permission=None, closed_before_ms=None, clock_ms=None):
    """Freeze the exact strategy input before execution; publish once after successful return.

    ``result_store`` is the caller's owned-run persistence port (``producer_epoch``,
    ``begin_owned``, ``complete_owned``, ``abort_owned``); Math holds no store.
    """
    require_execution_permission(definition, research_permission)
    if checkpoint is not None: raise ValueError('CHECKPOINT_BINDING_UNAVAILABLE')
    if parameters: raise ValueError('PARAMETERS_ADAPTER_UNAVAILABLE')
    if type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms <= end_ms <= 2**53-1: raise ValueError('BOUNDS_INVALID')
    if any(getattr(req, 'lookback_ms', None) is not None for req in definition.requirements):
        raise ValueError('LOOKBACK_BINDING_UNAVAILABLE')
    closed_before_ms = time.time_ns() // 1000000 if closed_before_ms is None else closed_before_ms
    if type(closed_before_ms) is not int or not 0 <= closed_before_ms <= 2**53-1:
        raise ValueError('CLOSED_CUTOFF_INVALID')
    for req in definition.requirements:
        for timeframe in req.timeframes or ('1m',):
            if end_ms + step_ms(timeframe) > closed_before_ms:
                raise ValueError('INPUT_WINDOW_NOT_CLOSED')
    frozen, payload = freeze_inputs(definition, history, symbol, start_ms, end_ms, cancelled=cancelled)
    timeframes = sorted({x['timeframe'] for x in payload})
    dataset = dict(source_identity=source_identity, market_type=market_type, symbol=symbol, timeframe=','.join(timeframes),
                   start_ms=start_ms, end_ms=end_ms, coverage='COMPLETE', missing_data=[],
                   datasets=[dict(dataset=x['dataset'], timeframe=x['timeframe'], count=len(x['rows'])) for x in payload])
    dataset['fingerprint'] = digest(dict(dataset=dataset, rows=payload))
    run_id = str(uuid.uuid4())
    result_store.begin_owned(run_id)
    try:
        if cancelled(): raise RuntimeError('CANCELLED')
        result = execute_frozen_strategy(definition, frozen, symbol, checkpoint=checkpoint, start_ms=start_ms, end_ms=end_ms,
                                         research_permission=research_permission, cancel=cancelled, closed_before_ms=closed_before_ms,
                                         timed_source_binding=(source_identity, source_revision, market_type))
        if cancelled() or not lease_validator(): raise RuntimeError('PUBLICATION_FENCED')
        output = asdict(result.output) if is_dataclass(result.output) else result.output
        completed = time.time_ns() // 1000000 if clock_ms is None else clock_ms()
        record = dict(api_version=dict(API_VERSION), producer=PRODUCER, producer_identity=producer_identity,
                      source_revision=source_revision, producer_epoch=result_store.producer_epoch, run_id=run_id, mode='HISTORICAL', execution_authority=False,
                      input_snapshot=payload, dataset=dataset, strategy=dict(id=result.strategy_id, version=result.strategy_version, fingerprint=result.fingerprint, parameters=parameters or {}),
                      model=model, execution_assumptions=execution_assumptions, completed_at_ms=completed, metrics=output)
        record['completion_receipt'] = digest(record)
        reason = validate(record)
        if reason: raise ValueError(reason)
        result_store.complete_owned(run_id, record, lease_validator)
        return result
    except BaseException:
        result_store.abort_owned(run_id)
        raise
