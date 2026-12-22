"""Bounded collector zero-viewer acceptance; real loopback WS, modeled receipt sink.

This is not PostgreSQL, authenticated exchange data or continuous production capture.
"""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from types import SimpleNamespace

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from market_data.collector import PublicTradeCollector
from market_data.live_feed import LiveHub
from market_data.live_gateway import live_listener
from market_data.raw_capture import RawCaptureError

S = "BTCUSDT"
TOKEN = "b" * 64
REVISION = "3bdb8bec4f799d0346581ba507a262618b06a20b"


def digest(value):
    return hashlib.sha256(value).hexdigest()


def trade(identifier):
    # Binary application payload: preserve exact bytes including whitespace.
    return json.dumps({"topic": "publicTrade." + S, "data": [{
        "s": S, "i": identifier, "T": 1700000000000,
        "p": "100", "v": "1", "S": "Buy"}]}, indent=2).encode("utf-8")


class RecordingSink:
    def __init__(self, fail_second):
        self.fail_second = fail_second
        self.records = []
        self.attempts = []
        self.validated = 0

    async def store_capture(self, *, observation_bytes, payload_bytes):
        meta = json.loads(observation_bytes)
        self.attempts.append((observation_bytes, payload_bytes))
        if meta["kind"] == "validated":
            self.validated += 1
            if self.fail_second and self.validated == 2:
                raise RuntimeError("second validation refused by test sink")
        self.records.append((observation_bytes, payload_bytes))
        return SimpleNamespace(
            observation_bytes=observation_bytes, payload_bytes=payload_bytes,
            observation_sha256=digest(observation_bytes),
            observation_byte_count=len(observation_bytes),
            payload_sha256=None if payload_bytes is None else digest(payload_bytes),
            payload_byte_count=0 if payload_bytes is None else len(payload_bytes),
            journal_record_digest="a" * 64, classification="LOCAL_UNATTESTED",
            durability="UNKNOWN", local_content_verified=True,
            publication_confirmed=False, native_authority_verified=False,
            replica_eligible=False)


