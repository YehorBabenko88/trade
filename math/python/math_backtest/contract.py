"""Versioned backtest job contract: ``math.backtest.job.v1`` -> ``math.backtest.result.v1``.

This is the process boundary Grid uses to have Math run a strategy test
(Grid job type ``math.backtest.v1``). Grid writes ``request.json`` and one
``math.backtest.market-history.v1`` document per symbol, then runs::

    python -m math_backtest run-job --request R --history-dir D --result OUT

``run_backtest(request, histories)`` is the pure core of that command: no
clock, no randomness, no environment, no files, no network. It reuses the
existing backtest engine unchanged: each history document is loaded by
``market_store.load_market_history`` into a ``MemoryMarketStore`` and the
registered strategy (``strategies.registry.default_registry``) is executed by
``engine.executor.execute_strategy`` over the request window.

Request (``math.backtest.job.v1``), closed key sets::

    {"schema": "math.backtest.job.v1", "job_id": str,
     "strategy": {"id": str, "version": str, "parameters": {}},
     "symbols": [str, ...], "start_ms": int, "end_ms": int, "timeframe": "1m"|...,
     "initial_capital": "<decimal str>" (optional), "options": {} (optional)}

* ``job_id``: 1..128 chars of ``[A-Za-z0-9._:-]``, starting alphanumeric.
* ``symbols``: 1..256 unique ASCII alphanumeric strings (1..64 chars).
* ``start_ms``/``end_ms``: ints in ``0..2**53-1``, ``start_ms <= end_ms``,
  both aligned to ``timeframe``; the window is inclusive.
* ``timeframe``: one of ``market_store.TIMEFRAME_MS`` and one the strategy's
  candle requirement accepts.
* ``strategy.parameters`` / ``options``: must be empty objects in v1 (no
  registered strategy declares parameters; no options are defined). For
  ``legacy_grid@1.0`` the literal ``strategy.parameters.variant`` key is
  refused as ``UNSUPPORTED_VARIANT_SELECTION``; it is not a selector.
* ``initial_capital``: positive plain decimal string (``"1000"``, ``"250.5"``).

Result (``math.backtest.result.v1``)::

    {"schema": "math.backtest.result.v1", "job_id": str,
     "status": "COMPLETED"|"FAILED", "error": null|<code>,
     "request_sha256": hex, "history_sha256": {SYMBOL: hex},
     "metrics": {...}, "trades": int, "math_version": str,
     "execution_authority": false, "trading_authorized": false}

``request_sha256`` / ``history_sha256`` are SHA-256 of the canonical JSON
encoding (``canonical_json``: sorted keys, compact separators, ASCII, no NaN)
of the request and of each history document. ``canonical_result_bytes`` is
the exact byte encoding the CLI writes; identical inputs give identical bytes.
A refused input yields ``status="FAILED"`` with one stable error code (see
``ERROR_CODES``); ``run_backtest`` raises only on programming errors (crash).

Metrics (``COMPLETED``)::

    {"per_symbol": {SYMBOL: {"candles_processed": int, "output_sha256": hex,
                             "strategy_fingerprint": hex,
                             "variants": {NAME: {"trades": int, "wins": int, "losses": int,
                                                  "gross_pnl": dec, "fees": dec, "net_pnl": dec,
                                                  "return_on_capital": dec (if initial_capital)}}}}}

Money values are decimal strings: each total is summed exactly over the finite
binary64 trade values and rounded once (the ``research.statistics`` rule), so it
does not depend on trade order; non-finite inputs or an unrepresentable total
are a non-finite metric. ``trades`` is the number of closed trades over all
symbols and variants. ``output_sha256`` pins the full strategy output.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from decimal import Context, Decimal

from fractions import Fraction

from .engine.executor import execute_strategy, requirements_ready
from .research.statistics import _finite_fraction
from math_resource_budget import BudgetCounter, BudgetExceeded, BudgetLimits
from .market_store import TIMEFRAME_MS, MAX_ROWS, _SECTIONS, MarketHistoryError, load_market_history
from .strategies.registry import default_registry

JOB_SCHEMA = 'math.backtest.job.v1'
RESULT_SCHEMA = 'math.backtest.result.v1'
# Kept equal to ``[project].version`` in pyproject.toml (pinned by a test). A
# constant, not installed metadata, so every node reports the same bytes.
MATH_VERSION = '0.1.2'
MAX_SAFE_INT = 2 ** 53 - 1
MAX_SYMBOLS = 256
# Candidate logical job ceilings reuse the existing individual upper bounds.
# These are admission limits, NOT a measured RSS/CPU or scheduler reservation.
MAX_JOB_BYTES = 1 << 30
MAX_JOB_ROWS = MAX_ROWS


def new_job_budget():
    """One single-owner ledger for raw request/history bytes and history rows."""
    return BudgetCounter(BudgetLimits(max_ops=MAX_JOB_ROWS, max_read_bytes=MAX_JOB_BYTES,
                                      max_write_bytes=0, max_live_bytes=0, max_output_bytes=0))

_REQUIRED_KEYS = frozenset(('schema', 'job_id', 'strategy', 'symbols', 'start_ms', 'end_ms', 'timeframe'))
_OPTIONAL_KEYS = frozenset(('initial_capital', 'options'))
_STRATEGY_KEYS = frozenset(('id', 'version', 'parameters'))
_JOB_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
_SYMBOL = re.compile(r'[A-Za-z0-9]{1,64}')
_STRATEGY_TOKEN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')
_DECIMAL = re.compile(r'(0|[1-9][0-9]{0,29})(\.[0-9]{1,18})?')

ERROR_CODES = frozenset((
    # request
    'INVALID_REQUEST', 'UNSUPPORTED_SCHEMA', 'UNKNOWN_FIELD', 'MISSING_FIELD', 'INVALID_JOB_ID',
    'INVALID_STRATEGY', 'UNKNOWN_STRATEGY', 'UNSUPPORTED_PARAMETERS', 'UNSUPPORTED_VARIANT_SELECTION', 'INVALID_SYMBOLS',
    'INVALID_WINDOW', 'INVALID_TIMEFRAME', 'UNSUPPORTED_TIMEFRAME', 'INVALID_DECIMAL',
    'UNSUPPORTED_OPTION',
    # history
    'HISTORY_MISSING', 'HISTORY_INVALID', 'HISTORY_SYMBOL_MISMATCH', 'HISTORY_WINDOW_NOT_COVERED',
    'HISTORY_INCOMPLETE',
    # CLI file handling (see __main__)
    'INVALID_JSON', 'REQUEST_UNREADABLE', 'HISTORY_UNREADABLE',
))


class ContractError(ValueError):
    """Refused input; ``code`` is one of ``ERROR_CODES``."""

    def __init__(self, code, detail=''):
        if code not in ERROR_CODES:
            raise AssertionError(f'unregistered error code {code!r}')
        super().__init__(f'{code}: {detail}' if detail else code)
        self.code = code
        self.detail = detail


def canonical_json(value) -> bytes:
    """Canonical JSON bytes: sorted keys, compact, ASCII, NaN/Infinity refused."""
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                      allow_nan=False).encode('ascii')


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_result_bytes(result) -> bytes:
    return canonical_json(result)


def _is_int(value):
    return type(value) is int and 0 <= value <= MAX_SAFE_INT


def _token(value):
    return type(value) is str and _STRATEGY_TOKEN.fullmatch(value) is not None


def _strategy_definition(registry, strategy_id, version):
    for item in registry.discover():
        if item.id == strategy_id and item.version == version and item.enabled:
            return item
    return None


def _candle_timeframes(definition):
    for req in definition.requirements:
        if getattr(req.dataset, 'value', req.dataset) == 'candles':
            return tuple(req.timeframes or ('1m',))
    return ()


def validate_request(request, registry=None):
    """Check a ``math.backtest.job.v1`` request; return the strategy definition.

    Raises ``ContractError`` with the first failing rule's code.
    """
    if type(request) is not dict:
        raise ContractError('INVALID_REQUEST', 'request must be a JSON object')
    try:
        canonical_json(request)
    except (TypeError, ValueError) as exc:
        raise ContractError('INVALID_REQUEST', 'request is not canonical JSON') from exc
    if request.get('schema') != JOB_SCHEMA:
        raise ContractError('UNSUPPORTED_SCHEMA', repr(request.get('schema')))
    unknown = set(request) - _REQUIRED_KEYS - _OPTIONAL_KEYS
    if unknown:
        raise ContractError('UNKNOWN_FIELD', ','.join(sorted(unknown)))
    missing = _REQUIRED_KEYS - set(request)
    if missing:
        raise ContractError('MISSING_FIELD', ','.join(sorted(missing)))
    if type(request['job_id']) is not str or not _JOB_ID.fullmatch(request['job_id']):
        raise ContractError('INVALID_JOB_ID')
    strategy = request['strategy']
    if type(strategy) is not dict or set(strategy) != _STRATEGY_KEYS:
        raise ContractError('INVALID_STRATEGY', 'strategy must have exactly id, version, parameters')
    if not _token(strategy['id']) or not _token(strategy['version']) or type(strategy['parameters']) is not dict:
        raise ContractError('INVALID_STRATEGY')
    symbols = request['symbols']
    if (type(symbols) is not list or not 1 <= len(symbols) <= MAX_SYMBOLS
            or any(type(s) is not str or not _SYMBOL.fullmatch(s) for s in symbols)
            or len(set(symbols)) != len(symbols)):
        raise ContractError('INVALID_SYMBOLS')
    timeframe = request['timeframe']
    if type(timeframe) is not str or timeframe not in TIMEFRAME_MS:
        raise ContractError('INVALID_TIMEFRAME', repr(timeframe))
    start_ms, end_ms = request['start_ms'], request['end_ms']
    if not _is_int(start_ms) or not _is_int(end_ms):
        raise ContractError('INVALID_WINDOW', 'start_ms/end_ms must be ints in 0..2**53-1')
    if start_ms > end_ms:
        raise ContractError('INVALID_WINDOW', 'start_ms > end_ms')
    step = TIMEFRAME_MS[timeframe]
    if start_ms % step or end_ms % step:
        raise ContractError('INVALID_WINDOW', f'window not aligned to {timeframe}')
    if 'initial_capital' in request:
        capital = request['initial_capital']
        if type(capital) is not str or not _DECIMAL.fullmatch(capital) or Decimal(capital) <= 0:
            raise ContractError('INVALID_DECIMAL', 'initial_capital')
    if 'options' in request:
        if type(request['options']) is not dict:
            raise ContractError('UNSUPPORTED_OPTION', 'options must be an object')
        if request['options']:
            raise ContractError('UNSUPPORTED_OPTION', ','.join(sorted(request['options'])))
    definition = _strategy_definition(registry or default_registry(), strategy['id'], strategy['version'])
    if definition is None:
        raise ContractError('UNKNOWN_STRATEGY', f"{strategy['id']}@{strategy['version']}")
    if (definition.id, definition.version) == ('legacy_grid', '1.0') and 'variant' in strategy['parameters']:
        raise ContractError('UNSUPPORTED_VARIANT_SELECTION')
    if strategy['parameters']:
        raise ContractError('UNSUPPORTED_PARAMETERS', ','.join(sorted(strategy['parameters'])))
    if timeframe not in _candle_timeframes(definition):
        raise ContractError('UNSUPPORTED_TIMEFRAME', f'{definition.id} needs {_candle_timeframes(definition)}')
    return definition


def _request_digest(request):
    try:
        return sha256_hex(canonical_json(request))
    except (TypeError, ValueError):
        return sha256_hex(b'')


def _job_id(request):
    job_id = request.get('job_id') if type(request) is dict else None
    return job_id if type(job_id) is str and _JOB_ID.fullmatch(job_id) else ''


def failed_result(request, code, *, request_sha256=None, history_sha256=None):
    """``FAILED`` result for a refused input (``code`` from ``ERROR_CODES``)."""
    if code not in ERROR_CODES:
        raise AssertionError(f'unregistered error code {code!r}')
    return {
        'schema': RESULT_SCHEMA, 'job_id': _job_id(request), 'status': 'FAILED', 'error': code,
        'request_sha256': request_sha256 if request_sha256 is not None else _request_digest(request),
        'history_sha256': dict(history_sha256 or {}), 'metrics': {}, 'trades': 0,
        'math_version': MATH_VERSION, 'execution_authority': False, 'trading_authorized': False,
    }


def _decimal_str(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError('non-finite metric')
    d = Decimal(repr(value))
    return '0' if d == 0 else format(d.normalize(Context(prec=1000)), 'f')


def _exact_total(values):
    """Exact sum of finite binary64 values, rounded once (same rule as
    ``research.statistics.evaluate_trades``): no order-dependent intermediate
    overflow; an unrepresentable total is a non-finite metric."""
    total = sum((_finite_fraction(v) if not isinstance(v, Fraction) else v for v in values), Fraction(0))
    try:
        return float(total)
    except OverflowError as exc:
        raise ValueError('non-finite metric') from exc


def _variant_metrics(trades, capital):
    try:
        nets = [_finite_fraction(t['net_pnl']) for t in trades]
    except ValueError as exc:
        raise ValueError('non-finite metric') from exc
    out = {
        'trades': len(trades),
        'wins': sum(1 for x in nets if x > 0),
        'losses': sum(1 for x in nets if x < 0),
        'gross_pnl': _decimal_str(_exact_total(t['gross_pnl'] for t in trades)),
        'fees': _decimal_str(_exact_total(t['fees'] for t in trades)),
        'net_pnl': _decimal_str(_exact_total(nets)),
    }
    if capital is not None:
        ratio = Context(prec=28).divide(Decimal(out['net_pnl']), capital)
        out['return_on_capital'] = '0' if ratio == 0 else format(ratio.normalize(Context(prec=28)), 'f')
    return out


def _symbol_metrics(result, capital):
    output = result.output
    try:
        output_sha256 = sha256_hex(canonical_json(output))
    except (TypeError, ValueError) as exc:  # strategy bug: crash, not a refusal
        raise RuntimeError('strategy output is not canonical JSON') from exc
    metrics = {'strategy_fingerprint': result.fingerprint, 'output_sha256': output_sha256}
    trades = 0
    if isinstance(output, dict):
        if type(output.get('candles_processed')) is int:
            metrics['candles_processed'] = output['candles_processed']
        variants = output.get('variants')
        if isinstance(variants, dict):
            metrics['variants'] = {}
            for name in sorted(variants):
                rows = variants[name].get('trades', []) if isinstance(variants[name], dict) else []
                metrics['variants'][name] = _variant_metrics(rows, capital)
                trades += len(rows)
    return metrics, trades


def _admit_history_rows(doc, budget):
    """Charge every history section on the caller's single job ledger."""
    if isinstance(doc, dict):
        for section in _SECTIONS:
            rows = doc.get(section, [])
            if isinstance(rows, list):
                budget.charge('enumeration', ops=len(rows))


