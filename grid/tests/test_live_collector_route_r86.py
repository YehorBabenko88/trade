"""Actual bounded collector -> passive relay -> client queues; modeled sink and exchange."""
import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from grid.live_feed import LiveHub
from market_data.collector import PublicTradeCollector
from market_data.raw_capture import RawCaptureError

S = "BTCUSDT"


class Sink:
    def __init__(self, fail=False):
        self.kinds = []
        self.fail = fail

    async def store_capture(self, *, observation_bytes, payload_bytes):
        kind = json.loads(observation_bytes)["kind"]
        self.kinds.append(kind)
        if self.fail and kind == "validated":
            raise RuntimeError("storage refused")
        return SimpleNamespace(
            observation_bytes=observation_bytes, payload_bytes=payload_bytes,
            observation_sha256=hashlib.sha256(observation_bytes).hexdigest(),
            observation_byte_count=len(observation_bytes),
            payload_sha256=None if payload_bytes is None else hashlib.sha256(payload_bytes).hexdigest(),
            payload_byte_count=0 if payload_bytes is None else len(payload_bytes),
            journal_record_digest="a"*64, classification="LOCAL_UNATTESTED",
            durability="UNKNOWN", local_content_verified=True, publication_confirmed=False,
            native_authority_verified=False, replica_eligible=False)


class Wire:
    def __init__(self):
        self.frames = asyncio.Queue()
        self.sent = asyncio.Event()
        self.closed = asyncio.Event()
        self.third_read = asyncio.Event()
        self.read_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed.set()

    async def send(self, raw):
        assert json.loads(raw)["args"] == ["publicTrade."+S]
        self.sent.set()

    async def recv(self):
        self.read_count += 1
        if self.read_count == 3:
            self.third_read.set()
        return json.dumps(await self.frames.get())


def trade(name):
    return {"topic": "publicTrade."+S, "data": [
        {"s": S, "i": name, "T": 1700000000000, "p": "100", "v": "1", "S": "Buy"}]}


async def take(sub):
    return await asyncio.wait_for(sub.queue.get(), 2)


@pytest.mark.parametrize("fail", [False, True])
def test_actual_collector_to_passive_subscribers(monkeypatch, fail):
    monkeypatch.delenv("UNIFIED_MODULE_ID", raising=False)

    async def scenario():
        hub = LiveHub()
        sink, wire = Sink(fail), Wire()
        dials = []

        async def connect(url):
            dials.append(url)
            return wire

        collector = PublicTradeCollector(sink, symbol=S, source_revision="a"*40,
                                         connector=connect, max_frames=3,
                                         clock_ms=lambda: 1700000000000)
        a = hub.subscribe([S])
        assert (await take(a))["stream"] == "trades"
        assert (await take(a))["stream"] == "orderbook"
        task = asyncio.create_task(hub.run_trade_capture(collector, epoch=1))
        try:
            await asyncio.wait_for(wire.sent.wait(), 2)
            assert not hub.publish(S, 1, {"type": "trade", "symbol": S})
            with pytest.raises(RuntimeError, match="already owned"):
                await hub.run_trade_capture(collector, epoch=2)
            wire.frames.put_nowait({"op": "subscribe", "success": True})
            assert (await take(a))["reason"] == "collector_trade_only"
            b = hub.subscribe([S])
            assert (await take(b))["reason"] == "collector_trade_only"
            wire.frames.put_nowait(trade("first"))
            if fail:
                with pytest.raises(RawCaptureError):
                    await task
                assert (await take(a))["type"] == "gap"
                assert (await take(b))["type"] == "gap"
            else:
                await asyncio.wait_for(wire.third_read.wait(), 2)
                assert not a.queue.empty() and not b.queue.empty(), "COLLECTOR_PUBLICATION_MISSING"
                assert a.queue.get_nowait()["id"] == b.queue.get_nowait()["id"] == "first"
                assert sink.kinds[:3] == ["frame", "frame", "validated"]
                await hub.unsubscribe(a)
                await hub.unsubscribe(b)
                assert not wire.closed.is_set()
                c = hub.subscribe([S])
                assert (await take(c))["reason"] == "collector_trade_only"
                wire.frames.put_nowait(trade("second"))
                assert (await take(c))["id"] == "second"
                result = await task
                assert result["accepted_trade_observations"] == 2
                assert (await take(c))["type"] == "gap"
                await hub.unsubscribe(c)
            assert len(dials) == 1 and wire.closed.is_set()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())

def test_actual_collector_to_authenticated_loopback_websocket(monkeypatch):
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed
    from market_data.live_gateway import live_listener

    monkeypatch.delenv("UNIFIED_MODULE_ID", raising=False)

    async def scenario():
        hub = LiveHub()
        sink, wire = Sink(), Wire()
        dials = []
        token = "b"*64

        async def upstream(url):
            dials.append(url)
            return wire

        collector = PublicTradeCollector(sink, symbol=S, source_revision="a"*40,
                                         connector=upstream, max_frames=3,
                                         clock_ms=lambda: 1700000000000)
        async with live_listener(hub, S, token, 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}/market/v1/live?symbols={S}"
            async with connect(url, proxy=None) as denied:
                with pytest.raises(ConnectionClosed) as exc:
                    await asyncio.wait_for(denied.recv(), 2)
                assert exc.value.rcvd.code == 4401
            assert not hub.subscribers and not dials
            task = asyncio.create_task(hub.run_trade_capture(collector, epoch=1))
            try:
                await asyncio.wait_for(wire.sent.wait(), 2)
                async with connect(url, additional_headers={"x-grid-token": token}, proxy=None) as a:
                    async def event(ws):
                        return json.loads(await asyncio.wait_for(ws.recv(), 2))
                    assert (await event(a))["reason"] == "collector_unavailable"
                    assert (await event(a))["reason"] == "collector_unavailable"
                    wire.frames.put_nowait({"op": "subscribe", "success": True})
                    assert (await event(a))["reason"] == "collector_trade_only"
                    async with connect(url, additional_headers={"x-grid-token": token}, proxy=None) as b:
                        assert (await event(b))["reason"] == "collector_trade_only"
                        wire.frames.put_nowait(trade("first"))
                        assert (await event(a))["id"] == (await event(b))["id"] == "first"
                assert not wire.closed.is_set()
                async with connect(url, additional_headers={"x-grid-token": token}, proxy=None) as c:
                    assert (await event(c))["reason"] == "collector_trade_only"
                    wire.frames.put_nowait(trade("second"))
                    assert (await event(c))["id"] == "second"
                    await task
                    assert (await event(c))["type"] == "gap"
                assert len(dials) == 1
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
