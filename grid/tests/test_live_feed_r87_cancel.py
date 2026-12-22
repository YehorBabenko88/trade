"""Cancellation must not strand any symbol's close fence."""
import asyncio
import pytest
from grid.live_feed import LiveHub


def test_cancelled_multisymbol_unsubscribe_clears_all_close_fences():
    async def scenario():
        hub = LiveHub("ws://127.0.0.1:9000")
        started, closing = asyncio.Queue(), asyncio.Queue()
        release = asyncio.Event()

        async def loop(symbol):
            started.put_nowait(symbol)
            try:
                await asyncio.Future()
            finally:
                closing.put_nowait(symbol)
                await release.wait()

        hub._loopback_symbol_loop = loop
        sub = hub.subscribe(["BTCUSDT", "ETHUSDT"])
        async with asyncio.timeout(2):
            assert {await started.get(), await started.get()} == set(sub.symbols)
            tasks = list(hub.tasks.values())
            unsubscribe = asyncio.create_task(hub.unsubscribe(sub))
            assert {await closing.get(), await closing.get()} == set(sub.symbols)
            unsubscribe.cancel()
            with pytest.raises(asyncio.CancelledError):
                await unsubscribe
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(0)
            assert not hub._closing, "CLOSE_FENCE_STRANDED"
            assert not hub.tasks and not hub.subscribers
    asyncio.run(scenario())
