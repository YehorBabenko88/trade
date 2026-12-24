"""Simulated trading routes of Terminan: a strict proxy of Grid's /paper/v1.

Reads go to Grid with the read token, order actions with the operator token;
browser provenance is checked; nothing but Grid is ever contacted.
"""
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

from terminan import data, server

READ, OPERATOR, ACCESS = "read-token-0123456789", "operator-token-0123456789", "a" * 30


class FakePaperGrid:
    def __init__(self):
        self.calls = []

    @contextmanager
    def serve(self, operator=True):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                url = urlsplit(self.path)
                fake.calls.append(("GET", url.path, parse_qs(url.query), self.headers.get("x-grid-token"), None))
                if url.path.startswith("/market/v1/candles"):
                    return self.reply(200, {"api": "grid.market.v1", "candles": [{"t": 0, "o": "1", "h": "1", "l": "1", "c": "1"}]})
                base = {"schema": "grid.paper.v1", "simulation": True}
                name = url.path.removeprefix("/paper/v1/")
                body = {"orders": {"orders": [{"id": 1, "status": "WORKING"}]}, "fills": {"fills": []},
                        "stats": {"open_positions": {"BTCUSDT": {"qty": "1"}}, "trades": [], "summary": {}},
                        "matching": {"cursor": {"state": "OK"}}, "strategy-history": {"runs": []}}.get(name)
                if body is None:
                    return self.reply(404, {"detail": "no"})
                self.reply(200, {**base, **body})

            def do_POST(self):
                url = urlsplit(self.path)
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                token = self.headers.get("x-grid-token")
                fake.calls.append(("POST", url.path, parse_qs(url.query), token, json.loads(raw)))
                if token != OPERATOR:
                    return self.reply(401, {"detail": "bad grid token"})
                self.reply(200, {"schema": "grid.paper.v1", "simulation": True, "accepted": True,
                                 "idempotent": False, "order": {"id": 7}, "internal": "dropped"})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=srv.serve_forever, daemon=True)
        worker.start()
        env = {"TERMINAN_GRID_URL": f"http://127.0.0.1:{srv.server_port}", "TERMINAN_GRID_TOKEN": READ,
               "TERMINAN_GRID_OPERATOR_TOKEN": OPERATOR if operator else ""}
        try:
            with mock.patch.dict(os.environ, env):
                data.reset_caches()
                yield
        finally:
            srv.shutdown()
            srv.server_close()
            worker.join()


@contextmanager
def terminan(env=None):
    with mock.patch.dict(os.environ, env or {}), mock.patch.object(server.Handler, "log_message"), \
            ThreadingHTTPServer(("127.0.0.1", 0), server.Handler) as srv:
        worker = threading.Thread(target=srv.serve_forever)
        worker.start()
        try:
            def call(method, route, body=None, headers=None, host=None):
                with closing(http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)) as c:
                    host = host or f"127.0.0.1:{srv.server_port}"
                    h = {"Host": host}
                    if method == "POST":
                        h.update({"Origin": "http://" + host, "Content-Type": "application/json", "X-Terminan-Paper": "1"})
                    h.update(headers or {})
                    h = {k: v for k, v in h.items() if v is not None}
                    raw = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
                    c.request(method, route, body=raw, headers=h)
                    with c.getresponse() as r:
                        return r.status, json.loads(r.read() or b"null")
            yield call
        finally:
            srv.shutdown()
            worker.join()


ORDER = {"client_id": "term-abc12345", "symbol": "BTCUSDT", "side": "buy", "type": "limit", "qty": "0.5",
         "price": "99.5", "tp": "101", "sl": "98"}


