"""``math.backtest.job.v1`` -> ``math.backtest.result.v1`` contract and ``run-job`` CLI.

The end-to-end cases run the real registered strategy ``legacy_grid@1.0`` (the
only strategy in ``default_registry``) through ``execute_strategy`` over a
synthetic ``math.backtest.market-history.v1`` document built here (240 one-minute
candles, a sine wave around 100 that crosses hourly highs/lows so trades occur).
"""
import copy
import hashlib
import json
import math
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from math_backtest import contract
from math_backtest.__main__ import main as cli_main
from math_backtest.contract import (ERROR_CODES, JOB_SCHEMA, MATH_VERSION, RESULT_SCHEMA, ContractError,
                                    canonical_json, canonical_result_bytes, parse_json_strict, run_backtest,
                                    validate_request)

ROOT = Path(__file__).resolve().parents[2]
START = 1_700_000_040_000 // 60_000 * 60_000
N = 240
RESULT_KEYS = {'schema', 'job_id', 'status', 'error', 'request_sha256', 'history_sha256', 'metrics',
               'trades', 'math_version', 'execution_authority', 'trading_authorized'}


def history(symbol='BTCUSDT', n=N, start=START, phase=0.0):
    rows = []
    for i in range(n):
        o = 100 + 3 * math.sin((i + phase) / 9.0) + 0.01 * i
        c = 100 + 3 * math.sin((i + 1 + phase) / 9.0) + 0.01 * (i + 1)
        rows.append({'open_time': start + i * 60_000, 'open': repr(round(o, 4)),
                     'high': repr(round(max(o, c) + 0.4, 4)), 'low': repr(round(min(o, c) - 0.4, 4)),
                     'close': repr(round(c, 4)), 'volume': '10'})
    return {'schema': 'math.backtest.market-history.v1', 'symbol': symbol, 'start_ms': start,
            'end_ms': start + (n - 1) * 60_000, 'candles_1m': rows}


def request(**over):
    req = {'schema': JOB_SCHEMA, 'job_id': 'job-1',
           'strategy': {'id': 'legacy_grid', 'version': '1.0', 'parameters': {}},
           'symbols': ['BTCUSDT'], 'start_ms': START, 'end_ms': START + (N - 1) * 60_000,
           'timeframe': '1m', 'initial_capital': '1000'}
    req.update(over)
    return req


def histories(*symbols):
    return {s: history(s, phase=i * 5.0) for i, s in enumerate(symbols or ('BTCUSDT',))}


# ---------------------------------------------------------------- contract


def test_completed_result_shape_and_real_strategy_metrics():
    result = run_backtest(request(), histories())
    assert set(result) == RESULT_KEYS
    assert result['schema'] == RESULT_SCHEMA and result['status'] == 'COMPLETED' and result['error'] is None
    assert result['execution_authority'] is False and result['trading_authorized'] is False
    assert result['math_version'] == MATH_VERSION
    assert result['request_sha256'] == hashlib.sha256(canonical_json(request())).hexdigest()
    assert result['history_sha256'] == {'BTCUSDT': hashlib.sha256(canonical_json(history())).hexdigest()}
    sym = result['metrics']['per_symbol']['BTCUSDT']
    assert sym['candles_processed'] == N
    from math_backtest.strategies.builtin.legacy_grid import legacy_variants
    assert len(sym['variants']) == 28
    assert set(sym['variants']) == set(legacy_variants())
    assert result['trades'] == sum(v['trades'] for v in sym['variants'].values()) > 0
    base = sym['variants']['BASE']
    assert base['wins'] + base['losses'] <= base['trades']
    # decimal strings that agree with the arithmetic they summarise
    assert abs(float(base['gross_pnl']) - float(base['fees']) - float(base['net_pnl'])) < 1e-9
    assert float(base['return_on_capital']) == pytest.approx(float(base['net_pnl']) / 1000)


