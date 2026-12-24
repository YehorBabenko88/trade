"""System views, compute jobs and the operator control MVP against a fake Grid.

The fake Grid is a real HTTP server on loopback; Terminan is exercised through
its own HTTP server, as a browser would.
"""
import http.client
import json
import os
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from terminan import control, system

GRID_TOKEN = "grid-secret-never-leak"
OPERATOR = "operator-token-0123456789"
RESULT = {"schema": "math.backtest.result.v1", "job_id": "job-1", "status": "COMPLETED",
          "error": None, "request_sha256": "a" * 64, "history_sha256": {"BTCUSDT": "b" * 64},
          "metrics": {"net_pnl": "12.5", "sharpe": 1.25, "curve": [1, 2]}, "trades": 7,
          "math_version": "0.1.0", "execution_authority": False, "trading_authorized": False}
JOB = {"job_id": "job-1", "status": "COMPLETED", "job_type": "math.backtest.v1",
       "node_id": "n1", "attempts": 1, "created_at": "2026-12-13T00:00:00+00:00",
       "updated_at": 1765584000.5,
       "request": {"schema": "math.backtest.job.v1",
                   "strategy": {"id": "s", "version": "1", "parameters": {}},
                   "symbols": ["BTCUSDT"], "start_ms": 0, "end_ms": 60000, "timeframe": "1m"}}
JOB_REQUEST = {"schema": "math.backtest.job.v1",
               "strategy": {"id": "s", "version": "1", "parameters": {"x": 1}},
               "symbols": ["BTCUSDT"], "start_ms": 0, "end_ms": 60000, "timeframe": "1m"}


class FakeGrid:
    def __init__(self):
        self.requests = []  # (method, path, token, body)
        self.overrides = {}  # path -> (status, payload)

    def answer(self, method, path, body):
        if (method, path) in self.overrides:
            return self.overrides[(method, path)]
        if method == "GET":
            found = {
                "/health": {"ok": True, "pid": 1, "service": "Grid", "runtime_state": "RUNNING"},
                "/status": {"nodes": {"n1": {"node_id": "n1", "cpu_pct": 3.5,
                                             "credential": "node-secret",
                                             "nested": {"x": 1}}},
                            "assignments": {"n1": ["BTCUSDT"]}, "instrument_count": 1},
                "/lifecycle": {"phase": "INFRASTRUCTURE", "completed": [], "details": {},
                               "updated_at": None,
                               "capabilities": {"collect_live": False, "paper": False}},
                "/control/update/status": {"state": "healthy", "current": "1.0",
                                           "previous": "", "pending": "", "running": False,
                                           "unknown": "dropped"},
                "/compute/jobs": {"jobs": [JOB]},
                "/compute/jobs/job-1": JOB,
                "/compute/jobs/job-1/result": {"result": RESULT},
            }.get(path)
            return (200, found) if found is not None else (404, {"detail": "no"})
        if path == "/compute/jobs":
            return 200, {"job_id": "job-2", "status": "queued"}
        if path == "/compute/jobs/job-1/cancel":
            return 200, {"job_id": "job-1", "status": "cancelled"}
        if path == "/fleet/pause":
            return 200, {"state": "STOPPING", "reason": "global STOP fanout"}
        if path == "/fleet/resume":
            return 200, {"state": "RESUMING", "reason": "global RESUME fanout"}
        if path.startswith("/nodes/") and path.endswith("/commands"):
            return 200, {"command_id": "c-9", "status": "queued"}
        return 404, {"detail": "no"}

    @contextmanager
    def serve(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, method):
                url = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.requests.append((method, url.path, self.headers.get("x-grid-token"), body))
                status, payload = fake.answer(method, url.path, body)
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self._reply("GET")

            def do_POST(self):
                self._reply("POST")

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with mock.patch.dict(os.environ, {
                    "TERMINAN_GRID_URL": f"http://127.0.0.1:{server.server_port}",
                    "TERMINAN_GRID_TOKEN": GRID_TOKEN,
                    "TERMINAN_GRID_OPERATOR_TOKEN": GRID_OPERATOR_TOKEN}):
                yield
        finally:
            server.shutdown()
            server.server_close()
            worker.join()


