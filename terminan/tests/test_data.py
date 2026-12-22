"""Terminan reads market data, fleet nodes and research results only from Grid's API."""
import ast
import http.client
import json
import os
import threading
import unittest
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from terminan import data


def setUpModule():
    # Math is reached only via the real Math service (see math_service_peer).
    import math_service_peer
    math_service_peer.ensure()


HOUR = 3_600_000


class FakeGrid:
    """Minimal stand-in for Grid's /market/v1 read API."""

    def __init__(self):
        self.requests = []
        self.api = "grid.market.v1"
        self.status = 200
        self.oversize = False
        self.candles = {
            "1m": [{"t": 0, "o": "10", "h": "12", "l": "9", "c": "11", "v": "5", "poc": "10",
                    "minutes": 1, "complete": True}],
            "1h": [{"t": 0, "h": "100", "l": "90", "complete": True},
                   {"t": HOUR, "h": "99", "l": "91", "complete": True},
                   {"t": 2 * HOUR, "h": "120", "l": "80", "complete": False}],
        }

    def body(self, path, query):
        if path == "instruments":
            return {"instruments": [{"symbol": "BTCUSDT", "status": "Trading", "tick_size": "0.1"},
                                    {"symbol": "bad symbol"}]}
        if path == "candles":
            return {"candles": self.candles.get(query["timeframe"][0], [])}
        if path == "footprint":
            return {"rows": [{"price": "10", "buy_v": "1", "sell_v": "2"},
                             {"price": "11", "buy_v": "3", "sell_v": "0"},
                             {"price": "10", "buy_v": "4", "sell_v": "1"}]}
        if path == "research":
            return {"results": [{"run_id": "r1", "strategy_id": "s", "strategy_version": "1",
                                 "created_at": 1.0, "metrics": {"sharpe": 1.5}}]}
        if path == "nodes":
            return {"nodes": [{"node_id": "n1", "hostname": "h", "last_seen": "2026-01-01T00:00:00+00:00",
                               "cpu_pct": 1.5, "ram_pct": 2.0, "disk_free_bytes": 10,
                               "assigned_symbols": 3}]}
        return None

    @contextmanager
    def serve(self, token="secret"):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                fake.requests.append((url.path, self.headers.get("x-grid-token")))
                payload = fake.body(url.path.removeprefix("/market/v1/"), parse_qs(url.query))
                if payload is None:
                    self.send_response(404); self.end_headers(); return
                raw = json.dumps({"api": fake.api, **payload}).encode()
                if fake.oversize:
                    raw = b" " * (data.MAX_RESPONSE_BYTES + 10) + raw
                self.send_response(fake.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        env = {"TERMINAN_GRID_URL": f"http://127.0.0.1:{server.server_port}",
               "TERMINAN_GRID_TOKEN": token}
        try:
            with mock.patch.dict(os.environ, env):
                yield
        finally:
            server.shutdown()
            server.server_close()
            worker.join()


@contextmanager
def terminan_server():
    from terminan.server import Handler
    with mock.patch.object(Handler, "log_message"), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            def get(route):
                with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as c:
                    c.request("GET", route)
                    with c.getresponse() as r:
                        return r.status, dict(r.getheaders()), json.load(r)
            yield get
        finally:
            server.shutdown()
            worker.join()


class GridClientTests(unittest.TestCase):
    def test_invalid_symbol(self):
        with self.assertRaises(ValueError):
            data.candles("BTC;DROP")

    def test_not_configured_returns_nothing_without_network(self):
        with mock.patch.dict(os.environ, {"TERMINAN_GRID_URL": ""}), \
                mock.patch("terminan.data.http.client.HTTPConnection") as conn:
            self.assertEqual(data.instruments(), [])
            self.assertEqual(data.candles("BTCUSDT"), [])
            self.assertEqual(data.research("BTCUSDT"), [])
            self.assertEqual(data.nodes(), [])
            self.assertEqual(data.grid_source_status()["connection"], "NOT_CONFIGURED")
        conn.assert_not_called()

    def test_reads_every_dataset_from_grid_with_token(self):
        grid = FakeGrid()
        with grid.serve():
            self.assertEqual(data.instruments(), ["BTCUSDT"])
            self.assertEqual(data.tick_size("BTCUSDT"), 0.1)
            self.assertEqual(data.candles("BTCUSDT")[0]["poc"], "10")
            self.assertEqual(data.research("BTCUSDT")[0]["metrics"], {"sharpe": 1.5})
            self.assertEqual(data.nodes()[0]["node_id"], "n1")
            self.assertEqual(data.grid_source_status(),
                             {"producer": "bybit-cluster-grid", "api": "grid.market.v1",
                              "live_l2": False, "execution_authority": False,
                              "connection": "CONNECTED", "instruments": 1})
        self.assertTrue(grid.requests)
        self.assertTrue(all(token == "secret" for _, token in grid.requests))

    def test_footprint_is_summed_per_price_highest_first(self):
        with FakeGrid().serve():
            self.assertEqual(data.footprint("BTCUSDT"), [
                {"price": "11", "buy": "3", "sell": "0", "delta": "3"},
                {"price": "10", "buy": "5", "sell": "3", "delta": "2"}])

    def test_contract_violations_fail_closed_without_leaking(self):
        for setup in (lambda g: setattr(g, "api", "other.v9"),
                      lambda g: setattr(g, "status", 401),
                      lambda g: setattr(g, "oversize", True)):
            grid = FakeGrid()
            setup(grid)
            with grid.serve(token="never-print-me"):
                with self.assertRaises(data.GridUnavailable):
                    data.candles("BTCUSDT")
                status = data.grid_source_status()
            self.assertEqual(status["connection"], "UNAVAILABLE")
            self.assertNotIn("never-print-me", json.dumps(status))

    def test_bad_url_is_rejected_without_network(self):
        for url in ("ftp://grid", "http://user:pw@grid", "http://grid:99999", "http://grid/?q=1"):
            with mock.patch.dict(os.environ, {"TERMINAN_GRID_URL": url}), \
                    mock.patch("terminan.data.http.client.HTTPConnection") as conn:
                with self.assertRaises(data.GridUnavailable):
                    data.candles("BTCUSDT")
                self.assertEqual(data.grid_source_status()["connection"], "UNAVAILABLE")
            conn.assert_not_called()

    def test_unreachable_grid_is_unavailable(self):
        with mock.patch.dict(os.environ, {"TERMINAN_GRID_URL": "http://127.0.0.1:9"}):
            with self.assertRaises(data.GridUnavailable):
                data.instruments()

    def test_data_layer_opens_no_database(self):
        tree = ast.parse(Path(data.__file__).read_text(encoding="utf-8"))
        imported = {alias.name.split(".")[0] for node in ast.walk(tree)
                    if isinstance(node, (ast.Import, ast.ImportFrom))
                    for alias in getattr(node, "names", [])}
        imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                     if isinstance(node, ast.ImportFrom) and node.module}
        self.assertFalse(imported & {"sqlite3", "psycopg", "psycopg2", "asyncpg"})


