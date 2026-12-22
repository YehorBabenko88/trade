"""Windows path/descriptor ctime disagreement must not refuse an unchanged input.

CODEX-F (math#143) reproduced on hosted Windows that os.lstat(path) and
os.fstat(fd) report different st_ctime_ns for unchanged fresh files. The
cross-boundary check then refused stable request/history files. These tests
simulate that platform behaviour on any OS and keep every other guard.
"""
import os

import pytest

import math_backtest.__main__ as cli


class _Shifted:
    """A stat result whose selected *_ns fields are shifted; everything else is real."""

    def __init__(self, st, **delta):
        self._st, self._delta = st, delta

    def __getattr__(self, name):
        value = getattr(self._st, name)
        return value + self._delta.get(name, 0)


def _shift_lstat(monkeypatch, **delta):
    real = os.lstat
    monkeypatch.setattr(os, 'lstat', lambda path, *a, **k: _Shifted(real(path, *a, **k), **delta))


@pytest.fixture
def stable(tmp_path):
    path = tmp_path / 'input.json'
    path.write_bytes(b'{"a":1}')
    return str(path)


def test_windows_path_ctime_disagreement_reads_unchanged_file(stable, monkeypatch):
    monkeypatch.setattr(cli, '_PATH_CTIME_COMPARABLE', False, raising=False)
    _shift_lstat(monkeypatch, st_ctime_ns=1)
    assert cli._read_regular(stable, 1 << 20) == b'{"a":1}'


def test_posix_keeps_ctime_across_the_path_descriptor_boundary(stable, monkeypatch):
    monkeypatch.setattr(cli, '_PATH_CTIME_COMPARABLE', True, raising=False)
    _shift_lstat(monkeypatch, st_ctime_ns=1)
    with pytest.raises(OSError, match='input changed'):
        cli._read_regular(stable, 1 << 20)


@pytest.mark.parametrize('field', ['st_mtime_ns', 'st_size'])
def test_windows_still_refuses_size_or_mtime_disagreement(stable, monkeypatch, field):
    monkeypatch.setattr(cli, '_PATH_CTIME_COMPARABLE', False, raising=False)
    _shift_lstat(monkeypatch, **{field: 1})
    with pytest.raises(OSError):
        cli._read_regular(stable, 1 << 20)


def test_windows_still_refuses_descriptor_ctime_change_during_read(stable, monkeypatch):
    monkeypatch.setattr(cli, '_PATH_CTIME_COMPARABLE', False, raising=False)
    real = os.fstat
    calls = []

    def fstat(fd):
        calls.append(fd)
        st = real(fd)
        return _Shifted(st, st_ctime_ns=1) if len(calls) > 1 else st

    monkeypatch.setattr(os, 'fstat', fstat)
    with pytest.raises(OSError, match='changed while reading'):
        cli._read_regular(stable, 1 << 20)


def test_windows_cli_job_completes_with_disagreeing_path_ctime(tmp_path, monkeypatch):
    import json
    from .test_job_contract import write_job, run_cli
    monkeypatch.setattr(cli, '_PATH_CTIME_COMPARABLE', False, raising=False)
    _shift_lstat(monkeypatch, st_ctime_ns=7)
    code, result = run_cli(write_job(tmp_path))
    doc = json.loads(result.read_bytes())
    assert (code, doc['status'], doc['job_id']) == (0, 'COMPLETED', 'job-1'), doc
