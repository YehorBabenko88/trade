"""File admission ordering with the production aggregate counter (no replacement ledger)."""
import errno
import os

import pytest

from math_backtest.__main__ import _read_regular
from math_resource_budget import BudgetCounter, BudgetExceeded, BudgetLimits


def test_read_debit_refusal_closes_descriptor_before_stream(tmp_path, monkeypatch):
    path = tmp_path / 'request.json'
    path.write_bytes(b'{}')
    budget = BudgetCounter(BudgetLimits(100, 1, 100, 100, 100))
    opened = []
    real_open = os.open

    def opening(name, flags, *args, **kwargs):
        fd = real_open(name, flags, *args, **kwargs)
        opened.append(fd)
        return fd

    def forbidden_stream(*args, **kwargs):
        pytest.fail('stream constructed after budget refusal should have occurred')

    monkeypatch.setattr(os, 'open', opening)
    monkeypatch.setattr(os, 'fdopen', forbidden_stream)
    with pytest.raises(BudgetExceeded):
        _read_regular(path, 16, budget=budget)
    state = budget.snapshot()
    assert state['read_bytes'] == 0 and state['failed'] is True
    assert len(opened) == 1
    with pytest.raises(OSError) as exc:
        os.fstat(opened[0])
    assert exc.value.errno == errno.EBADF


def test_read_debit_uses_opened_size_once_before_stream(tmp_path, monkeypatch):
    first = tmp_path / 'request.json'
    second = tmp_path / 'history.json'
    first.write_bytes(b'{}')
    second.write_bytes(b'[]')
    budget = BudgetCounter(BudgetLimits(100, 4, 100, 100, 100))
    admitted = []
    real_fdopen = os.fdopen

    def opening_stream(fd, *args, **kwargs):
        admitted.append(os.fstat(fd).st_size)
        assert budget.snapshot()['read_bytes'] == sum(admitted)
        return real_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(os, 'fdopen', opening_stream)
    assert _read_regular(first, 16, budget=budget) == b'{}'
    assert _read_regular(second, 16, budget=budget) == b'[]'
    assert budget.snapshot()['read_bytes'] == 4
    with pytest.raises(BudgetExceeded):
        _read_regular(first, 16, budget=budget)
    assert admitted == [2, 2]
    assert budget.snapshot()['failed'] is True