class TerminalRouteTests(unittest.TestCase):
    def test_overview_reads_everything_with_the_read_token(self):
        grid = FakePaperGrid()
        with grid.serve(), terminan() as call:
            status, body = call("GET", "/api/paper/overview?symbol=BTCUSDT")
        self.assertEqual(status, 200)
        self.assertEqual((body["simulation"], body["position"], body["matching"]), (True, {"qty": "1"}, {"state": "OK"}))
        self.assertEqual({c[1] for c in grid.calls}, {"/paper/v1/orders", "/paper/v1/fills", "/paper/v1/stats", "/paper/v1/matching"})
        self.assertEqual({c[3] for c in grid.calls}, {READ})

    def test_place_forwards_with_the_operator_token_and_filters_the_answer(self):
        grid = FakePaperGrid()
        with grid.serve(), terminan() as call:
            status, body = call("POST", "/api/paper/orders", ORDER)
        self.assertEqual(status, 200)
        self.assertEqual(body, {"schema": "grid.paper.v1", "simulation": True, "accepted": True,
                                "idempotent": False, "order": {"id": 7}})
        [(method, path, _, token, sent)] = grid.calls
        self.assertEqual((method, path, token), ("POST", "/paper/v1/orders", OPERATOR))
        self.assertEqual(sent, ORDER)

    def test_modify_cancel_close_paths(self):
        grid = FakePaperGrid()
        with grid.serve(), terminan() as call:
            self.assertEqual(call("POST", "/api/paper/orders/12/modify", {"client_id": "term-mod00001", "price": "100"})[0], 200)
            self.assertEqual(call("POST", "/api/paper/orders/12/modify", {"client_id": "term-mod00002", "tp": None})[0], 200)
            self.assertEqual(call("POST", "/api/paper/orders/12/cancel", {"client_id": "term-cxl00001"})[0], 200)
            self.assertEqual(call("POST", "/api/paper/close", {"client_id": "term-cls00001", "symbol": "BTCUSDT"})[0], 200)
            self.assertEqual(call("POST", "/api/paper/orders/0x1/cancel", {"client_id": "term-cxl00002"}),
                             (404, {"error": "UNKNOWN_ORDER"}))
        self.assertEqual([c[1] for c in grid.calls], ["/paper/v1/orders/12/modify", "/paper/v1/orders/12/modify",
                                                      "/paper/v1/orders/12/cancel", "/paper/v1/positions/close"])
        self.assertEqual(grid.calls[1][4], {"client_id": "term-mod00002", "tp": None})

    def test_read_only_terminan_cannot_place(self):
        grid = FakePaperGrid()
        with grid.serve(operator=False), terminan() as call:
            status, body = call("POST", "/api/paper/orders", ORDER)
        # Audit T-2: refused locally; the read token is never sent with an order action.
        self.assertEqual((status, body), (403, {"error": "OPERATOR_TOKEN_NOT_CONFIGURED"}))
        self.assertEqual(grid.calls, [])

    def test_provenance_and_validation(self):
        grid = FakePaperGrid()
        refused = (403, {"error": "PAPER_PROVENANCE_REFUSED"})
        with grid.serve(), terminan() as call:
            self.assertEqual(call("POST", "/api/paper/orders", ORDER, {"X-Terminan-Paper": None}), refused)
            self.assertEqual(call("POST", "/api/paper/orders", ORDER, {"Origin": "http://evil.example"}), refused)
            self.assertEqual(call("POST", "/api/paper/orders", ORDER, {"Content-Type": "text/plain"}), refused)
            self.assertEqual(call("POST", "/api/paper/orders", ORDER, {"Sec-Fetch-Site": "cross-site"}), refused)
            self.assertEqual(call("POST", "/api/paper/orders?x=1", ORDER), refused)
            self.assertEqual(call("POST", "/api/paper/orders", {**ORDER, "exchange": "bybit"}), (400, {"error": "UNKNOWN_FIELD"}))
            self.assertEqual(call("POST", "/api/paper/orders", {**ORDER, "qty": 0.5}), (400, {"error": "INVALID_QTY"}))
            self.assertEqual(call("POST", "/api/paper/orders", {**ORDER, "client_id": "x"}), (400, {"error": "INVALID_CLIENT_ID"}))
            self.assertEqual(call("POST", "/api/paper/orders", b"[1]"), (400, {"error": "INVALID_REQUEST"}))
            self.assertEqual(call("POST", "/api/paper/orders", b"x" * 5000), (400, {"error": "INVALID_REQUEST"}))
            self.assertEqual(call("POST", "/api/paper/nothing", ORDER), (404, {"error": "UNKNOWN_PAPER_ACTION"}))
        self.assertEqual(grid.calls, [])

    def test_remote_pc_needs_the_access_token(self):
        grid = FakePaperGrid()
        with grid.serve(), terminan({"TERMINAN_ACCESS_TOKEN": ACCESS}) as call:
            self.assertEqual(call("POST", "/api/paper/orders", ORDER, host="10.0.0.5:8770"),
                             (401, {"error": "ACCESS_TOKEN_REQUIRED"}))
            status, _ = call("POST", "/api/paper/orders", ORDER, {"Authorization": "Bearer " + ACCESS}, host="10.0.0.5:8770")
            self.assertEqual(status, 200)
            self.assertEqual(call("GET", "/api/paper/stats", host="10.0.0.5:8770")[0], 401)
        self.assertEqual(len(grid.calls), 1)

    def test_candles_page_back_with_end_ms(self):
        grid = FakePaperGrid()
        with grid.serve(), terminan() as call:
            self.assertEqual(call("GET", "/api/candles?symbol=BTCUSDT&timeframe=5m&end_ms=1767268800000")[0], 200)
            self.assertEqual(call("GET", "/api/candles?symbol=BTCUSDT&end_ms=-5")[0], 400)
        self.assertEqual(grid.calls[0][2]["end_ms"], ["1767268800000"])

    def test_without_grid_the_terminal_shows_nothing_and_refuses_orders(self):
        with mock.patch.dict(os.environ, {"TERMINAN_GRID_URL": ""}), terminan() as call:
            status, body = call("GET", "/api/paper/overview?symbol=BTCUSDT")
            self.assertEqual((status, body["configured"], body["orders"]), (200, False, []))
            self.assertEqual(call("POST", "/api/paper/orders", ORDER), (503, {"error": "GRID_NOT_CONFIGURED"}))


class SafetyTests(unittest.TestCase):
    def test_terminal_module_talks_to_grid_only(self):
        tree = ast.parse(Path(__file__).resolve().parent.parent.joinpath("terminan", "terminal.py").read_text("utf-8"))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imports |= {("." * node.level) + (node.module or "") + ":" + a.name for a in node.names}
        self.assertEqual(imports, {"re", ".:data"})

    def test_static_terminal_has_no_exchange_endpoint(self):
        text = Path(__file__).resolve().parent.parent.joinpath("terminan", "static", "terminal.js").read_text("utf-8").lower()
        for marker in ("bybit", "binance", "websocket", "/v5/order", "api_key"):
            self.assertNotIn(marker, text)
        self.assertIn("/api/paper/orders", text)


if __name__ == "__main__":
    unittest.main()
