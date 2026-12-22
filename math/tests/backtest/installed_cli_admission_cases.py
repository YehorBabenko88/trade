"""Explicit cases for the existing installed-wheel qualification lane.

Run with pytest on this file, MATH_T_E2E_MATH_PYTHON pointing to the
separately installed exact wheel, and MATH_R_EXPECTED_CLI_BLOB set to its
reviewed __main__.py Git blob. No source-tree fallback or fake contract.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest


PROVENANCE = r'''
import hashlib, importlib.metadata, importlib.util, pathlib, sys
spec = importlib.util.find_spec('math_backtest.__main__')
assert spec and spec.origin, 'installed CLI absent'
dist = importlib.metadata.distribution('math-sdk')
assert 'math_backtest/__main__.py' in {str(p).replace('\\', '/') for p in dist.files or []}
path = pathlib.Path(spec.origin).resolve()
assert path == pathlib.Path(dist.locate_file('math_backtest/__main__.py')).resolve()
raw = path.read_bytes()
assert hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest() == sys.argv[1]
'''

# Timing hooks only. The installed CLI, contract and refusal result writer
# execute in the child process. The hook changes a real temporary input file.
MUTATE = r'''
import os, runpy, sys
from pathlib import Path
mode, request, history, result = sys.argv[1:]
path = Path(request)
if mode == 'before-open':
    real_open = os.open
    def opening(name, flags, *args, **kwargs):
        if isinstance(name, (str, bytes, os.PathLike)) and os.fsdecode(name) == request:
            path.write_bytes(b'{x')
        return real_open(name, flags, *args, **kwargs)
    os.open = opening
else:
    real_fdopen = os.fdopen
    original = path.stat()
    class Reader:
        def __init__(self, handle): self.handle = handle
        def __enter__(self): self.handle.__enter__(); return self
        def __exit__(self, *args): return self.handle.__exit__(*args)
        def read(self, size):
            data = self.handle.read(size)
            path.write_bytes(b'{x')
            return data
    def wrapping(fd, *args, **kwargs):
        handle = real_fdopen(fd, *args, **kwargs)
        return Reader(handle) if os.path.samestat(original, os.fstat(fd)) else handle
    os.fdopen = wrapping
sys.argv = ['math_backtest', 'run-job', '--request', request,
            '--history-dir', history, '--result', result]
runpy.run_module('math_backtest', run_name='__main__')
'''


def child_env():
    keys = ('PATH', 'SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR', 'LANG', 'LC_ALL')
    return {key: os.environ[key] for key in keys if key in os.environ}


@pytest.fixture(scope='module')
def installed_python():
    exe = Path(os.environ['MATH_T_E2E_MATH_PYTHON']).absolute()
    assert exe.is_file()
    expected = os.environ['MATH_R_EXPECTED_CLI_BLOB']
    subprocess.run([str(exe), '-I', '-c', PROVENANCE, expected],
                   check=True, capture_output=True, timeout=30, env=child_env())
    return str(exe)


def paths(tmp_path):
    history = tmp_path / 'history'
    history.mkdir()
    return tmp_path / 'request.json', history, tmp_path / 'result.json'


def refusal(exe, request, history, result, code, mutation=None):
    args = [str(request), str(history), str(result)]
    cmd = ([exe, '-I', '-c', MUTATE, mutation, *args] if mutation else
           [exe, '-I', '-m', 'math_backtest', 'run-job', '--request', args[0],
            '--history-dir', args[1], '--result', args[2]])
    out = subprocess.run(cmd, cwd=request.parent, capture_output=True, timeout=30, env=child_env())
    assert out.returncode == 2, out.stderr.decode(errors='replace')
    data = json.loads(result.read_bytes())
    assert (data['schema'], data['status'], data['error']) == (
        'math.backtest.result.v1', 'FAILED', code)
    assert data['execution_authority'] is False
    assert data['trading_authorized'] is False
    assert data['trades'] == 0 and data['metrics'] == {}


def test_regular_input_control(installed_python, tmp_path):
    request, history, result = paths(tmp_path)
    request.write_bytes(b'{')
    refusal(installed_python, request, history, result, 'INVALID_JSON')


@pytest.mark.parametrize('mutation', ['before-open', 'during-read'])
def test_installed_mutation_refusal(installed_python, tmp_path, mutation):
    request, history, result = paths(tmp_path)
    request.write_bytes(b'{')
    refusal(installed_python, request, history, result, 'REQUEST_UNREADABLE', mutation)
    assert request.read_bytes() == b'{x'


def test_request_symlink_refusal(installed_python, tmp_path):
    request, history, result = paths(tmp_path)
    target = tmp_path / 'target.json'
    target.write_bytes(b'{')
    request.symlink_to(target)
    refusal(installed_python, request, history, result, 'REQUEST_UNREADABLE')
    assert target.read_bytes() == b'{'


def test_history_symlink_refusal(installed_python, tmp_path):
    request, history, result = paths(tmp_path)
    request.write_text(json.dumps({
        'schema': 'math.backtest.job.v1', 'job_id': 'r77',
        'strategy': {'id': 'legacy_grid', 'version': '1.0', 'parameters': {}},
        'symbols': ['BTCUSDT'], 'start_ms': 0, 'end_ms': 0, 'timeframe': '1m',
    }), encoding='utf-8')
    target = tmp_path / 'target.json'
    target.write_bytes(b'{')
    (history / 'BTCUSDT.json').symlink_to(target)
    refusal(installed_python, request, history, result, 'HISTORY_UNREADABLE')
    assert target.read_bytes() == b'{'


@pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason='POSIX FIFO witness only')
def test_request_fifo_refusal(installed_python, tmp_path):
    request, history, result = paths(tmp_path)
    os.mkfifo(request)
    refusal(installed_python, request, history, result, 'REQUEST_UNREADABLE')


def test_request_directory_refusal(installed_python, tmp_path):
    request, history, result = paths(tmp_path)
    request.mkdir()
    refusal(installed_python, request, history, result, 'REQUEST_UNREADABLE')
