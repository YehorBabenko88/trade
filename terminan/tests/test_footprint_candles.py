"""/api/footprint-candles for the cluster curtain: bounds checked before Grid is
asked, the read token only, Grid's contract checked, refusals typed."""
import unittest
from unittest.mock import patch

from terminan import data
from test_control import GRID_TOKEN, FakeGrid, terminan

PATH = "/market/v1/footprint-candles"


def grid_body(**over):
    body = {"schema": "grid.footprint-candles.v1", "symbol": "BTCUSDT", "timeframe": "5m", "step": "0.5",
            "start_ms": 0, "end_ms": 600000, "covered_through_ms": 420000,
            "candles": [{"t": 0, "levels": [["100", "15", "10"], ["100.5", "5", "0"]], "buy_n": 1, "sell_n": 1},
                        {"t": 300000, "levels": [["100.5", "15", "4"], ["x", "1", "1"], ["101", "-1", "1"]]}],
            "trading_authorized": False, "execution_authority": False}
    body.update(over)
    return body


class FootprintCandlesTests(unittest.TestCase):
    def setUp(self):
        data.reset_caches()

    def serve(self, status=200, body=None):
        grid = FakeGrid()
        grid.overrides[("GET", PATH)] = (status, grid_body() if body is None else body)
        return grid

    def test_cells_are_passed_through_with_the_read_token_and_bad_cells_dropped(self):
        grid = self.serve()
        with grid.serve(), terminan() as (client, _):
            status, body, _ = client.get("/api/footprint-candles?symbol=BTCUSDT&timeframe=5m&limit=2&step=0.5")
        self.assertEqual(status, 200)
        self.assertEqual((body["state"], body["covered_through_ms"], body["dropped_cells"]), ("OK", 420000, 2))
        self.assertEqual(body["candles"][0]["levels"], [["100", "15", "10"], ["100.5", "5", "0"]])
        self.assertEqual(body["candles"][1]["levels"], [["100.5", "15", "4"]])
        self.assertIs(body["trading_authorized"], False)
        method, path, token, _ = grid.requests[-1]
        self.assertEqual((method, path, token), ("GET", PATH, GRID_TOKEN))

    def test_bounds_are_refused_before_grid_is_asked(self):
        grid = self.serve()
        with grid.serve(), terminan() as (client, _):
            for bad in ("timeframe=1d&step=1", "timeframe=1m&step=0", "timeframe=1m&step=-1", "timeframe=1m&step=1e3",
                        "timeframe=1m&step=1&limit=0", "timeframe=1m&step=1&limit=201", "timeframe=1m",
                        "timeframe=1m&step=1&end_ms=x", "symbol=bad!&timeframe=1m&step=1"):
                with self.subTest(bad=bad):
                    query = bad if bad.startswith("symbol=") else "symbol=BTCUSDT&" + bad
                    self.assertEqual(client.get("/api/footprint-candles?" + query)[0], 400)
        self.assertEqual([r for r in grid.requests if r[1] == PATH], [])

    def test_grid_refusal_is_typed_and_a_broken_contract_is_unavailable(self):
        with self.serve(422, {"detail": {"error": "TOO_MANY_LEVELS"}}).serve(), terminan() as (client, _):
            status, body, _ = client.get("/api/footprint-candles?symbol=BTCUSDT&timeframe=5m&step=0.1")
        self.assertEqual((status, body["state"], body["grid_status"], body["candles"]), (200, "GRID_REFUSED", 422, []))
        for broken in (grid_body(trading_authorized=True), grid_body(schema="other"), grid_body(symbol="ETHUSDT"),
                       grid_body(candles=[{"t": "0", "levels": []}]), grid_body(candles=[{"t": 0, "levels": [[1]] * 401}])):
            data.reset_caches()
            with self.subTest(broken=str(broken)[:60]), self.serve(200, broken).serve(), terminan() as (client, _):
                self.assertEqual(client.get("/api/footprint-candles?symbol=BTCUSDT&timeframe=5m&step=0.5")[0], 503)

    def test_reads_need_a_loopback_host(self):
        with self.serve().serve(), terminan() as (client, _):
            status, body, _ = client.request("GET", "/api/footprint-candles?symbol=BTCUSDT&step=1",
                                             headers={"Host": "evil.example:8765"})
        self.assertEqual((status, body), (403, {"error": "HOST_NOT_LOOPBACK"}))

    def test_not_configured(self):
        with patch.object(data, "grid_endpoint", return_value=None):
            out = data.footprint_candles("BTCUSDT", "1m", 10, "1")
        self.assertEqual((out["state"], out["candles"], out["trading_authorized"]), ("NOT_CONFIGURED", [], False))

    def test_the_curtain_modules_are_served(self):
        import http.client
        from contextlib import closing
        with FakeGrid().serve(), terminan() as (client, _):
            for name, marker in (("cluster_curtain.js", b"export function"), ("cluster_view.js", b"export function")):
                with closing(http.client.HTTPConnection("127.0.0.1", client.port, timeout=10)) as c:
                    c.request("GET", "/static/" + name)
                    r = c.getresponse()
                    self.assertEqual(r.status, 200)
                    self.assertIn(marker, r.read())


if __name__ == "__main__":
    unittest.main()