def test_result_matches_direct_engine_run():
    """The contract reuses execute_strategy; its trade count equals a direct engine run."""
    from math_backtest.engine.executor import execute_strategy
    from math_backtest.market_store import load_market_history
    from math_backtest.strategies.registry import default_registry
    (definition,) = default_registry().discover()
    direct = execute_strategy(definition, load_market_history(history()), 'BTCUSDT',
                              start_ms=START, end_ms=START + (N - 1) * 60_000)
    result = run_backtest(request(), histories())
    sym = result['metrics']['per_symbol']['BTCUSDT']
    assert sym['output_sha256'] == hashlib.sha256(canonical_json(direct.output)).hexdigest()
    assert sym['strategy_fingerprint'] == direct.fingerprint
    assert result['trades'] == sum(len(v['trades']) for v in direct.output['variants'].values())


def test_deterministic_bytes_and_input_order_independence():
    a = canonical_result_bytes(run_backtest(request(symbols=['ETHUSDT', 'BTCUSDT']), histories('BTCUSDT', 'ETHUSDT')))
    b = canonical_result_bytes(run_backtest(request(symbols=['ETHUSDT', 'BTCUSDT']), histories('BTCUSDT', 'ETHUSDT')))
    assert a == b
    parsed = json.loads(a)
    assert list(parsed['history_sha256']) == ['BTCUSDT', 'ETHUSDT']
    assert a == canonical_json(parsed)  # canonical form is a fixed point
    assert b'NaN' not in a and b'Infinity' not in a


def test_window_narrowing_changes_only_what_it_should():
    full = run_backtest(request(), histories())
    narrow = run_backtest(request(end_ms=START + 119 * 60_000), histories())
    assert narrow['status'] == 'COMPLETED'
    assert narrow['metrics']['per_symbol']['BTCUSDT']['candles_processed'] == 120
    assert narrow['history_sha256'] == full['history_sha256']
    assert narrow['request_sha256'] != full['request_sha256']


def test_initial_capital_is_optional():
    req = request()
    del req['initial_capital']
    result = run_backtest(req, histories())
    assert result['status'] == 'COMPLETED'
    assert all('return_on_capital' not in v
               for v in result['metrics']['per_symbol']['BTCUSDT']['variants'].values())


