"""Exercise remaining companion JSON boundaries without external services."""
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from terminan.companion.grid_market import GridMarket, GridUnavailable
from terminan.companion.ports import MetaScalp
from terminan.companion.runtime import Runtime


BAD = (
    b'{"api":"grid.market.v1","api":"grid.market.v1"}',
    b'{"api":"grid.market.v1","nested":{"x":1,"x":2}}',
    b'{"api":"grid.market.v1","value":NaN}',
    b'{"api":"grid.market.v1","value":Infinity}',
    b'{"api":"grid.market.v1","value":1e9999}',
    b'{"api":"grid.market.v1","value":' + b'[' * 129 + b'0' + b']' * 129 + b'}',
    b'{"api":"grid.market.v1","value":"\xff"}',
)
GOOD = b'{"api":"grid.market.v1","price":"1.00000000000000001"}'


class CompanionIngressTests(unittest.IsolatedAsyncioTestCase):
    async def test_grid_refuses_malformed_200_and_preserves_decimal_strings(self):
        for raw in BAD:
            with self.subTest(raw=raw):
                async with httpx.AsyncClient(base_url="http://grid", transport=httpx.MockTransport(
                        lambda _: httpx.Response(200, content=raw))) as client:
                    market = GridMarket("http://grid", "test-token", client=client)
                    with self.assertRaises(GridUnavailable):
                        await market.get("overview")
        async with httpx.AsyncClient(base_url="http://grid", transport=httpx.MockTransport(
                lambda _: httpx.Response(200, content=GOOD))) as client:
            result = await GridMarket("http://grid", "test-token", client=client).get("overview")
            self.assertEqual(result["price"], "1.00000000000000001")

    async def test_metascalp_discovery_rejects_duplicate_and_preserves_valid_response(self):
        seen = []

        def handler(request):
            seen.append(request.url.port)
            content = (b'{"name":"wrong","name":"meta"}' if request.url.port == 17845
                       else b'{"name":"meta"}')
            return httpx.Response(200, content=content)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            meta = MetaScalp.__new__(MetaScalp)
            meta.base = None
            meta.client = client
            self.assertEqual(await meta.discover(), "http://127.0.0.1:17846")
            self.assertEqual(seen, [17845, 17846])

    async def test_metascalp_rest_rejects_invalid_without_repeating_mutation(self):
        for raw in BAD:
            with self.subTest(raw=raw):
                calls = []
                def handler(request):
                    calls.append(request.method)
                    return httpx.Response(200, content=raw)
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    meta = MetaScalp.__new__(MetaScalp)
                    meta.base = "http://127.0.0.1:17845"
                    meta.client = client
                    with self.assertRaises((ValueError, RecursionError)):
                        await meta.request("POST", "/test")
                    self.assertEqual(calls, ["POST"])
        for raw, expected in ((b'[]', []), (b'', None), (GOOD, {"api":"grid.market.v1", "price":"1.00000000000000001"})):
            with self.subTest(raw=raw):
                async with httpx.AsyncClient(transport=httpx.MockTransport(
                        lambda _: httpx.Response(200, content=raw))) as client:
                    meta = MetaScalp.__new__(MetaScalp)
                    meta.base = "http://127.0.0.1:17845"
                    meta.client = client
                    self.assertEqual(await meta.request("GET", "/test"), expected)

    async def test_legacy_websocket_rejects_bad_frames_before_receive(self):
        for raw in (*BAD, b'[]', GOOD, GOOD.decode("utf-8")):
            with self.subTest(raw=raw):
                runtime = Runtime.__new__(Runtime)
                runtime.running = True
                runtime.api = Mock(base="http://127.0.0.1:17845",
                                   discover=AsyncMock(), connections=AsyncMock(return_value=[
                                       {"exchange":"bybit","state":2,"id":1}]))
                runtime.symbols = []
                runtime.refresh_watchlist = AsyncMock()
                status = []
                def record(text):
                    status.append(text)
                    if text.startswith("Monitor "):
                        runtime.running = False
                runtime._status = record
                def receive(_):
                    runtime.running = False
                runtime.receive = Mock(side_effect=receive)
                socket = AsyncMock()
                socket.__aenter__.return_value = socket
                socket.recv.return_value = raw
                with patch("terminan.companion.runtime.websockets.connect", return_value=socket):
                    await runtime._run()
                if raw in (GOOD, GOOD.decode("utf-8")):
                    runtime.receive.assert_called_once_with({"api":"grid.market.v1", "price":"1.00000000000000001"})
                else:
                    runtime.receive.assert_not_called()
                    self.assertTrue(any("UNVERIFIED" in s and s.startswith("Monitor ") for s in status))


if __name__ == "__main__":
    unittest.main()