class HttpRouteTests(unittest.TestCase):
    def test_routes_serve_grid_data(self):
        with FakeGrid().serve(), terminan_server() as get:
            status, headers, body = get("/api/candles?symbol=BTCUSDT&timeframe=1m")
            self.assertEqual((status, headers["X-Terminan-Data-Status"]), (200, "grid.market.v1"))
            self.assertEqual(body[0]["c"], "11")
            self.assertEqual(get("/api/instruments")[2], ["BTCUSDT"])
            self.assertEqual(get("/api/research?symbol=BTCUSDT")[2][0]["run_id"], "r1")
            self.assertEqual(get("/api/status")[2]["grid_source"]["connection"], "CONNECTED")
            monitor = get("/api/monitor")[2]
            self.assertEqual((monitor["total"], monitor["nodes"][0]["assigned_symbols"]), (1, 3))

    def test_levels_are_computed_by_math_from_closed_grid_candles(self):
        with FakeGrid().serve(), terminan_server() as get:
            status, _, levels = get("/api/levels?symbol=BTCUSDT")
        self.assertEqual(status, 200)
        # The open 3rd candle (h=120, l=80) is excluded, so the first hour's
        # high (100) and low (90) survive the second hour (99/91).
        prices = {(lv["timeframe"], lv["side"], lv["price"]) for lv in levels}
        self.assertEqual(prices, {("1h", "high", 100.0), ("1h", "low", 90.0),
                                  ("1h", "high", 99.0), ("1h", "low", 91.0)})

    def test_grid_down_is_503_without_details(self):
        grid = FakeGrid()
        grid.status = 500
        with grid.serve(), terminan_server() as get:
            for route in ("/api/candles?symbol=BTCUSDT", "/api/levels?symbol=BTCUSDT"):
                self.assertEqual(get(route)[0::2], (503, {"error": "Grid unavailable"}))
            self.assertEqual(get("/api/status")[2]["grid_source"]["connection"], "UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
