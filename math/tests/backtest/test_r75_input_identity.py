"""Deterministic file identity regressions for the run-job input boundary."""
import os

import pytest

from math_backtest.__main__ import _read_regular


def test_regular_input_unchanged(tmp_path):
    path = tmp_path / 'request.json'
    path.write_bytes(b'{}')
    assert _read_regular(path, 2) == b'{}'
    assert _read_regular(tmp_path / 'missing', 2) is None


def test_replaced_regular_input_is_refused(tmp_path, monkeypatch):
    path = tmp_path / 'request.json'
    path.write_bytes(b'{}')
    replacement = tmp_path / 'replacement.json'
    replacement.write_bytes(b'[]')
    real_open = os.open

    def swap_then_open(name, flags, *args, **kwargs):
        os.replace(replacement, path)
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, 'open', swap_then_open)
    with pytest.raises(OSError):
        _read_regular(path, 2)


@pytest.mark.skipif(not hasattr(os, 'mkfifo') or not hasattr(os, 'O_NONBLOCK'),
                    reason='POSIX FIFO test')
def test_replaced_fifo_is_refused_without_blocking(tmp_path, monkeypatch):
    path = tmp_path / 'request.json'
    path.write_bytes(b'{}')
    replacement = tmp_path / 'replacement.fifo'
    os.mkfifo(replacement)
    real_open = os.open
    observed_flags = []

    def swap_then_open(name, flags, *args, **kwargs):
        os.replace(replacement, path)
        observed_flags.append(flags)
        # Force nonblocking in the inverse run too, to avoid hanging pytest.
        return real_open(name, flags | os.O_NONBLOCK, *args, **kwargs)

    monkeypatch.setattr(os, 'open', swap_then_open)
    with pytest.raises(OSError):
        _read_regular(path, 2)
    assert observed_flags and observed_flags[0] & os.O_NONBLOCK