def run_backtest(request, histories, *, registry=None, _budget=None):
    """Run one ``math.backtest.job.v1`` request over in-memory history documents.

    ``histories`` maps symbol -> ``math.backtest.market-history.v1`` document.
    Returns a ``math.backtest.result.v1`` dict (``FAILED`` for refused input).
    """
    request_sha256 = _request_digest(request)
    try:
        definition = validate_request(request, registry)
    except ContractError as exc:
        return failed_result(request, exc.code, request_sha256=request_sha256)
    # Direct in-memory callers have not admitted their rows yet. Count all
    # sections, including rows outside the window, before expanding any store.
    budget = new_job_budget() if _budget is None else _budget
    try:
        for symbol in sorted(request['symbols']):
            doc = histories.get(symbol) if isinstance(histories, dict) else None
            _admit_history_rows(doc, budget)
    except BudgetExceeded:
        return failed_result(request, 'HISTORY_INVALID', request_sha256=request_sha256)
    return _execute_admitted_backtest(request, histories, definition, request_sha256)


def _execute_admitted_backtest(request, histories, definition, request_sha256):
    """Internal execution phase: caller validated request and charged ALL rows.

    The CLI admits each decoded document before reading the next one; the
    public in-memory entry point above admits the whole batch. Neither path
    charges rows twice. History validation and canonical hashes stay here.
    """
    start_ms, end_ms = request['start_ms'], request['end_ms']
    capital = Decimal(request['initial_capital']) if 'initial_capital' in request else None
    history_sha256, stores = {}, {}
    for symbol in sorted(request['symbols']):
        doc = histories.get(symbol) if isinstance(histories, dict) else None
        if doc is None:
            return failed_result(request, 'HISTORY_MISSING', request_sha256=request_sha256,
                                 history_sha256=history_sha256)
        try:
            history_sha256[symbol] = sha256_hex(canonical_json(doc))
        except (TypeError, ValueError):
            return failed_result(request, 'HISTORY_INVALID', request_sha256=request_sha256,
                                 history_sha256=history_sha256)
        if not isinstance(doc, dict) or doc.get('symbol') != symbol:
            return failed_result(request, 'HISTORY_SYMBOL_MISMATCH', request_sha256=request_sha256,
                                 history_sha256=history_sha256)
        try:
            store = load_market_history(doc, start_ms=start_ms, end_ms=end_ms)
        except MarketHistoryError:
            return failed_result(request, 'HISTORY_INVALID', request_sha256=request_sha256,
                                 history_sha256=history_sha256)
        if not doc['start_ms'] <= start_ms or not end_ms <= doc['end_ms']:
            return failed_result(request, 'HISTORY_WINDOW_NOT_COVERED', request_sha256=request_sha256,
                                 history_sha256=history_sha256)
        if not requirements_ready(definition, store, symbol, start_ms=start_ms, end_ms=end_ms):
            return failed_result(request, 'HISTORY_INCOMPLETE', request_sha256=request_sha256,
                                 history_sha256=history_sha256)
        stores[symbol] = store
    per_symbol, trades = {}, 0
    for symbol in sorted(stores):
        result = execute_strategy(definition, stores[symbol], symbol, start_ms=start_ms, end_ms=end_ms)
        per_symbol[symbol], count = _symbol_metrics(result, capital)
        trades += count
    return {
        'schema': RESULT_SCHEMA, 'job_id': request['job_id'], 'status': 'COMPLETED', 'error': None,
        'request_sha256': request_sha256, 'history_sha256': history_sha256,
        'metrics': {'per_symbol': per_symbol}, 'trades': trades, 'math_version': MATH_VERSION,
        'execution_authority': False, 'trading_authorized': False,
    }


def parse_json_strict(data: bytes):
    """Parse JSON bytes; refuse duplicate keys, NaN/Infinity and non-UTF-8 (``INVALID_JSON``)."""
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise ContractError('INVALID_JSON', f'duplicate key {key!r}')
            out[key] = value
        return out

    def constant(name):
        raise ContractError('INVALID_JSON', f'non-finite {name}')

    try:
        text = data.decode('utf-8')
        return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except ContractError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ContractError('INVALID_JSON', type(exc).__name__) from exc


__all__ = ['JOB_SCHEMA', 'RESULT_SCHEMA', 'MATH_VERSION', 'ERROR_CODES', 'ContractError',
           'canonical_json', 'canonical_result_bytes', 'validate_request', 'run_backtest',
           'failed_result', 'parse_json_strict', 'sha256_hex']
