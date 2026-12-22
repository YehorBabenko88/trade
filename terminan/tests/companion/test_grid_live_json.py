"""Exercise the actual live receive loop with synthetic WebSocket frames."""
import asyncio
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock

from terminan.companion.grid_live import GridLiveSession


class OneFrame:
    def __init__(self, raw):
        self.raw = raw

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        yield self.raw


class GridLiveJsonTests(unittest.IsolatedAsyncioTestCase):
    async def receive(self, raw):
        gaps = []

        async def on_gap(stream, symbols, reason):
            gaps.append((stream, tuple(symbols), reason))
            if stream == "orderbook":
                live.stop_event.set()

        live = GridLiveSession({"BTCUSDT": Decimal("0.5")},
                               connect=lambda _: OneFrame(raw), on_gap=on_gap)
        live.handle = AsyncMock()
        await asyncio.wait_for(live._run(), timeout=2)
        return live.handle, gaps

    async def test_invalid_frames_never_reach_handler(self):
        bad = [
            ('{"type":"ready","type":"trade"}', "ValueError"),
            ('{"type":"ready","extra":{"x":1,"x":2}}', "ValueError"),
            ('{"value":NaN}', "ValueError"),
            ('{"value":Infinity}', "ValueError"),
            ('{"value":-Infinity}', "ValueError"),
            ('{"value":1e9999}', "ValueError"),
            ('{"value":' + '[' * 129 + '0' + ']' * 129 + '}', "ValueError"),
            ('[]', "ValueError"),
            (b'{"value":"\xff"}', "UnicodeDecodeError"),
        ]
        for raw, reason in bad:
            with self.subTest(raw=raw):
                handler, gaps = await self.receive(raw)
                handler.assert_not_awaited()
                self.assertEqual(gaps, [
                    ("trades", ("BTCUSDT",), reason),
                    ("orderbook", ("BTCUSDT",), reason),
                ])

    async def test_valid_text_and_binary_frames(self):
        raw = '{"type":"ready","symbol":"BTCUSDT","price":"1.00000000000000001","value":1.25}'
        for frame in (raw, raw.encode("utf-8")):
            with self.subTest(frame=frame):
                handler, gaps = await self.receive(frame)
                handler.assert_awaited_once_with({
                    "type": "ready", "symbol": "BTCUSDT",
                    "price": "1.00000000000000001", "value": 1.25,
                })
                self.assertEqual(gaps, [
                    ("trades", ("BTCUSDT",), "grid_closed"),
                    ("orderbook", ("BTCUSDT",), "grid_closed"),
                ])


if __name__ == "__main__":
    unittest.main()
