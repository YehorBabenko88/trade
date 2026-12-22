"""Explicit bounded capture WebSocket route, no independent provider transport.

This opt-in local listener is not the managed continuous collection profile.
The existing CLI capture writer/collector remains the sole producer.
"""
import asyncio
from contextlib import asynccontextmanager
import hmac
import json
import re
from urllib.parse import parse_qs, urlsplit

from .live_feed import LiveHub


def validate_live_listener(port, token):
    if (type(port) is not int or not 1 <= port <= 65535 or
            type(token) is not str or re.fullmatch(r"[0-9a-f]{64}", token) is None):
        raise ValueError("local live port and 64-hex authorization token required")


@asynccontextmanager
async def live_listener(hub, symbol, token, port):
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosed
    # Port zero is accepted here only for an OS-assigned local socket;
    # the CLI requires a known nonzero port.
    validate_live_listener(port or 1, token)
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("invalid loopback port")

    async def handler(ws):
        tokens = ws.request.headers.get_all("x-grid-token")
        if (len(tokens) != 1 or not tokens[0].isascii() or
                not hmac.compare_digest(tokens[0], token)):
            await ws.close(code=4401)
            return
        try:
            path = urlsplit(ws.request.path)
            params = parse_qs(path.query, strict_parsing=True, max_num_fields=1)
            if path.path != "/market/v1/live" or params != {"symbols": [symbol]}:
                raise ValueError("only the collector symbol is available")
        except ValueError:
            await ws.close(code=4400)
            return
        try:
            sub = hub.subscribe([symbol])
        except OverflowError:
            await ws.close(code=4429)
            return

        async def send():
            while True:
                event = await sub.queue.get()
                await asyncio.wait_for(ws.send(json.dumps(event, allow_nan=False)), 5)

        tasks = [asyncio.create_task(send()), asyncio.create_task(ws.wait_closed())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except ConnectionClosed:
            pass
        except (ConnectionError, TimeoutError):
            await ws.close(code=1013)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await hub.unsubscribe(sub)

    async with serve(handler, "127.0.0.1", port, max_size=4096, max_queue=4,
                     open_timeout=5, close_timeout=2, compression=None) as server:
        yield server


async def run_capture_with_live(collector, *, port, token):
    validate_live_listener(port, token)
    hub = LiveHub()
    async with live_listener(hub, collector.symbol, token, port):
        return await hub.run_trade_capture(collector, epoch=1)
