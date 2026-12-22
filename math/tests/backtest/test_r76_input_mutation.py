"""Detect observable in-place input changes; not an OS sandbox proof."""
import os

import pytest

from math_backtest.__main__ import _read_regular


def test_stable_input(tmp_path):
    path = tmp_path / 'input.json'
    path.write_bytes(b'{}')
    assert _read_regular(path, 16) == b'{}'


def test_in_place_change_before_open(tmp_path, monkeypatch):
    path = tmp_path / 'input.json'
    path.write_bytes(b'{}')
    real_open = os.open

    def mutate_then_open(name, flags, *args, **kwargs):
        path.write_bytes(b'[1]')
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, 'open', mutate_then_open)
    with pytest.raises(OSError):
        _read_regular(path, 16)


def test_in_place_change_during_read(tmp_path, monkeypatch):
    path = tmp_path / 'input.json'
    path.write_bytes(b'{}')
    real_fdopen = os.fdopen

    class MutatingReader:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def read(self, size):
            data = self.handle.read(size)
            path.write_bytes(b'[1]')
            return data

    def wrap(fd, *args, **kwargs):
        return MutatingReader(real_fdopen(fd, *args, **kwargs))

    monkeypatch.setattr(os, 'fdopen', wrap)
    with pytest.raises(OSError):
        _read_regular(path, 16)