@pytest.mark.parametrize("mode", ["distinct", "repeat", "refuse_validation"])
def test_zero_viewer_capture_preserves_payload_and_does_not_redial(monkeypatch, mode):
    monkeypatch.delenv("UNIFIED_MODULE_ID", raising=False)

    async def scenario():
        hub = LiveHub()
        sink = RecordingSink(mode == "refuse_validation")
        ack = b'{"op":"subscribe","success":true}'
        first = trade("first")
        second = first if mode == "repeat" else trade("second")
        third = trade("third")
        outgoing = asyncio.Queue()
        fourth_recv = asyncio.Event()
        subscribed = asyncio.Event()
        provider_closed = asyncio.Event()
        dials = []
        subscriptions = []
        reads = 0

        async def provider(ws):
            try:
                subscriptions.append(json.loads(await ws.recv()))
                subscribed.set()
                for _ in range(4):
                    await ws.send(await outgoing.get())
                await ws.wait_closed()
            finally:
                provider_closed.set()

        class ObservedSocket:
            def __init__(self, ws):
                self.ws = ws

            async def send(self, value):
                await self.ws.send(value)

            async def recv(self):
                nonlocal reads
                reads += 1
                if reads == 4:
                    # Production collector has finished validation and the
                    # observation callback for the second trade before this.
                    fourth_recv.set()
                return await self.ws.recv()

        async def wait_until(predicate):
            async with asyncio.timeout(3):
                while not predicate():
                    await asyncio.sleep(0.005)

        async def event(ws):
            return json.loads(await asyncio.wait_for(ws.recv(), 3))

        def gap(value, stream, reason):
            assert value == {"type": "gap", "symbol": S,
                             "stream": stream, "reason": reason}

        def check_receipts(payloads, validation_count, disconnect=False):
            rows = [(json.loads(raw), raw, payload) for raw, payload in sink.records]
            frames = [(m, raw, p) for m, raw, p in rows if m["kind"] == "frame"]
            validated = [(m, raw) for m, raw, _ in rows if m["kind"] == "validated"]
            assert [p for _, _, p in frames] == payloads
            assert len(validated) == validation_count
            # Index by raw metadata hash, not payload hash: repeated identical
            # payloads are distinct observations and must retain their lineage.
            assert [m["frame_metadata_sha256"] for m, _ in validated] == [
                digest(raw) for _, raw, _ in frames[1:1 + validation_count]]
            for m, _, p in frames:
                assert m["payload_sha256"] == digest(p)
                assert int(m["payload_bytes"]) == len(p)
            previous = None
            for m, raw, _ in rows:
                assert m["previous_metadata_sha256"] == previous
                previous = digest(raw)
            if disconnect:
                assert rows[-1][0]["kind"] == "disconnect"
                assert rows[-1][0]["reason"] == "normal_stop"

        async with serve(provider, "127.0.0.1", 0) as exchange:
            endpoint = f"ws://127.0.0.1:{exchange.sockets[0].getsockname()[1]}"

            @asynccontextmanager
            async def connection():
                async with connect(endpoint, proxy=None) as ws:
                    yield ObservedSocket(ws)

            async def upstream(url):
                dials.append(url)
                return connection()

            collector = PublicTradeCollector(sink, symbol=S, source_revision=REVISION,
                                             connector=upstream, max_frames=4,
                                             clock_ms=lambda: 1700000000000)
            async with live_listener(hub, S, TOKEN, 0) as listener:
                url = f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}/market/v1/live?symbols={S}"
                headers = {"x-grid-token": TOKEN}
                task = asyncio.create_task(hub.run_trade_capture(collector, epoch=1))
                try:
                    await asyncio.wait_for(subscribed.wait(), 3)
                    async with connect(url, additional_headers=headers, proxy=None) as a:
                        gap(await event(a), "trades", "collector_unavailable")
                        gap(await event(a), "orderbook", "collector_unavailable")
                        outgoing.put_nowait(ack)
                        gap(await event(a), "orderbook", "collector_trade_only")
                        async with connect(url, additional_headers=headers, proxy=None) as b:
                            gap(await event(b), "orderbook", "collector_trade_only")
                            outgoing.put_nowait(first)
                            assert (await event(a))["id"] == (await event(b))["id"] == "first"
                    # Both actual server handlers must release, not merely
                    # client-side close. No new viewer until receipt barrier.
                    await wait_until(lambda: not hub.subscribers)
                    assert not task.done() and not provider_closed.is_set()
                    assert len(dials) == 1 and len(subscriptions) == 1
                    outgoing.put_nowait(second)
                    if mode == "refuse_validation":
                        with pytest.raises(RawCaptureError, match="RAW_CAPTURE_STORAGE_OUTCOME_UNKNOWN"):
                            await asyncio.wait_for(task, 3)
                        check_receipts([ack, first, second], 1)
                        rejected_meta = json.loads(sink.attempts[-1][0])
                        assert rejected_meta["kind"] == "validated"
                        assert rejected_meta["frame_metadata_sha256"] == digest(sink.records[-1][0])
                        assert not fourth_recv.is_set()
                        async with connect(url, additional_headers=headers, proxy=None) as c:
                            gap(await event(c), "trades", "collector_unavailable")
                            gap(await event(c), "orderbook", "collector_unavailable")
                    else:
                        await asyncio.wait_for(fourth_recv.wait(), 3)
                        assert not hub.subscribers and not provider_closed.is_set()
                        check_receipts([ack, first, second], 2)
                        assert len(dials) == 1 and not task.done()
                        async with connect(url, additional_headers=headers, proxy=None) as c:
                            gap(await event(c), "orderbook", "collector_trade_only")
                            outgoing.put_nowait(third)
                            assert (await event(c))["id"] == "third"
                            result = await asyncio.wait_for(task, 3)
                            gap(await event(c), "trades", "collector_unavailable")
                            gap(await event(c), "orderbook", "collector_unavailable")
                        check_receipts([ack, first, second, third], 3, disconnect=True)
                        assert result["accepted_trade_observations"] == 3
                        assert result["acknowledged_unique_executions"] == 0
                        assert result["execution_authority"] is False
                        assert result["coverage"] == "UNKNOWN"
                    await wait_until(lambda: not hub.subscribers)
                    assert len(dials) == 1
                    assert subscriptions == [{"op": "subscribe", "args": ["publicTrade." + S]}]
                finally:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    # Release provider even in the negative case when it is
                    # waiting for a fourth frame that must never be consumed.
                    for _ in range(4):
                        outgoing.put_nowait(third)
                await asyncio.wait_for(provider_closed.wait(), 3)

    asyncio.run(scenario())
