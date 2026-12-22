"""Passive relay acceptance; no exchange, database or admission adapter."""
import asyncio

import pytest

from grid.live_feed import LiveHub


def trade(name):
    return {"type": "trade", "symbol": "BTCUSDT", "id": name,
            "t": 1, "p": "100", "v": "1", "side": "Buy"}


def test_collector_epoch_fences_pre_ready_late_join_and_stale_events():
    async def scenario():
        hub = LiveHub()
        a = hub.subscribe(["BTCUSDT"])
        assert [a.queue.get_nowait()["reason"] for _ in range(2)] == [
            "collector_unavailable", "collector_unavailable"]
        assert hub.publish("BTCUSDT", 1, trade("pre-ack")) is False
        assert a.queue.empty()
        assert hub.activate("BTCUSDT", 1)
        assert a.queue.get_nowait() == {"type": "ready", "symbol": "BTCUSDT"}
        b = hub.subscribe(["BTCUSDT"])
        assert b.queue.get_nowait() == {"type": "ready", "symbol": "BTCUSDT"}
        assert hub.publish("BTCUSDT", 1, trade("both"))
        assert a.queue.get_nowait()["id"] == b.queue.get_nowait()["id"] == "both"
        assert hub.invalidate("BTCUSDT", 1)
        for sub in (a, b):
            assert [sub.queue.get_nowait()["stream"] for _ in range(2)] == [
                "trades", "orderbook"]
        assert hub.publish("BTCUSDT", 1, trade("stale")) is False
        assert hub.activate("BTCUSDT", 1) is False
        assert hub.activate("BTCUSDT", 2)
        for sub in (a, b):
            assert sub.queue.get_nowait()["type"] == "ready"
        assert hub.publish("BTCUSDT", 1, trade("old-epoch")) is False
        assert hub.invalidate("BTCUSDT", 1) is False
        assert a.queue.empty() and b.queue.empty()
        assert hub.publish("BTCUSDT", 2, trade("fresh"))
        assert a.queue.get_nowait()["id"] == b.queue.get_nowait()["id"] == "fresh"
        await hub.unsubscribe(a)
        await hub.unsubscribe(b)
        assert not hub.subscribers
        assert hub.publish("BTCUSDT", 2, trade("no-viewers"))
        c = hub.subscribe(["BTCUSDT"])
        assert c.queue.get_nowait()["type"] == "ready"
        await hub.unsubscribe(c)
    asyncio.run(scenario())


def test_client_limit_and_epoch_inventory_fail_closed():
    async def scenario():
        hub = LiveHub(max_symbols=1, max_clients=1)
        a = hub.subscribe(["BTCUSDT"])
        with pytest.raises(OverflowError):
            hub.subscribe(["BTCUSDT"])
        assert hub.activate("BTCUSDT", 1)
        with pytest.raises(OverflowError):
            hub.activate("ETHUSDT", 1)
        await hub.unsubscribe(a)
        b = hub.subscribe(["BTCUSDT"])
        assert b.queue.get_nowait()["type"] == "ready"
        await hub.unsubscribe(b)
    asyncio.run(scenario())
