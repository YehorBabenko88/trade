"""Exercise the production LiveHub over real loopback WebSockets, not exchange I/O."""
import asyncio
import json

from websockets.asyncio.server import serve

from grid.live_feed import LiveHub, QUEUE_SIZE


def test_shared_relay_socket_backpressure_invalidates_every_symbol():
    async def scenario():
        symbols = ("BTCUSDT", "ETHUSDT")
        release = asyncio.Event()
        subscriptions = []

        def trades(symbol, ids):
            return json.dumps({"topic": f"publicTrade.{symbol}", "data": [
                {"s": symbol, "i": i, "T": 1, "p": "100", "v": "1", "S": "Buy"}
                for i in ids]})

        async def upstream(ws):
            request = json.loads(await ws.recv())
            symbol = request["args"][0].split(".")[1]
            subscriptions.append(request)
            await ws.send(json.dumps({"op": "subscribe", "success": True}))
            if symbol == "ETHUSDT":
                await ws.send(trades(symbol, ["eth-before"]))
            else:
                await release.wait()
                # Two ready events and one ETH event already occupy the slow
                # queue. The final trade in this batch crosses its capacity.
                await ws.send(trades(symbol, [str(i) for i in range(QUEUE_SIZE - 2)]))
                await ws.send(trades(symbol, ["after-overflow"]))
            await ws.wait_closed()

        async with serve(upstream, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            hub = LiveHub(f"ws://127.0.0.1:{port}")
            slow = hub.subscribe(symbols)
            fast = hub.subscribe(["BTCUSDT"])
            try:
                async with asyncio.timeout(10):
                    while slow.queue.qsize() != 3:
                        await asyncio.sleep(0.001)
                    assert (await fast.queue.get())["type"] == "ready"
                    release.set()
                    for i in range(QUEUE_SIZE - 2):
                        assert (await fast.queue.get())["id"] == str(i)
                    assert (await fast.queue.get())["id"] == "after-overflow"
                    events = [slow.queue.get_nowait() for _ in range(slow.queue.qsize())]
                    assert events[-1]["id"] == "after-overflow"
                    gaps = events[:-1]
                    assert len(gaps) == 4
                    assert {(g["symbol"], g["stream"]) for g in gaps} == {
                        (symbol, stream) for symbol in symbols
                        for stream in ("trades", "orderbook")}
                    assert all(g["type"] == "gap" and g["reason"] == "client_backlog" for g in gaps)
                    assert len(subscriptions) == 2  # BTC upstream shared by both subscribers.
                    assert set(hub.tasks) == set(symbols)
                    await hub.unsubscribe(slow)
                    assert set(hub.tasks) == {"BTCUSDT"}
            finally:
                release.set()
                await hub.unsubscribe(slow)
                await hub.unsubscribe(fast)
            assert not hub.tasks and not hub.subscribers

    asyncio.run(scenario())
