"""`market_data capture --live-port` must route the one collector through the live gateway.

Covers the CLI wiring that the relay/gateway tests do not reach: with the
option, the existing collector is handed to run_capture_with_live (no direct
collector.run, no second producer); without it, behaviour is unchanged; an
invalid port or token is refused before any database is opened.
"""
import asyncio
import types
import pytest

from market_data import cli

TOKEN = 'ab' * 32


class _Sink:
    def __init__(self):
        self.closed = 0

    async def close(self):
        self.closed += 1


class _Collector:
    instances = []

    def __init__(self, sink, *, symbol, source_revision, max_frames):
        self.sink, self.symbol, self.source_revision, self.max_frames = sink, symbol, source_revision, max_frames
        self.direct_runs = 0
        _Collector.instances.append(self)

    async def run(self):
        self.direct_runs += 1
        return 'direct'


def _args(live_port=None):
    return types.SimpleNamespace(symbol='BTCUSDT', database='md_test', source_revision='r' * 40,
                                 max_frames=3, live_port=live_port)


@pytest.fixture
def wiring(monkeypatch):
    _Collector.instances.clear()
    sink = _Sink()
    opened = []

    async def open_store(dsn, *, expected_database):
        opened.append((dsn, expected_database))
        return sink

    live_calls = []

    async def run_with_live(collector, *, port, token):
        live_calls.append((collector, port, token))
        return 'live'

    monkeypatch.setenv('MARKET_DATA_INGEST_DSN', 'postgresql://unused/md_test')
    monkeypatch.setattr('market_data.capture_store.CaptureStore.open', open_store)
    monkeypatch.setattr('market_data.collector.PublicTradeCollector', _Collector)
    monkeypatch.setattr('market_data.live_gateway.run_capture_with_live', run_with_live)
    return types.SimpleNamespace(sink=sink, opened=opened, live_calls=live_calls)


def test_live_port_routes_the_single_collector_through_the_gateway(wiring, monkeypatch):
    monkeypatch.setenv('MARKET_DATA_LIVE_TOKEN', TOKEN)
    assert asyncio.run(cli._capture(_args(live_port=18765))) == 'live'
    assert len(_Collector.instances) == 1
    collector = _Collector.instances[0]
    assert (collector.symbol, collector.max_frames, collector.sink) == ('BTCUSDT', 3, wiring.sink)
    assert collector.direct_runs == 0
    assert wiring.live_calls == [(collector, 18765, TOKEN)]
    assert wiring.sink.closed == 1


def test_without_live_port_capture_is_unchanged(wiring, monkeypatch):
    monkeypatch.delenv('MARKET_DATA_LIVE_TOKEN', raising=False)
    assert asyncio.run(cli._capture(_args())) == 'direct'
    assert [c.direct_runs for c in _Collector.instances] == [1]
    assert wiring.live_calls == []
    assert wiring.sink.closed == 1


@pytest.mark.parametrize('port,token', [
    (18765, None), (18765, ''), (18765, 'AB' * 32), (18765, 'ab' * 31), (0, TOKEN), (65536, TOKEN),
])
def test_invalid_live_listener_is_refused_before_the_database_opens(wiring, monkeypatch, port, token):
    if token is None:
        monkeypatch.delenv('MARKET_DATA_LIVE_TOKEN', raising=False)
    else:
        monkeypatch.setenv('MARKET_DATA_LIVE_TOKEN', token)
    with pytest.raises(ValueError):
        asyncio.run(cli._capture(_args(live_port=port)))
    assert wiring.opened == []
    assert _Collector.instances == []
    assert wiring.live_calls == []


def test_live_port_is_parsed_as_an_integer_option(monkeypatch):
    seen = []

    async def fake_capture(args):
        seen.append(args.live_port)
        return {}

    monkeypatch.delenv('UNIFIED_MODULE_ID', raising=False)
    monkeypatch.setattr(cli, '_capture', fake_capture)
    cli.main(['capture', '--symbol', 'BTCUSDT', '--database', 'md_test',
              '--source-revision', 'r' * 40, '--live-port', '18765'])
    cli.main(['capture', '--symbol', 'BTCUSDT', '--database', 'md_test', '--source-revision', 'r' * 40])
    assert seen == [18765, None]