REFUSALS = [
    ('not-a-dict', lambda r: ['x'], 'INVALID_REQUEST'),
    ('nan', lambda r: {**r, 'start_ms': float('nan')}, 'INVALID_REQUEST'),
    ('schema', lambda r: {**r, 'schema': 'math.backtest.job.v2'}, 'UNSUPPORTED_SCHEMA'),
    ('unknown-key', lambda r: {**r, 'extra': 1}, 'UNKNOWN_FIELD'),
    ('missing-key', lambda r: {k: v for k, v in r.items() if k != 'timeframe'}, 'MISSING_FIELD'),
    ('job-id-type', lambda r: {**r, 'job_id': 7}, 'INVALID_JOB_ID'),
    ('job-id-empty', lambda r: {**r, 'job_id': ''}, 'INVALID_JOB_ID'),
    ('job-id-chars', lambda r: {**r, 'job_id': '../x'}, 'INVALID_JOB_ID'),
    ('job-id-long', lambda r: {**r, 'job_id': 'a' * 129}, 'INVALID_JOB_ID'),
    ('strategy-type', lambda r: {**r, 'strategy': 'legacy_grid'}, 'INVALID_STRATEGY'),
    ('strategy-keys', lambda r: {**r, 'strategy': {'id': 'legacy_grid', 'version': '1.0'}}, 'INVALID_STRATEGY'),
    ('strategy-extra', lambda r: {**r, 'strategy': {**r['strategy'], 'x': 1}}, 'INVALID_STRATEGY'),
    ('strategy-version-type', lambda r: {**r, 'strategy': {**r['strategy'], 'version': 1}}, 'INVALID_STRATEGY'),
    ('parameters-type', lambda r: {**r, 'strategy': {**r['strategy'], 'parameters': []}}, 'INVALID_STRATEGY'),
    ('unknown-strategy', lambda r: {**r, 'strategy': {**r['strategy'], 'id': 'nope'}}, 'UNKNOWN_STRATEGY'),
    ('unknown-version', lambda r: {**r, 'strategy': {**r['strategy'], 'version': '9.9'}}, 'UNKNOWN_STRATEGY'),
    ('parameters', lambda r: {**r, 'strategy': {**r['strategy'], 'parameters': {'a': 1}}}, 'UNSUPPORTED_PARAMETERS'),
    ('symbols-empty', lambda r: {**r, 'symbols': []}, 'INVALID_SYMBOLS'),
    ('symbols-type', lambda r: {**r, 'symbols': 'BTCUSDT'}, 'INVALID_SYMBOLS'),
    ('symbols-dup', lambda r: {**r, 'symbols': ['BTCUSDT', 'BTCUSDT']}, 'INVALID_SYMBOLS'),
    ('symbols-chars', lambda r: {**r, 'symbols': ['BTC/USDT']}, 'INVALID_SYMBOLS'),
    ('symbols-path', lambda r: {**r, 'symbols': ['..']}, 'INVALID_SYMBOLS'),
    ('symbols-too-many', lambda r: {**r, 'symbols': [f'S{i}' for i in range(257)]}, 'INVALID_SYMBOLS'),
    ('timeframe', lambda r: {**r, 'timeframe': '7m'}, 'INVALID_TIMEFRAME'),
    ('timeframe-unsupported', lambda r: {**r, 'timeframe': '5m', 'start_ms': START // 300_000 * 300_000,
                                        'end_ms': START // 300_000 * 300_000 + 3_000_000}, 'UNSUPPORTED_TIMEFRAME'),
    ('start-bool', lambda r: {**r, 'start_ms': True}, 'INVALID_WINDOW'),
    ('start-float', lambda r: {**r, 'start_ms': float(START)}, 'INVALID_WINDOW'),
    ('start-negative', lambda r: {**r, 'start_ms': -60_000}, 'INVALID_WINDOW'),
    ('end-too-big', lambda r: {**r, 'end_ms': 2 ** 53}, 'INVALID_WINDOW'),
    ('start-after-end', lambda r: {**r, 'start_ms': r['end_ms'] + 60_000}, 'INVALID_WINDOW'),
    ('unaligned', lambda r: {**r, 'start_ms': START + 1}, 'INVALID_WINDOW'),
    ('capital-number', lambda r: {**r, 'initial_capital': 1000}, 'INVALID_DECIMAL'),
    ('capital-exp', lambda r: {**r, 'initial_capital': '1e3'}, 'INVALID_DECIMAL'),
    ('capital-zero', lambda r: {**r, 'initial_capital': '0'}, 'INVALID_DECIMAL'),
    ('capital-negative', lambda r: {**r, 'initial_capital': '-5'}, 'INVALID_DECIMAL'),
    ('capital-leading-zero', lambda r: {**r, 'initial_capital': '01'}, 'INVALID_DECIMAL'),
    ('options-type', lambda r: {**r, 'options': []}, 'UNSUPPORTED_OPTION'),
    ('options-key', lambda r: {**r, 'options': {'seed': 1}}, 'UNSUPPORTED_OPTION'),
]


@pytest.mark.parametrize('name,mutate,code', REFUSALS, ids=[r[0] for r in REFUSALS])
def test_request_refusals(name, mutate, code):
    bad = mutate(request())
    with pytest.raises(ContractError) as exc:
        validate_request(bad)
    assert exc.value.code == code
    result = run_backtest(bad, histories())
    assert set(result) == RESULT_KEYS
    assert (result['status'], result['error'], result['trades'], result['metrics']) == ('FAILED', code, 0, {})
    assert result['execution_authority'] is False and result['trading_authorized'] is False
    assert len(result['request_sha256']) == 64
    canonical_result_bytes(result)


def test_valid_edge_values_accepted():
    validate_request(request(initial_capital='0.5', options={}, job_id='a' * 128))
    validate_request(request(start_ms=0, end_ms=0))


HISTORY_REFUSALS = [
    ('missing', lambda h: {}, 'HISTORY_MISSING'),
    ('symbol-mismatch', lambda h: {'BTCUSDT': {**h['BTCUSDT'], 'symbol': 'ETHUSDT'}}, 'HISTORY_SYMBOL_MISMATCH'),
    ('bad-schema', lambda h: {'BTCUSDT': {**h['BTCUSDT'], 'schema': 'x'}}, 'HISTORY_INVALID'),
    ('unknown-field', lambda h: {'BTCUSDT': {**h['BTCUSDT'], 'extra': []}}, 'HISTORY_INVALID'),
    ('not-json', lambda h: {'BTCUSDT': {**h['BTCUSDT'], 'start_ms': float('inf')}}, 'HISTORY_INVALID'),
    ('not-covered', lambda h: {'BTCUSDT': history(n=N - 1)}, 'HISTORY_WINDOW_NOT_COVERED'),
    ('gap', lambda h: {'BTCUSDT': {**h['BTCUSDT'], 'candles_1m': h['BTCUSDT']['candles_1m'][:10] + h['BTCUSDT']['candles_1m'][11:]}},
     'HISTORY_INCOMPLETE'),
]


@pytest.mark.parametrize('name,mutate,code', HISTORY_REFUSALS, ids=[r[0] for r in HISTORY_REFUSALS])
def test_history_refusals(name, mutate, code):
    result = run_backtest(request(), mutate(histories()))
    assert (result['status'], result['error'], result['job_id']) == ('FAILED', code, 'job-1')


def test_error_codes_are_registered():
    for _, _, code in REFUSALS + HISTORY_REFUSALS:
        assert code in ERROR_CODES
    with pytest.raises(AssertionError):
        ContractError('NOT_A_CODE')


def test_inputs_are_not_mutated():
    req, hist = request(), histories()
    before = (copy.deepcopy(req), copy.deepcopy(hist))
    run_backtest(req, hist)
    assert (req, hist) == before


def test_math_version_matches_pyproject():
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    assert MATH_VERSION == project['project']['version']


def test_strict_json_parser():
    assert parse_json_strict(b'{"a":1}') == {'a': 1}
    for raw in (b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}', b'\xff', b'{', b''):
        with pytest.raises(ContractError) as exc:
            parse_json_strict(raw)
        assert exc.value.code == 'INVALID_JSON'


def test_contract_module_is_pure():
    """No clock, randomness, environment, file or process access in the pure core."""
    import ast
    tree = ast.parse(Path(contract.__file__).read_text(encoding='utf-8'))
    imported = {a.name.split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module and not n.level}
    assert not imported & {'time', 'datetime', 'random', 'os', 'pathlib', 'subprocess', 'uuid', 'secrets', 'io'}
    assert 'open' not in {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}


# ---------------------------------------------------------------- CLI


def write_job(tmp_path, req=None, hist=None):
    job = tmp_path / 'job'
    (job / 'history').mkdir(parents=True)
    (job / 'request.json').write_bytes(json.dumps(req or request()).encode())
    for symbol, doc in (hist if hist is not None else histories()).items():
        (job / 'history' / f'{symbol}.json').write_text(json.dumps(doc))
    return job


def run_cli(job, result=None):
    result = result or job / 'result.json'
    return cli_main(['run-job', '--request', str(job / 'request.json'), '--history-dir', str(job / 'history'),
                     '--result', str(result)]), result


def symlink_or_skip(link, target):
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if getattr(exc, 'winerror', None) == 1314:
            pytest.skip('Windows symlink privilege unavailable')
        raise


def listing(path):
    return sorted(p.relative_to(path).as_posix() for p in path.rglob('*'))


def test_cli_completed_writes_only_result(tmp_path):
    job = write_job(tmp_path)
    before = listing(tmp_path)
    code, result = run_cli(job)
    assert code == 0
    assert listing(tmp_path) == sorted(before + ['job/result.json'])
    data = result.read_bytes()
    assert data == canonical_result_bytes(run_backtest(request(), histories()))
    assert json.loads(data)['status'] == 'COMPLETED'


def test_cli_rerun_is_byte_identical(tmp_path):
    a = write_job(tmp_path / 'a')
    b = write_job(tmp_path / 'b')
    assert run_cli(a)[0] == 0 and run_cli(b)[0] == 0
    assert (a / 'result.json').read_bytes() == (b / 'result.json').read_bytes()


def test_cli_request_sha_is_canonical_not_raw(tmp_path):
    job = write_job(tmp_path)
    (job / 'request.json').write_text(json.dumps(request(), indent=4))
    assert run_cli(job)[0] == 0
    assert json.loads((job / 'result.json').read_bytes())['request_sha256'] == \
        hashlib.sha256(canonical_json(request())).hexdigest()


@pytest.mark.parametrize('raw,code', [(b'{bad', 'INVALID_JSON'), (b'{"a":1,"a":1}', 'INVALID_JSON'),
                                      (json.dumps(request(schema='x')).encode(), 'UNSUPPORTED_SCHEMA')])
def test_cli_refused_request_exit_2_with_failed_result(tmp_path, raw, code):
    job = write_job(tmp_path)
    (job / 'request.json').write_bytes(raw)
    rc, result = run_cli(job)
    out = json.loads(result.read_bytes())
    assert rc == 2 and out['status'] == 'FAILED' and out['error'] == code
    if code == 'INVALID_JSON':
        assert out['request_sha256'] == hashlib.sha256(raw).hexdigest() and out['job_id'] == ''


def test_cli_missing_request_file(tmp_path):
    job = write_job(tmp_path)
    (job / 'request.json').unlink()
    rc, result = run_cli(job)
    assert rc == 2 and json.loads(result.read_bytes())['error'] == 'REQUEST_UNREADABLE'


@pytest.mark.parametrize('setup,code', [
    (lambda h: (h / 'BTCUSDT.json').unlink(), 'HISTORY_MISSING'),
    (lambda h: (h / 'BTCUSDT.json').write_text('{"schema":'), 'HISTORY_INVALID'),
    (lambda h: (h / 'BTCUSDT.json').write_text(json.dumps({**history(), 'symbol': 'ETHUSDT'})), 'HISTORY_SYMBOL_MISMATCH'),
    (lambda h: ((h / 'BTCUSDT.json').rename(h / 'real.json'), symlink_or_skip(h / 'BTCUSDT.json', h / 'real.json')),
     'HISTORY_UNREADABLE'),
])
def test_cli_refused_history_exit_2(tmp_path, setup, code):
    job = write_job(tmp_path)
    setup(job / 'history')
    rc, result = run_cli(job)
    out = json.loads(result.read_bytes())
    assert rc == 2 and (out['status'], out['error'], out['job_id']) == ('FAILED', code, 'job-1')


def test_cli_refuses_result_inside_history_dir_without_writing(tmp_path, capsys):
    job = write_job(tmp_path)
    before = listing(tmp_path)
    for target in (job / 'history' / 'result.json', job / 'history' / 'BTCUSDT.json', job / 'history'):
        rc, _ = run_cli(job, target)
        assert rc == 2
    assert listing(tmp_path) == before
    assert json.loads((job / 'history' / 'BTCUSDT.json').read_text()) == history()
    assert 'refused --result' in capsys.readouterr().err


def test_cli_refuses_result_via_symlinked_parent_into_history(tmp_path):
    job = write_job(tmp_path)
    symlink_or_skip(tmp_path / 'alias', job / 'history')
    before = listing(job)
    rc, _ = run_cli(job, tmp_path / 'alias' / 'result.json')
    assert rc == 2 and listing(job) == before


def test_cli_refuses_unusable_result_paths(tmp_path):
    job = write_job(tmp_path)
    original = (job / 'request.json').read_bytes()
    assert run_cli(job, job / 'request.json')[0] == 2
    assert (job / 'request.json').read_bytes() == original
    victim = tmp_path / 'victim.txt'
    victim.write_text('keep')
    symlink_or_skip(job / 'link.json', victim)
    assert run_cli(job, job / 'link.json')[0] == 2 and victim.read_text() == 'keep'
    assert run_cli(job, tmp_path / 'missing-dir' / 'r.json')[0] == 2
    assert not (tmp_path / 'missing-dir').exists()


def test_cli_subprocess_exit_codes(tmp_path):
    """The real process boundary Grid uses: ``python -m math_backtest run-job``."""
    env = {**os.environ, 'PYTHONPATH': str(ROOT / 'python')}
    job = write_job(tmp_path)
    cmd = [sys.executable, '-m', 'math_backtest', 'run-job', '--request', str(job / 'request.json'),
           '--history-dir', str(job / 'history'), '--result', str(job / 'result.json')]
    ok = subprocess.run(cmd, env=env, cwd=tmp_path, capture_output=True)
    assert ok.returncode == 0, ok.stderr
    assert json.loads((job / 'result.json').read_bytes())['status'] == 'COMPLETED'
    (job / 'request.json').write_text(json.dumps(request(strategy={'id': 'legacy_grid', 'version': '9.9',
                                                                    'parameters': {}})))
    refused = subprocess.run(cmd, env=env, cwd=tmp_path, capture_output=True)
    assert refused.returncode == 2
    assert json.loads((job / 'result.json').read_bytes())['error'] == 'UNKNOWN_STRATEGY'
    usage = subprocess.run([sys.executable, '-m', 'math_backtest', 'run-job'], env=env, cwd=tmp_path,
                           capture_output=True)
    assert usage.returncode == 2


# Math G r83: nested identity is not a selection API.
@pytest.mark.parametrize('selection', ['BASE', 'LOW_FIRST_TOUCH', 'not-a-variant', None, [], {}, ''])
def test_variant_selection_refused_before_execution(selection, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('refused selection reached execution')
    monkeypatch.setattr(contract, 'execute_strategy', forbidden)
    bad = request(strategy={'id': 'legacy_grid', 'version': '1.0',
                            'parameters': {'variant': selection}})
    with pytest.raises(ContractError) as exc:
        validate_request(bad)
    assert exc.value.code == 'UNSUPPORTED_VARIANT_SELECTION'
    result = run_backtest(bad, {})
    assert (result['status'], result['error'], result['metrics'], result['trades']) == (
        'FAILED', 'UNSUPPORTED_VARIANT_SELECTION', {}, 0)
    assert result['history_sha256'] == {}
    assert result['execution_authority'] is False
    assert result['trading_authorized'] is False


def test_nested_and_research_identities_are_not_executable_aliases(monkeypatch):
    from math_backtest.strategies.builtin.legacy_grid import legacy_variants
    from math_backtest.strategies.registry import default_registry
    from math_paper.strategy_catalog import research_strategy_catalog

    def forbidden(*args, **kwargs):
        pytest.fail('unregistered identity reached execution')
    monkeypatch.setattr(contract, 'execute_strategy', forbidden)
    assert {(d.id, d.version) for d in default_registry().discover()} == {('legacy_grid', '1.0')}
    research = research_strategy_catalog()
    assert len(research) == 8
    assert sum(d.generator is None for d in research) == 4
    identities = [(name, '1.0') for name in legacy_variants()]
    identities += [(d.id, version) for d in research for version in (d.version, '1.0')]
    for identity, version in identities:
        bad = request(strategy={'id': identity, 'version': version, 'parameters': {}})
        result = run_backtest(bad, {})
        assert (result['status'], result['error'], result['trades'], result['metrics']) == (
            'FAILED', 'UNKNOWN_STRATEGY', 0, {})
        assert result['history_sha256'] == {}
        assert result['execution_authority'] is False
        assert result['trading_authorized'] is False


@pytest.mark.parametrize('selection', ['BASE', None])
def test_variant_refusal_real_cli_transport(tmp_path, selection):
    """Use Grid's actual process ABI, with installed isolation on hosted CI."""
    bad = request(strategy={'id': 'legacy_grid', 'version': '1.0',
                            'parameters': {'variant': selection}})
    raw = canonical_json(bad)
    req = tmp_path / 'request.json'
    req.write_bytes(raw)
    history_dir = tmp_path / 'history'
    history_dir.mkdir()  # No history: request refusal must take precedence.
    result = tmp_path / 'result.json'
    env = dict(os.environ)
    flags = ['-I'] if sys.flags.isolated else []
    if not flags:
        env['PYTHONPATH'] = str(ROOT / 'python')
    cmd = [sys.executable, *flags, '-m', 'math_backtest', 'run-job',
           '--request', str(req), '--history-dir', str(history_dir),
           '--result', str(result)]
    p = subprocess.run(cmd, env=env, cwd=tmp_path, capture_output=True, timeout=30)
    assert p.returncode == 2, p.stderr
    out = json.loads(result.read_bytes())
    assert set(out) == RESULT_KEYS
    assert out['job_id'] == bad['job_id']
    assert out['request_sha256'] == hashlib.sha256(raw).hexdigest()
    assert (out['status'], out['error'], out['history_sha256'], out['metrics'], out['trades']) == (
        'FAILED', 'UNSUPPORTED_VARIANT_SELECTION', {}, {}, 0)
    assert out['execution_authority'] is False and out['trading_authorized'] is False
    assert list(history_dir.iterdir()) == [] and req.read_bytes() == raw
    assert result.read_bytes() == canonical_result_bytes(out)
