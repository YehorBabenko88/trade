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
MINUTE = 60_000
LIVE_END = 1_767_700_000_000 // MINUTE * MINUTE


def full_hour(end):
    """Every closed minute of the hour ending at ``end`` (inclusive)."""
    return [{"open_time": end - i * MINUTE, "open": "100", "high": "101", "low": "99", "close": "100",
             "volume": "1"} for i in range(59, -1, -1)]


class FakeGrid:
    """Minimal stand-in for Grid's /market/v1 read API."""

    def __init__(self):
        self.requests = []
        self.queries = []
        self.api = "grid.market.v1"
        self.live_candles = []          # closed minutes of the live hour
        self.analysis = []              # history_analysis_state rows
        self.status = 200
        self.oversize = False
        self.delay = {}                 # path -> seconds to wait before answering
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
        if path == "history":
            end = int(query["end_ms"][0]) if "end_ms" in query else LIVE_END
            start = end - (int(query["minutes"][0]) - 1) * MINUTE
            candles = self.live_candles if "end_ms" not in query else full_hour(end)
            return {"schema": "math.backtest.market-history.v1", "symbol": query["symbol"][0],
                    "start_ms": start, "end_ms": end, "candles_1m": candles,
                    "trade_aggregates_1m": [], "derivatives": []}
        if path == "history-analysis":
            return {"rows": self.analysis}
        if path == "volume-profile":
            return {"symbol": query["symbol"][0], "days": [
                {"day": "2026-01-04", "poc": "100.5", "vah": "102", "val": "99", "v": "1234",
                 "levels": 5, "stale": False},
                {"day": "2026-01-03", "poc": "98", "vah": "99.5", "val": "97", "v": "10", "stale": True}]}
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
                fake.queries.append((url.path.removeprefix("/market/v1/"), parse_qs(url.query)))
                if fake.delay.get(url.path.removeprefix("/market/v1/")):
                    import time
                    time.sleep(fake.delay[url.path.removeprefix("/market/v1/")])
                payload = fake.body(url.path.removeprefix("/market/v1/"), parse_qs(url.query))
                if payload is None:
                    self.send_response(404); self.end_headers(); return
                raw = json.dumps(payload if "schema" in payload else {"api": fake.api, **payload}).encode()
                if fake.oversize:
                    raw = b" " * (data.MAX_RESPONSE_BYTES + 10) + raw
                self.send_response(fake.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the client gave up (deadline tests)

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



class LoadAndFreshnessTests(unittest.TestCase):
    """Levels skip Grid's POC work and are cached; Grid outages fail fast."""

    def setUp(self):
        data.reset_caches()
        self.addCleanup(data.reset_caches)

    def test_footprint_keeps_the_newest_minute_per_price(self):
        grid = FakeGrid()
        grid.body = lambda path, query: {"rows": [
            {"t": 60_000, "price": "10", "buy_v": "1", "sell_v": "2"},
            {"t": 180_000, "price": "10", "buy_v": "4", "sell_v": "1"},
            {"t": 120_000, "price": "11", "buy_v": "3", "sell_v": "0"},
            {"t": "late", "price": "12", "buy_v": "1", "sell_v": "0"}]} if path == "footprint" else None
        with grid.serve():
            rows = data.footprint("BTCUSDT")
        self.assertEqual(rows, [{"price": "12", "buy": "1", "sell": "0", "delta": "1"},
                                {"price": "11", "buy": "3", "sell": "0", "delta": "3", "t": 120_000},
                                {"price": "10", "buy": "5", "sell": "3", "delta": "2", "t": 180_000}])

    def test_levels_skip_poc_profiles_and_are_cached_per_symbol(self):
        from terminan.server import levels_for
        grid = FakeGrid()
        with grid.serve():
            first = levels_for("BTCUSDT")
            asked = [q for p, q in grid.queries if p == "candles"]
            self.assertEqual(sorted(q["timeframe"][0] for q in asked), ["1d", "1h", "4h"])
            self.assertTrue(all(q["poc"] == ["0"] and q["limit"] == ["1000"] for q in asked))
            count = len(grid.queries)
            self.assertEqual(levels_for("BTCUSDT"), first)
            self.assertEqual(len(grid.queries), count)  # served from the cache
            # The chart keeps asking for POCs (no poc parameter at all).
            data.candles("BTCUSDT", "1h")
            self.assertNotIn("poc", grid.queries[-1][1])

    def test_instruments_are_cached_and_dropped_on_failure(self):
        grid = FakeGrid()
        with grid.serve():
            self.assertEqual(data.instruments(), ["BTCUSDT"])
            self.assertEqual(data.tick_size("BTCUSDT"), 0.1)
            self.assertEqual(data.grid_source_status()["connection"], "CONNECTED")
            self.assertEqual([p for p, _ in grid.queries].count("instruments"), 1)
            grid.status = 500
            with self.assertRaises(data.GridUnavailable):
                data.candles("BTCUSDT")
            # Any failed Grid read drops the cache, so status re-checks Grid.
            self.assertEqual(data.grid_source_status()["connection"], "UNAVAILABLE")

    def test_levels_short_circuit_after_grid_was_unavailable(self):
        from terminan.server import levels_for
        grid = FakeGrid()
        grid.status = 500
        with grid.serve():
            with self.assertRaises(data.GridUnavailable):
                levels_for("BTCUSDT")
            grid.status = 200
            count = len(grid.queries)
            with self.assertRaises(data.GridUnavailable):
                levels_for("BTCUSDT")
            with self.assertRaises(data.GridUnavailable):
                data.strategy_readiness("BTCUSDT")
            self.assertEqual(len(grid.queries), count)  # no new Grid request
            data._broken.clear()  # the short circuit lasts BREAKER_SECONDS
            self.assertTrue(levels_for("BTCUSDT"))

    def test_expired_deadline_makes_no_request(self):
        from terminan import math_client
        with mock.patch.dict(os.environ, {"TERMINAN_GRID_URL": "http://127.0.0.1:9"}), \
                mock.patch("terminan.data.http.client.HTTPConnection") as grid_conn, \
                mock.patch("terminan.math_client.http.client.HTTPConnection") as math_conn:
            with data.deadline(0):
                with self.assertRaises(data.DeadlineExceeded):
                    data.grid_get("instruments")
                with self.assertRaises(math_client.MathUnavailable):
                    math_client.request("GET", "/math/v1/health")
        grid_conn.assert_not_called()
        math_conn.assert_not_called()

    def test_readiness_history_stops_at_the_overall_deadline(self):
        grid = FakeGrid()
        grid.delay = {"history-analysis": 3}
        import time
        with grid.serve(), mock.patch.object(data, "READINESS_DEADLINE_SECONDS", 1.5):
            started = time.monotonic()
            report = data.strategy_readiness("BTCUSDT")
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.8)
        self.assertEqual((report["window"], report["history"]["state"]), ("live", "DEADLINE_EXCEEDED"))


