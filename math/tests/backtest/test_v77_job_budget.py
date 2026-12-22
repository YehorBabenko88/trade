"""Aggregate job budget regression; small real files, no giant allocations."""
import json

import pytest

from math_backtest import contract
from math_backtest.__main__ import main as cli_main
from .test_job_contract import history, request, write_job, run_cli


def small_job():
    symbols = [f'S{i:03}' for i in range(256)]
    docs = {s: history(s, n=1) for s in symbols}
    for doc in docs.values():
        doc['derivatives'] = [{'open_time': doc['start_ms'], 'mark_price': '100'}]
    return request(symbols=symbols), docs


@pytest.mark.parametrize('delta', [1, 0, -1], ids=['limit-minus-one', 'exact', 'limit-plus-one'])
def test_aggregate_bytes_256(tmp_path, monkeypatch, delta):
    req, docs = small_job()
    job = write_job(tmp_path, req, docs)
    total = sum(p.stat().st_size for p in job.rglob('*.json'))
    monkeypatch.setattr(contract, 'MAX_JOB_BYTES', total + delta, raising=False)
    decoded = []
    original = contract.parse_json_strict

    def observe(data):
        decoded.append(len(data))
        return original(data)

    monkeypatch.setattr(contract, 'parse_json_strict', observe)
    rc, result = run_cli(job)
    out = json.loads(result.read_bytes())
    # All individual files are legal. The deliberately short history makes
    # the admitted control fail window coverage, not the byte admission gate.
    assert rc == 2
    if delta < 0:
        assert out['error'] == 'HISTORY_UNREADABLE'
        assert len(decoded) == 256  # request + first 255 histories
    else:
        assert out['error'] == 'HISTORY_WINDOW_NOT_COVERED'
        assert len(decoded) == 257


@pytest.mark.parametrize('delta', [1, 0, -1], ids=['limit-minus-one', 'exact', 'limit-plus-one'])
def test_aggregate_rows_256(monkeypatch, delta):
    req, docs = small_job()
    monkeypatch.setattr(contract, 'MAX_JOB_ROWS', 512 + delta, raising=False)
    expanded = []
    original = contract.load_market_history

    def observe(doc, *args, **kwargs):
        expanded.append(doc['symbol'])
        return original(doc, *args, **kwargs)

    monkeypatch.setattr(contract, 'load_market_history', observe)
    out = contract.run_backtest(req, docs)
    if delta < 0:
        assert out['error'] == 'HISTORY_INVALID'
        assert not expanded
    else:
        assert out['error'] == 'HISTORY_WINDOW_NOT_COVERED'
        assert expanded == ['S000']


def test_normal_two_symbol_result_bytes(tmp_path):
    symbols = ['BTCUSDT', 'ETHUSDT']
    req = request(symbols=symbols)
    docs = {s: history(s, phase=i * 5.0) for i, s in enumerate(symbols)}
    expected = contract.canonical_result_bytes(contract.run_backtest(req, docs))
    job = write_job(tmp_path, req, docs)
    rc, result = run_cli(job)
    assert rc == 0
    assert result.read_bytes() == expected


@pytest.mark.parametrize('row_limit,expected_histories', [(1, 1), (2, 2), (511, 256),
                                                         (512, 256), (513, 256)])
def test_cli_stops_reading_at_aggregate_row_refusal(tmp_path, monkeypatch, row_limit,
                                                   expected_histories):
    import importlib
    cli = importlib.import_module('math_backtest.__main__')
    req, docs = small_job()
    job = write_job(tmp_path, req, docs)
    monkeypatch.setattr(contract, 'MAX_JOB_ROWS', row_limit)
    reads, decoded, expanded = [], [], []
    read = cli._read_regular
    parse = contract.parse_json_strict
    load = contract.load_market_history

    def observe_read(path, *args, **kwargs):
        from pathlib import Path
        reads.append(Path(path).name)
        return read(path, *args, **kwargs)

    def observe_parse(data):
        decoded.append(len(data))
        return parse(data)

    def observe_load(doc, *args, **kwargs):
        expanded.append(doc['symbol'])
        return load(doc, *args, **kwargs)

    monkeypatch.setattr(cli, '_read_regular', observe_read)
    monkeypatch.setattr(contract, 'parse_json_strict', observe_parse)
    monkeypatch.setattr(contract, 'load_market_history', observe_load)
    rc, result = run_cli(job)
    out = json.loads(result.read_bytes())
    assert rc == 2  # small history does not cover the requested window
    assert reads == ['request.json'] + [s + '.json' for s in sorted(docs)[:expected_histories]]
    assert len(decoded) == 1 + expected_histories
    if row_limit < 512:
        assert out['error'] == 'HISTORY_INVALID'
        assert out['history_sha256'] == {}
        assert not expanded
    else:
        # Exact-boundary acceptance also proves that the execution phase did
        # not debit the admitted rows a second time.
        assert out['error'] == 'HISTORY_WINDOW_NOT_COVERED'
        assert expanded == ['S000']