class Client:
    def __init__(self, port):
        self.port = port
        self.host = f"127.0.0.1:{port}"

    def request(self, method, route, body=None, headers=None, raw=None):
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)) as c:
            payload = raw if raw is not None else (
                None if body is None else json.dumps(body).encode())
            c.putrequest(method, route, skip_host=True)
            sent = {"Host": self.host, **(headers or {})}
            if payload is not None:
                sent.setdefault("Content-Length", str(len(payload)))
            for k, v in sent.items():
                if v is not None:
                    c.putheader(k, v)
            c.endheaders(payload)
            with c.getresponse() as r:
                text = r.read()
                return r.status, json.loads(text) if text else None, text

    def get(self, route, **headers):
        return self.request("GET", route, headers=headers)

    def control(self, route, body=None, **override):
        headers = {"Origin": "http://" + self.host, "Content-Type": "application/json",
                   "X-Terminan-Control": "1", "X-Terminan-Operator-Token": OPERATOR,
                   "Sec-Fetch-Site": "same-origin"}
        headers.update(override)
        return self.request("POST", route, body={} if body is None else body, headers=headers)


GRID_OPERATOR_TOKEN = "fake-grid-operator-token-default-0123"


@contextmanager
def terminan(control_token=OPERATOR, state_dir=None):
    from terminan.server import Handler
    with tempfile.TemporaryDirectory() as tmp:
        env = {"TERMINAN_STATE_DIR": state_dir or tmp, "TERMINAN_CONTROL_TOKEN": control_token}
        with mock.patch.dict(os.environ, env), mock.patch.object(Handler, "log_message"), \
                ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                yield Client(server.server_port), Path(state_dir or tmp) / control.AUDIT_FILE
            finally:
                server.shutdown()
                worker.join()


