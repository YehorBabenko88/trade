"""/api/geometry: Grid history -> Math geometry (real Math peer), background
cache reads, research-only labels, and the static 3D/three.js files."""
import hashlib
import http.client
import json
import math
import os
import random
import re
import threading
import time
import unittest
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from unittest import mock

from terminan import data, math_client
from test_data import FakeGrid, LIVE_END, MINUTE, terminan_server


def setUpModule():
    import math_service_peer
    math_service_peer.ensure()


def minutes(end, n=240, seed=3):
    rng = random.Random(seed)
    price, rows = 100.0, []
    for i in range(n):
        o = price
        price *= math.exp(0.002 * math.sin(i / 6) + rng.gauss(0, 0.001))
        h, lo = max(o, price) * 1.0004, min(o, price) * 0.9996
        rows.append({"open_time": end - (n - 1 - i) * MINUTE, "open": f"{o:.6f}", "high": f"{h:.6f}",
                     "low": f"{lo:.6f}", "close": f"{price:.6f}", "volume": f"{rng.uniform(1, 9):.3f}"})
    return rows


class GeometryGrid(FakeGrid):
    def body(self, path, query):
        if path == "history":
            end = int(query["end_ms"][0]) if "end_ms" in query else LIVE_END
            n = int(query["minutes"][0])
            return {"schema": "math.backtest.market-history.v1", "symbol": query["symbol"][0],
                    "start_ms": end - (n - 1) * MINUTE, "end_ms": end, "candles_1m": minutes(end, n),
                    "trade_aggregates_1m": [], "derivatives": []}
        return super().body(path, query)


def history_requests(grid):
    return [q for path, q in grid.queries if path == "history"]


class GeometryViewTests(unittest.TestCase):
    def setUp(self):
        data.reset_caches()

    def wait_ready(self, end_ms, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if math_client.geometry_results("BTCUSDT", end_ms).get("state") == "READY":
                return
            time.sleep(0.1)
        self.fail("background window was not computed")

    def test_live_window_then_background_cache(self):
        grid = GeometryGrid()
        with grid.serve():
            view = data.geometry("BTCUSDT")
            self.assertEqual((view["schema"], view["source"], view["label"], view["decision_use"]),
                             ("terminan.geometry.v1", "MATH_ANALYZE", "RESEARCH_DIAGNOSTIC", "FORBIDDEN"))
            result = view["result"]
            self.assertEqual((result["status"], result["end_ms"], result["symbol"]), ("OK", LIVE_END, "BTCUSDT"))
            self.assertFalse(result["execution_authority"])
            self.assertEqual(history_requests(grid)[-1]["minutes"], ["240"])
            # Queued now, or already cached/pending from an earlier test on the shared peer.
            background = view["background"]
            self.assertEqual(background["queued"] + background["skipped"], data.GEOMETRY_BACKGROUND["windows"])
            # The live view is cached briefly: no second Grid read.
            data.geometry("BTCUSDT")
            self.assertEqual(len(history_requests(grid)), 1)
            # An earlier window comes from Math's background cache without Grid.
            earlier = LIVE_END - 3 * data.GEOMETRY_BACKGROUND["step_minutes"] * MINUTE
            self.wait_ready(earlier)
            cached = data.geometry("BTCUSDT", earlier)
            self.assertEqual((cached["source"], cached["result"]["end_ms"]), ("MATH_BACKGROUND_CACHE", earlier))
            self.assertEqual(len(history_requests(grid)), 1)
            self.assertIn(earlier, cached["available"])
            # A window not in the cache is fetched from Grid ending at end_ms (causal).
            other = LIVE_END - 7 * MINUTE
            fresh = data.geometry("BTCUSDT", other)
            self.assertEqual((fresh["source"], fresh["result"]["end_ms"]), ("MATH_ANALYZE", other))
            self.assertEqual(history_requests(grid)[-1]["end_ms"], [str(other)])

    def test_http_route_and_refusals(self):
        grid = GeometryGrid()
        with grid.serve(), terminan_server() as get:
            status, _, view = get("/api/geometry?symbol=BTCUSDT")
            self.assertEqual((status, view["result"]["status"]), (200, "OK"))
            for route in ("/api/geometry?symbol=BTCUSDT&end_ms=5", "/api/geometry?symbol=BTCUSDT&end_ms=x",
                          "/api/geometry?symbol=btc"):
                self.assertEqual(get(route)[0], 400, route)
        with mock.patch.dict(os.environ, {"TERMINAN_GRID_URL": ""}):
            self.assertEqual(data.geometry("BTCUSDT")["state"], "NOT_CONFIGURED")

    def test_static_files_are_allowlisted_and_pinned(self):
        readme = files("terminan").joinpath("static/vendor/README.md").read_text()
        pinned = dict(re.findall(r"\| `(three/[^`]+)` \| `[^`]+` \| `([0-9a-f]{64})` \|", readme))
        self.assertEqual(set(pinned), {"three/three.module.js", "three/three.core.js",
                                       "three/OrbitControls.js", "three/LICENSE"})
        for name, digest in pinned.items():
            body = files("terminan").joinpath("static/vendor/" + name).read_bytes()
            self.assertEqual(hashlib.sha256(body).hexdigest(), digest, name)
        from terminan.server import Handler
        with mock.patch.object(Handler, "log_message"), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                def fetch(path):
                    with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as c:
                        c.request("GET", path)
                        r = c.getresponse()
                        return r.status, r.getheader("Content-Type"), r.read()
                status, kind, body = fetch("/static/vendor/three/three.module.js")
                self.assertEqual((status, kind), (200, "text/javascript; charset=utf-8"))
                self.assertEqual(hashlib.sha256(body).hexdigest(), pinned["three/three.module.js"])
                status, kind, body = fetch("/static/geometry3d.js")
                self.assertEqual(status, 200)
                self.assertIn(b"from '/static/vendor/three/OrbitControls.js'", body)
                for bad in ("/static/../server.py", "/static/vendor/three/", "/static/x.js",
                            "/static/vendor/three/three.module.js?x=1#"):
                    self.assertEqual(fetch(bad)[0], 404 if "?" not in bad else 200, bad)
                # Page load stays light: index.html only maps three.js, never loads it.
                status, _, page = fetch("/")
                self.assertNotIn(b'src="/static/vendor', page)
                self.assertIn(b'"three":"/static/vendor/three/three.module.js"', page)
            finally:
                server.shutdown()
                worker.join()


@contextmanager
def fake_math(body):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with mock.patch.dict(os.environ, {"TERMINAN_MATH_URL": f"http://127.0.0.1:{server.server_port}"}):
            yield
    finally:
        server.shutdown()
        server.server_close()


class ResearchOnlyTests(unittest.TestCase):
    def test_math_geometry_claiming_authority_is_refused(self):
        good = {"schema": "math.geometry.analyze.result.v1", "label": "RESEARCH_DIAGNOSTIC",
                "decision_use": "FORBIDDEN", "trading_authorized": False, "execution_authority": False,
                "result": {"symbol": "BTCUSDT"}}
        with fake_math(good):
            self.assertEqual(math_client.geometry_analyze({})["label"], "RESEARCH_DIAGNOSTIC")
        for change in ({"label": "SIGNAL"}, {"decision_use": "ALLOWED"}, {"trading_authorized": True},
                       {"execution_authority": True}, {"result": None}):
            with fake_math({**good, **change}), self.assertRaises(math_client.MathUnavailable):
                math_client.geometry_analyze({})


if __name__ == "__main__":
    unittest.main()
