"""Passive relay handoff; no claim about external collector socket ownership."""
import asyncio

import pytest

from grid.live_feed import LiveHub

S = "BTCUSDT"


def trade(identity):
    return {"type": "trade", "symbol": S, "id": identity, "t": 1,
            "p": "100", "v": "1", "side": "Buy"}


def gaps(sub, reason):
    assert [sub.queue.get_nowait() for _ in range(2)] == [
        {"type": "gap", "symbol": S, "stream": stream, "reason": reason}
        for stream in ("trades", "orderbook")]


def ready(sub):
    assert sub.queue.get_nowait() == {"type": "ready", "symbol": S}


@pytest.mark.parametrize("repeat", range(6))
def test_passive_handoff_preserves_epoch_and_refuses_stale_publication(repeat):
    async def scenario():
        hub = LiveHub()
        baseline_tasks = asyncio.all_tasks()
        a = hub.subscribe([S])
        gaps(a, "collector_unavailable")
        assert hub.publish(S, 7, trade("before-ready")) is False, "PRE_READY_PUBLISH"
        assert a.queue.empty()
        assert hub.activate(S, 7) is True
        ready(a)
        b = hub.subscribe([S])
        ready(b)
        assert hub.publish(S, 7, trade("first")) is True
        assert a.queue.get_nowait() == b.queue.get_nowait() == trade("first")
        await hub.unsubscribe(a)
        await hub.unsubscribe(b)
        assert not hub.subscribers
        assert hub.publish(S, 7, trade("zero-viewers")) is True
        c = hub.subscribe([S])
        ready(c)
        assert c.queue.empty()
        assert hub.invalidate(S, 7) is True
        gaps(c, "collector_unavailable")
        assert hub.publish(S, 7, trade("invalidated")) is False, "INVALIDATED_PUBLISH"
        assert c.queue.empty()
        await hub.unsubscribe(c)
        d = hub.subscribe([S])
        gaps(d, "collector_unavailable")
        assert hub.activate(S, 8) is True
        ready(d)
        assert hub.publish(S, 7, trade("stale")) is False, "STALE_EPOCH_PUBLISH"
        assert hub.invalidate(S, 7) is False
        assert d.queue.empty()
        assert hub.publish(S, 8, trade("fresh")) is True
        assert d.queue.get_nowait() == trade("fresh")
        await hub.unsubscribe(d)
        assert not hub.subscribers
        assert asyncio.all_tasks() == baseline_tasks, "DOWNSTREAM_SPAWNED_TASK"

    asyncio.run(scenario())