def audit_lines(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class SystemViewTests(unittest.TestCase):
    def test_views_pass_through_validated_grid_state(self):
        grid = FakeGrid()
        with grid.serve(), terminan() as (client, _):
            health = client.get("/api/grid/health")[1]
            self.assertEqual(health, {"source": "grid:/health", "state": "OK", "data": {
                "ok": True, "service": "Grid", "runtime_state": "RUNNING"}})
            status = client.get("/api/grid/status")[1]["data"]
            self.assertEqual(status["nodes"]["n1"], {"node_id": "n1", "cpu_pct": 3.5})
            self.assertEqual(status["assignments"], {"n1": ["BTCUSDT"]})
            life = client.get("/api/grid/lifecycle")[1]["data"]
            self.assertEqual((life["phase"], life["capabilities"]["paper"]),
                             ("INFRASTRUCTURE", False))
            update = client.get("/api/grid/update/status")[1]["data"]
            self.assertEqual((update["state"], update["running"]), ("healthy", False))
            self.assertNotIn("unknown", update)
            jobs = client.get("/api/compute/jobs?limit=5")[1]["data"]
            self.assertEqual(jobs[0]["job_id"], "job-1")
            self.assertEqual(jobs[0]["request"]["symbols"], ["BTCUSDT"])
            self.assertEqual(client.get("/api/compute/jobs/job-1")[1]["data"]["attempts"], 1)
            result = client.get("/api/compute/jobs/job-1/result")[1]["data"]
            self.assertEqual(result["metrics"], {"net_pnl": "12.5", "sharpe": 1.25})
            self.assertEqual((result["trades"], result["trading_authorized"]), (7, False))
            status_code, body, _ = client.get("/api/compute/jobs/nope")
            self.assertEqual((status_code, body), (404, {"error": "not found"}))
        paths = [(m, p) for m, p, _, _ in grid.requests]
        self.assertIn(("GET", "/control/update/status"), paths)
        self.assertIn(("GET", "/compute/jobs/job-1/result"), paths)
        self.assertTrue(all(token == GRID_TOKEN for _, _, token, _ in grid.requests))

    def test_job_views_carry_grid_result_availability(self):
        grid = FakeGrid()
        cases = ((True, True), (False, False), ("yes", None), (1, None))
        with grid.serve(), terminan() as (client, _):
            for given, shown in cases:
                with self.subTest(given=given):
                    row = {**JOB, "result_available": given}
                    grid.overrides[("GET", "/compute/jobs/job-1")] = (200, row)
                    grid.overrides[("GET", "/compute/jobs")] = (200, {"jobs": [row]})
                    self.assertIs(client.get("/api/compute/jobs/job-1")[1]["data"]["result_available"], shown)
                    self.assertIs(client.get("/api/compute/jobs")[1]["data"][0]["result_available"], shown)
            grid.overrides[("GET", "/compute/jobs/job-1")] = (200, JOB)  # field absent
            self.assertIsNone(client.get("/api/compute/jobs/job-1")[1]["data"]["result_available"])

    def test_math_v1_nested_metrics_preserved_over_http(self):
        grid = FakeGrid()
        metrics = {"per_symbol": {"BTCUSDT": {
            "strategy_fingerprint": "c" * 64, "output_sha256": "d" * 64,
            "candles_processed": 1, "variants": {"base": {
                "trades": 1, "wins": 1, "losses": 0, "gross_pnl": "0.1234567890123456789",
                "fees": "0.0000000000000000001", "net_pnl": "0.1234567890123456788",
                "return_on_capital": "0.0001234567890123456788"}}}}}
        grid.overrides[("GET", "/compute/jobs/job-1/result")] = (
            200, {"result": {**RESULT, "metrics": metrics}})
        with grid.serve(), terminan() as (client, _):
            status, body, _ = client.get("/api/compute/jobs/job-1/result")
        self.assertEqual((status, body["state"]), (200, "OK"))
        self.assertEqual(body["data"]["metrics"], metrics)
        self.assertFalse(body["data"]["trading_authorized"])
        self.assertFalse(body["data"]["execution_authority"])

    def test_math_v1_nested_metrics_invalid_rejected_over_http(self):
        grid = FakeGrid()
        invalid = [
            {"per_symbol": []},
            {"per_symbol": {"BTCUSDT": {"strategy_fingerprint": "not-a-digest"}}},
            {"per_symbol": {"BTCUSDT": {"strategy_fingerprint": "c" * 64,
                "output_sha256": "d" * 64, "candles_processed": True}}},
            {"per_symbol": {"BTCUSDT": {"strategy_fingerprint": "c" * 64,
                "output_sha256": "d" * 64, "variants": {"base": {
                    "trades": 1, "wins": 0, "losses": 1, "gross_pnl": "1",
                    "fees": "0", "net_pnl": "NaN"}}}}},
        ]
        with grid.serve(), terminan() as (client, _):
            for metrics in invalid:
                with self.subTest(metrics=metrics):
                    grid.overrides[("GET", "/compute/jobs/job-1/result")] = (
                        200, {"result": {**RESULT, "metrics": metrics}})
                    status, body, _ = client.get("/api/compute/jobs/job-1/result")
                    self.assertEqual((status, body["state"], body["data"]),
                                     (200, "UNAVAILABLE", None))

    def test_not_configured_without_network(self):
        with mock.patch.dict(os.environ, {"TERMINAN_GRID_URL": ""}), \
                mock.patch("terminan.data.http.client.HTTPConnection") as conn:
            for view in (system.health, system.grid_status, system.lifecycle,
                         system.update_status, system.jobs):
                self.assertEqual(view()["state"], "NOT_CONFIGURED")
        conn.assert_not_called()

    def test_contract_violations_are_unavailable_without_details(self):
        bad = {
            ("GET", "/health"): (200, {"ok": "yes"}),
            ("GET", "/status"): (200, {"nodes": [], "assignments": {}, "instrument_count": 1}),
            ("GET", "/lifecycle"): (200, ["not", "object"]),
            ("GET", "/control/update/status"): (500, {"detail": GRID_TOKEN}),
            ("GET", "/compute/jobs"): (200, {"jobs": [{"job_id": "../x", "status": "Q"}]}),
            ("GET", "/compute/jobs/job-1"): (200, {**JOB, "job_id": "job-2"}),
            ("GET", "/compute/jobs/job-1/result"): (
                200, {**RESULT, "trading_authorized": True}),
        }
        grid = FakeGrid()
        grid.overrides.update(bad)
        with grid.serve(), terminan() as (client, _):
            for route in ("/api/grid/health", "/api/grid/status", "/api/grid/lifecycle",
                          "/api/grid/update/status", "/api/compute/jobs",
                          "/api/compute/jobs/job-1", "/api/compute/jobs/job-1/result"):
                status_code, body, text = client.get(route)
                self.assertEqual((status_code, body["state"], body["data"]),
                                 (200, "UNAVAILABLE", None), route)
                self.assertNotIn(GRID_TOKEN.encode(), text)

    def test_oversize_and_non_json_are_unavailable(self):
        grid = FakeGrid()
        grid.overrides[("GET", "/health")] = (200, b"{" + b" " * system.VIEW_MAX_BYTES + b"}")
        grid.overrides[("GET", "/lifecycle")] = (200, b"NaN")
        with grid.serve():
            self.assertEqual(system.health()["state"], "UNAVAILABLE")
            self.assertEqual(system.lifecycle()["state"], "UNAVAILABLE")

    def test_invalid_ids_and_limits_are_400(self):
        with FakeGrid().serve(), terminan() as (client, _):
            for route in ("/api/compute/jobs?limit=abc", "/api/compute/jobs/%2e%2e",
                          "/api/compute/jobs/a%20b/result"):
                self.assertEqual(client.get(route)[0], 400, route)

    def test_non_loopback_host_is_refused_on_reads(self):
        with FakeGrid().serve(), terminan() as (client, _):
            status_code, body, _ = client.request("GET", "/api/grid/health",
                                                  headers={"Host": "evil.example:8765"})
        self.assertEqual((status_code, body), (403, {"error": "HOST_NOT_LOOPBACK"}))

    def test_status_reports_control_state(self):
        with FakeGrid().serve():
            with terminan() as (client, _):
                body = client.get("/api/status")[1]
                self.assertEqual((body["mode"], body["control_enabled"]), ("CONTROL_ENABLED", True))
                self.assertEqual(set(body["control_actions"]), set(control.ACTIONS))
                self.assertNotIn(OPERATOR, json.dumps(body))
            with terminan(control_token="") as (client, _):
                body = client.get("/api/status")[1]
                self.assertEqual((body["mode"], body["control_enabled"], body["control_actions"]),
                                 ("READ_ONLY", False, []))
            with terminan(control_token="short") as (client, _):
                body = client.get("/api/status")[1]
                self.assertEqual((body["control_enabled"], body["control_state"]),
                                 (False, "TOKEN_TOO_SHORT"))


class ControlTests(unittest.TestCase):
    def posts(self, grid):
        return [(p, b) for m, p, _, b in grid.requests if m == "POST"]

    def test_disabled_by_default(self):
        grid = FakeGrid()
        for token in ("", "too-short"):
            with grid.serve(), terminan(control_token=token) as (client, audit):
                status_code, body, _ = client.control("/api/control/nodes/n1/pause")
                self.assertEqual((status_code, body), (403, {"error": "CONTROL_DISABLED"}))
                self.assertEqual(audit_lines(audit), [])
        self.assertEqual(self.posts(grid), [])

    def test_fleet_pause_and_resume_reach_grid_and_are_audited(self):
        grid = FakeGrid()
        with grid.serve(), terminan() as (client, audit):
            self.assertEqual(client.control("/api/control/fleet/pause")[:2],
                             (200, {"action": "pause", "fleet_state": "STOPPING"}))
            self.assertEqual(client.control("/api/control/fleet/resume")[:2],
                             (200, {"action": "resume", "fleet_state": "RESUMING"}))
            self.assertEqual(client.control("/api/control/fleet/pause", {"x": 1})[:2],
                             (400, {"error": "UNEXPECTED_FIELDS"}))
            self.assertEqual(client.control("/api/control/fleet/delete")[0], 404)
            self.assertEqual(client.control(
                "/api/control/fleet/pause", **{"X-Terminan-Operator-Token": "wrong"})[0], 401)
            events = [(x.get("action"), x["event"]) for x in audit_lines(audit)]
        self.assertEqual(self.posts(grid), [("/fleet/pause", {"by": "terminan"}),
                                            ("/fleet/resume", {"by": "terminan"})])
        self.assertIn(("fleet.pause", "ACCEPTED"), events)
        self.assertIn(("fleet.resume", "ACCEPTED"), events)

    def test_without_grid_operator_token_actions_are_refused_locally(self):
        # Audit T-2: no read-token POST to Grid (401 -> "Grid unavailable"), but a
        # clear 403 OPERATOR_TOKEN_NOT_CONFIGURED; nothing reaches Grid.
        grid = FakeGrid()
        with grid.serve(), mock.patch.dict(os.environ, {"TERMINAN_GRID_OPERATOR_TOKEN": ""}), \
                terminan() as (client, audit):
            status_code, body, _ = client.control("/api/control/fleet/pause")
            events = [(x.get("event"), x.get("reason")) for x in audit_lines(audit)]
        self.assertEqual((status_code, body), (403, {"error": "OPERATOR_TOKEN_NOT_CONFIGURED"}))
        self.assertEqual([r for r in grid.requests if r[0] == "POST"], [])
        self.assertIn(("REFUSED", "OPERATOR_TOKEN_NOT_CONFIGURED"), events)

    def test_control_posts_use_grid_operator_token_and_reads_the_read_token(self):
        # Audit H1: TERMINAN_GRID_TOKEN is Grid's read-only token; only the
        # operator buttons carry Grid's operator token.
        grid = FakeGrid()
        grid_operator = "fake-grid-operator-token-0123456789"
        with grid.serve(), mock.patch.dict(os.environ, {"TERMINAN_GRID_OPERATOR_TOKEN": grid_operator}), \
                terminan() as (client, _):
            self.assertEqual(client.control("/api/control/fleet/pause")[0], 200)
            self.assertEqual(client.control("/api/control/nodes/n1/resume")[0], 200)
            self.assertEqual(client.get("/api/grid/status")[0], 200)
        posts = {t for m, _, t, _ in grid.requests if m == "POST"}
        gets = {t for m, _, t, _ in grid.requests if m == "GET"}
        self.assertEqual(posts, {grid_operator})
        self.assertEqual(gets, {GRID_TOKEN})

    def test_fleet_answer_with_unknown_state_is_not_passed_on(self):
        grid = FakeGrid()
        grid.overrides[("POST", "/fleet/pause")] = (200, {"state": "<b>x</b>"})
        with grid.serve(), terminan() as (client, _):
            self.assertEqual(client.control("/api/control/fleet/pause")[:2],
                             (503, {"error": "Grid unavailable"}))

    def test_node_actions_forward_allowlisted_command_and_audit(self):
        grid = FakeGrid()
        with grid.serve(), terminan() as (client, audit):
            for action in ("pause", "resume"):
                status_code, body, text = client.control(f"/api/control/nodes/n1/{action}")
                self.assertEqual((status_code, body), (200, {
                    "node_id": "n1", "action": action, "command_id": "c-9", "status": "queued"}))
                self.assertNotIn(GRID_TOKEN.encode(), text)
            status_code, body, _ = client.control("/api/control/nodes/n1/restart",
                                                  {"confirm": "restart"})
            self.assertEqual((status_code, body["action"]), (200, "restart"))
            lines = audit_lines(audit)
        self.assertEqual(self.posts(grid), [("/nodes/n1/commands", {"action": a})
                                            for a in ("pause", "resume", "restart")])
        self.assertTrue(all(t == GRID_OPERATOR_TOKEN for m, _, t, _ in grid.requests if m == "POST"))
        self.assertEqual([(x["event"], x["action"]) for x in lines], [
            ("REQUESTED", "node.pause"), ("ACCEPTED", "node.pause"),
            ("REQUESTED", "node.resume"), ("ACCEPTED", "node.resume"),
            ("REQUESTED", "node.restart"), ("ACCEPTED", "node.restart")])
        raw = json.dumps(lines)
        self.assertNotIn(OPERATOR, raw)
        self.assertNotIn(GRID_TOKEN, raw)

    def test_restart_requires_confirmation(self):
        grid = FakeGrid()
        with grid.serve(), terminan() as (client, audit):
            status_code, body, _ = client.control("/api/control/nodes/n1/restart")
            self.assertEqual((status_code, body), (400, {"error": "RESTART_CONFIRMATION_REQUIRED"}))
            self.assertEqual(audit_lines(audit)[-1]["event"], "REFUSED")
        self.assertEqual(self.posts(grid), [])

    def test_action_allowlist(self):
        grid = FakeGrid()
        with grid.serve(), terminan() as (client, _):
            for route in ("/api/control/nodes/n1/stop", "/api/control/nodes/n1/uninstall",
                          "/api/control/nodes/n1/update", "/api/control/nodes/../x/pause",
                          "/api/control/lifecycle/phase/LIVE_LEARNING",
                          "/api/control/jobs/job-1/retry", "/api/control"):
                status_code, body, _ = client.control(route)
                self.assertEqual((status_code, body), (404, {"error": "UNKNOWN_CONTROL_ACTION"}),
                                 route)
            self.assertEqual(client.control("/api/control/nodes/n1/pause?x=1")[0], 404)
        self.assertEqual(self.posts(grid), [])

    def test_operator_token_required(self):
        grid = FakeGrid()
        with grid.serve(), terminan() as (client, audit):
            for token in (None, "", "wrong-token-0123456789", OPERATOR + "x"):
                status_code, body, _ = client.control(
                    "/api/control/nodes/n1/pause", **{"X-Terminan-Operator-Token": token})
                self.assertEqual((status_code, body), (401, {"error": "OPERATOR_TOKEN_INVALID"}))
            lines = audit_lines(audit)
        self.assertEqual(self.posts(grid), [])
        self.assertEqual({x["reason"] for x in lines}, {"OPERATOR_TOKEN_INVALID"})
        self.assertNotIn("wrong-token", json.dumps(lines))

    def test_csrf_refusals(self):
        grid = FakeGrid()
        with grid.serve(), terminan() as (client, audit):
            cases = [
                ({"Origin": None}, "ORIGIN_MISMATCH"),
                ({"Origin": "http://evil.example"}, "ORIGIN_MISMATCH"),
                ({"Origin": "null"}, "ORIGIN_MISMATCH"),
                ({"X-Terminan-Control": None}, "CSRF_HEADER_REQUIRED"),
                ({"Sec-Fetch-Site": "cross-site"}, "CROSS_SITE_REQUEST"),
                ({"Host": "evil.example:8765", "Origin": "http://evil.example:8765"},
                 "HOST_NOT_LOOPBACK"),
            ]
            for override, code in cases:
                status_code, body, _ = client.control("/api/control/nodes/n1/pause", **override)
                self.assertEqual((status_code, body), (403, {"error": code}), override)
            self.assertEqual(client.control("/api/control/nodes/n1/pause",
                                            **{"Content-Type": "text/plain"})[1],
                             {"error": "JSON_REQUIRED"})
            big = {"pad": "x" * control.MAX_BODY_BYTES}
            self.assertEqual(client.control("/api/control/jobs", big)[0:2],
                             (413, {"error": "BODY_SIZE"}))
            # Provenance refusals are not audited (a foreign page cannot grow the log).
            self.assertEqual({x["reason"] for x in audit_lines(audit)},
                             {"JSON_REQUIRED", "BODY_SIZE"})
        self.assertEqual(self.posts(grid), [])

    def test_job_submit_and_cancel(self):
        grid = FakeGrid()
        with grid.serve(), terminan() as (client, audit):
            status_code, body, _ = client.control("/api/control/jobs", JOB_REQUEST)
            self.assertEqual((status_code, body), (200, {"job_id": "job-2", "status": "queued"}))
            status_code, body, _ = client.control("/api/control/jobs/job-1/cancel")
            self.assertEqual((status_code, body), (200, {"job_id": "job-1", "status": "cancelled"}))
            lines = audit_lines(audit)
        self.assertEqual(self.posts(grid), [("/compute/jobs", JOB_REQUEST),
                                            ("/compute/jobs/job-1/cancel", {})])
        submit = [x for x in lines if x["action"] == "job.submit"]
        self.assertEqual(len({x["request_sha256"] for x in submit}), 1)
        self.assertNotIn("parameters", json.dumps(lines))

    def test_job_request_validation(self):
        bad = [
            {**JOB_REQUEST, "job_id": "x"},
            {**JOB_REQUEST, "schema": "other"},
            {**JOB_REQUEST, "symbols": ["btc usdt"]},
            {**JOB_REQUEST, "symbols": []},
            {**JOB_REQUEST, "start_ms": 5, "end_ms": 5},
            {**JOB_REQUEST, "timeframe": "2m"},
            {**JOB_REQUEST, "initial_capital": 100},
            {**JOB_REQUEST, "initial_capital": "-1"},
            {**JOB_REQUEST, "strategy": {"id": "s"}},
            {**JOB_REQUEST, "extra": True},
        ]
        grid = FakeGrid()
        with grid.serve(), terminan() as (client, _):
            for request in bad:
                status_code, body, _ = client.control("/api/control/jobs", request)
                self.assertEqual(status_code, 400, request)
                self.assertTrue(body["error"].startswith("JOB_REQUEST_"), body)
            raw = b'{"schema":"a","schema":"b"}'
            headers = {"Origin": "http://" + client.host, "Content-Type": "application/json",
                       "X-Terminan-Control": "1", "X-Terminan-Operator-Token": OPERATOR}
            self.assertEqual(client.request("POST", "/api/control/jobs", raw=raw,
                                            headers=headers)[1], {"error": "INVALID_JSON"})
        self.assertEqual(self.posts(grid), [])

    def test_grid_refusal_and_outage(self):
        grid = FakeGrid()
        grid.overrides[("POST", "/compute/jobs/job-1/cancel")] = (409, {"detail": GRID_TOKEN})
        with grid.serve(), terminan() as (client, audit):
            status_code, body, text = client.control("/api/control/jobs/job-1/cancel")
            self.assertEqual((status_code, body), (409, {"error": "GRID_REFUSED"}))
            self.assertNotIn(GRID_TOKEN.encode(), text)
            self.assertEqual(audit_lines(audit)[-1]["event"], "GRID_REFUSED")
        with mock.patch.dict(os.environ, {"TERMINAN_GRID_URL": "http://127.0.0.1:9",
                                          "TERMINAN_GRID_OPERATOR_TOKEN": GRID_OPERATOR_TOKEN}), \
                terminan() as (client, audit):
            status_code, body, _ = client.control("/api/control/nodes/n1/pause")
            self.assertEqual((status_code, body), (503, {"error": "Grid unavailable"}))
            self.assertEqual([x["event"] for x in audit_lines(audit)],
                             ["REQUESTED", "GRID_UNAVAILABLE"])

    def test_no_audit_no_action(self):
        grid = FakeGrid()
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("x")
            with grid.serve(), terminan(state_dir=str(blocker / "sub")) as (client, _):
                status_code, body, _ = client.control("/api/control/nodes/n1/pause")
        self.assertEqual((status_code, body), (503, {"error": "AUDIT_LOG_UNAVAILABLE"}))
        self.assertEqual(self.posts(grid), [])

    def test_partial_audit_writes_are_completed(self):
        real_write = os.write

        def short_write(fd, data):
            return real_write(fd, bytes(data[:7]))

        with FakeGrid().serve(), terminan() as (client, audit):
            with mock.patch("terminan.control.os.write", side_effect=short_write):
                status_code, _, _ = client.control("/api/control/nodes/n1/pause")
            self.assertEqual(status_code, 200)
            self.assertEqual([x["event"] for x in audit_lines(audit)], ["REQUESTED", "ACCEPTED"])

    def test_zero_progress_audit_write_refuses_dispatch(self):
        grid = FakeGrid()
        with grid.serve(), terminan() as (client, audit):
            with mock.patch("terminan.control.os.write", return_value=0):
                status_code, body, _ = client.control("/api/control/nodes/n1/pause")
        self.assertEqual((status_code, body), (503, {"error": "AUDIT_LOG_UNAVAILABLE"}))
        self.assertEqual(self.posts(grid), [])

    def test_audit_log_is_append_only_jsonl(self):
        with FakeGrid().serve(), terminan() as (client, audit):
            client.control("/api/control/nodes/n1/pause")
            first = audit.read_bytes()
            client.control("/api/control/nodes/n1/resume")
            self.assertTrue(audit.read_bytes().startswith(first))
            if os.name == "posix":
                self.assertEqual(audit.stat().st_mode & 0o077, 0)


class MetaLevelsViewTests(unittest.TestCase):
    def test_hidden_when_not_configured(self):
        with mock.patch.dict(os.environ, {"TERMINAN_META_LEVELS_ARCHIVE": ""}):
            self.assertEqual(system.meta_levels("BTCUSDT")["state"], "NOT_CONFIGURED")

    def test_missing_archive_is_unavailable_and_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "levels.sqlite3"
            with mock.patch.dict(os.environ, {"TERMINAN_META_LEVELS_ARCHIVE": str(path),
                                              "TERMINAN_META_LEVELS_SOURCE_ID": "s",
                                              "TERMINAN_META_LEVELS_CONNECTION_ID": "1"}):
                view = system.meta_levels("BTCUSDT")
            self.assertEqual((view["state"], view["data"]), ("UNAVAILABLE", None))
            self.assertFalse(path.exists())
            self.assertNotIn(tmp, json.dumps(view))

    def test_reads_imported_ownership(self):
        fake = mock.Mock()
        fake.return_value.level_ownership.return_value = {"sig-b": 2, "sig-a": 1}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "levels.sqlite3"
            path.write_bytes(b"")
            env = {"TERMINAN_META_LEVELS_ARCHIVE": str(path),
                   "TERMINAN_META_LEVELS_SOURCE_ID": "meta-1",
                   "TERMINAN_META_LEVELS_CONNECTION_ID": "7"}
            with mock.patch.dict(os.environ, env), \
                    mock.patch("terminan.meta_levels_import.MetaLevelArchive", fake):
                view = system.meta_levels("BTCUSDT")
        fake.return_value.level_ownership.assert_called_once_with("meta-1", 7, "BTCUSDT")
        self.assertEqual(view["state"], "OK")
        self.assertEqual(view["authority"], "ARCHIVE_READ_ONLY")
        self.assertEqual(view["data"]["levels"], [{"signature": "sig-a", "metascalp_id": 1},
                                                  {"signature": "sig-b", "metascalp_id": 2}])

    def test_real_archive_through_http_route(self):
        from terminan import meta_levels_import as mli
        try:
            from test_meta_levels_import import SIG_A, SIG_B, write_bundle
        except ImportError:
            from tests.test_meta_levels_import import SIG_A, SIG_B, write_bundle
        with tempfile.TemporaryDirectory() as tmp:
            write_bundle(Path(tmp) / "bundle")
            store = Path(tmp) / "levels.sqlite3"
            mli.MetaLevelArchive(store).import_bundle(Path(tmp) / "bundle")
            env = {"TERMINAN_META_LEVELS_ARCHIVE": str(store),
                   "TERMINAN_META_LEVELS_SOURCE_ID": "meta-ls5-2026-12",
                   "TERMINAN_META_LEVELS_CONNECTION_ID": "1", "TERMINAN_GRID_URL": ""}
            with mock.patch.dict(os.environ, env), terminan() as (client, _):
                status_code, body, _ = client.get("/api/levels/meta?symbol=BTCUSDT")
                bad_symbol = client.get("/api/levels/meta?symbol=bad%20symbol")[0]
        self.assertEqual((status_code, body["state"]), (200, "OK"))
        self.assertEqual({(x["signature"], x["metascalp_id"]) for x in body["data"]["levels"]},
                         {(SIG_A, 9001), (SIG_B, 9002)})
        self.assertEqual(bad_symbol, 400)


if __name__ == "__main__":
    unittest.main()