class HistoryReadinessTests(unittest.TestCase):
    """Math readiness on downloaded history next to, never instead of, the live hour."""

    def analysis(self, through, reason="archive_pending"):
        return [{"symbol": "ETHUSDT", "analyzed_through": through, "minutes": 1, "frontier": None,
                 "frontier_reason": "recent_minutes", "updated_at": 0},
                {"symbol": "BTCUSDT", "analyzed_through": through, "minutes": 1441, "frontier": None,
                 "frontier_reason": reason, "updated_at": 0}]

    def test_live_not_ready_evaluates_last_analyzed_hour_separately(self):
        grid = FakeGrid()
        through = LIVE_END - 5 * HOUR
        grid.analysis = self.analysis(through + 30_000)
        with grid.serve():
            report = data.strategy_readiness("BTCUSDT")
        self.assertEqual((report["window"], report["end_ms"]), ("live", LIVE_END))
        self.assertTrue(report["strategies"])
        self.assertFalse(any(s["ready"] for s in report["strategies"]))
        history = report["history"]
        self.assertEqual((history["window"], history["state"], history["end_ms"], history["frontier_reason"]),
                         ("history", "EVALUATED", through, "archive_pending"))
        self.assertEqual(history["analyzed_through"], through + 30_000)
        self.assertEqual((history["report"]["end_ms"], history["report"]["start_ms"]), (through, through - 59 * MINUTE))
        self.assertTrue(all(s["ready"] for s in history["report"]["strategies"]))
        windows = [q for p, q in grid.queries if p == "history"]
        self.assertEqual(windows, [{"symbol": ["BTCUSDT"], "minutes": ["60"]},
                                   {"symbol": ["BTCUSDT"], "minutes": ["60"], "end_ms": [str(through)]}])

    def test_ready_live_window_skips_history(self):
        grid = FakeGrid()
        grid.live_candles = full_hour(LIVE_END)
        grid.analysis = self.analysis(LIVE_END - HOUR)
        with grid.serve():
            report = data.strategy_readiness("BTCUSDT")
        self.assertTrue(all(s["ready"] for s in report["strategies"]))
        self.assertIsNone(report["history"])
        self.assertNotIn("history-analysis", [p for p, _ in grid.queries])

    def test_history_states_never_fail_the_live_report(self):
        grid = FakeGrid()
        with grid.serve():
            self.assertEqual(data.strategy_readiness("BTCUSDT")["history"]["state"], "NOT_ANALYZED")
            grid.analysis = self.analysis(LIVE_END)
            history = data.strategy_readiness("BTCUSDT")["history"]
            self.assertEqual((history["state"], history["report"]), ("SAME_AS_LIVE", None))
            grid.analysis = [{"symbol": "BTCUSDT", "analyzed_through": "soon", "minutes": 1}]
            self.assertEqual(data.strategy_readiness("BTCUSDT")["history"]["state"], "GRID_UNAVAILABLE")
            original = grid.body
            grid.body = lambda path, query: None if path == "history-analysis" else original(path, query)
            report = data.strategy_readiness("BTCUSDT")
        self.assertEqual((report["window"], report["history"]["state"]), ("live", "GRID_UNAVAILABLE"))

    def test_explicit_end_ms_is_a_labelled_history_window(self):
        grid = FakeGrid()
        end = LIVE_END - 2 * HOUR
        with grid.serve():
            report = data.strategy_readiness("BTCUSDT", end)
            self.assertEqual((report["window"], report["end_ms"]), ("history", end))
            self.assertNotIn("history", report)
            for bad in (end + 1, -MINUTE, "1"):
                with self.assertRaises(ValueError):
                    data.strategy_readiness("BTCUSDT", bad)

    def test_history_analysis_and_daily_levels_are_validated(self):
        grid = FakeGrid()
        grid.analysis = self.analysis(LIVE_END, reason="archive_discovery_pending") + [
            {"symbol": "SOLUSDT", "analyzed_through": 5, "minutes": 0, "frontier": 6,
             "frontier_reason": "<script>", "updated_at": None, "extra": 1}]
        with grid.serve():
            rows = data.history_analysis()
            self.assertEqual(rows[2], {"symbol": "SOLUSDT", "analyzed_through": 5, "frontier": 6,
                                       "updated_at": None, "minutes": 0, "frontier_reason": None})
            self.assertEqual(rows[1]["frontier_reason"], "archive_discovery_pending")
            data.history_analysis("BTCUSDT")
            self.assertEqual(grid.queries[-1], ("history-analysis", {"symbol": ["BTCUSDT"]}))
            self.assertEqual(data.volume_profile("BTCUSDT", 1), [
                {"day": "2026-01-04", "stale": False, "poc": "100.5", "vah": "102", "val": "99", "v": "1234"}])
            self.assertEqual(grid.queries[-1][1]["days"], ["1"])
            self.assertTrue(data.volume_profile("BTCUSDT", 500)[1]["stale"])
            self.assertEqual(grid.queries[-1][1]["days"], ["90"])
            for bad in ({"symbol": "BTCUSDT", "analyzed_through": -1, "minutes": 0},
                        {"symbol": "bad", "analyzed_through": 1, "minutes": 0},
                        {"symbol": "BTCUSDT", "analyzed_through": 1, "minutes": True}):
                grid.analysis = [bad]
                with self.assertRaises(data.GridUnavailable):
                    data.history_analysis()
            original = grid.body
            grid.body = lambda path, query: {"days": [{"day": "x", "poc": "1"}]} if path == "volume-profile" else original(path, query)
            with self.assertRaises(data.GridUnavailable):
                data.volume_profile("BTCUSDT")
            grid.body = lambda path, query: {"days": [{"day": "2026-01-01", "poc": 1.5}]} if path == "volume-profile" else original(path, query)
            with self.assertRaises(data.GridUnavailable):
                data.volume_profile("BTCUSDT")
        with mock.patch.dict(os.environ, {"TERMINAN_GRID_URL": ""}):
            self.assertEqual((data.history_analysis(), data.volume_profile("BTCUSDT")), ([], []))

    def test_http_routes(self):
        grid = FakeGrid()
        grid.analysis = self.analysis(LIVE_END - HOUR)
        with grid.serve(), terminan_server() as get:
            status, _, rows = get("/api/history-analysis")
            self.assertEqual((status, [r["symbol"] for r in rows]), (200, ["ETHUSDT", "BTCUSDT"]))
            status, _, days = get("/api/volume-profile?symbol=BTCUSDT&days=3")
            self.assertEqual((status, days[0]["poc"]), (200, "100.5"))
            self.assertEqual(grid.queries[-1][1]["days"], ["3"])
            status, _, live = get("/api/strategy-readiness?symbol=BTCUSDT")
            self.assertEqual((status, live["window"], live["history"]["state"]), (200, "live", "EVALUATED"))
            status, _, report = get(f"/api/strategy-readiness?symbol=BTCUSDT&end_ms={LIVE_END - HOUR}")
            self.assertEqual((status, report["window"]), (200, "history"))
            for route in ("/api/strategy-readiness?symbol=BTCUSDT&end_ms=-60000",
                          "/api/strategy-readiness?symbol=BTCUSDT&end_ms=1e5",
                          "/api/volume-profile?symbol=BTCUSDT&days=x",
                          "/api/volume-profile?symbol=btc"):
                self.assertEqual(get(route)[0], 400, route)


if __name__ == "__main__":
    unittest.main()
