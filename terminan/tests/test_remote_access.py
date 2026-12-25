"""Terminan from other PCs of the network (token) and the cluster diagnostics view."""
import http.client
import json
import os
import sys
import threading
import unittest
from contextlib import closing, contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_data import FakeGrid  # noqa: E402

from terminan import access, server  # noqa: E402

TOKEN = "t" * 30
GB = 1024 ** 3
SUMMARY = {"runtime_state": "STOPPED", 
    "nodes": [{"node_id": "pc-1", "hostname": "pc-1", "online": True, "cpu_count": 16, "cpu_pct": 20.0,
               "ram_total": 64 * GB, "ram_available": 40 * GB, "ram_pct": 37.5, "disk_free": 500 * GB,
               "assigned_symbols": 3, "capacity_share": 0.7, "math_ready": True, "node_role": "CONTROL",
               "node_credential": "must-not-pass"},
              {"node_id": "pc-2", "hostname": "pc-2", "online": False, "cpu_count": 4, "cpu_pct": None,
               "assigned_symbols": 0, "capacity_share": 0.0}],
    "nodes_total": 2, "nodes_online": 1, "cpu_count": 16, "cpu_pct": 20.0,
    "ram_total_bytes": 64 * GB, "ram_used_bytes": 24 * GB, "ram_pct": 37.5,
    "disk_total_bytes": 1000 * GB, "disk_free_bytes": 500 * GB, "local_data_bytes": 1,
    "assigned_symbols": 3, "instrument_count": 600,
    "queues": {"database_bytes": 123456, "compute_jobs": {"running": 2, "queued": 5},
               "archive_days": {"done": 10}, "ohlcv_backfill": None, "compute_by_node": {"pc-1": 2},
               "orderbook_progress": [{"symbol": "BTCUSDT", "planned": 4, "saved": 1,
                                       "running": 1, "unavailable": 1, "failed": 0, "zip_bytes": GB}]},
}


class ClusterGrid(FakeGrid):
    def body(self, path, query):
        if path == "/cluster/summary":
            return SUMMARY
        return super().body(path, query)


@contextmanager
def terminan(env):
    with mock.patch.dict(os.environ, env), mock.patch.object(server.Handler, "log_message"), \
            ThreadingHTTPServer(("127.0.0.1", 0), server.Handler) as srv:
        worker = threading.Thread(target=srv.serve_forever)
        worker.start()
        try:
            def call(method, route, host=None, headers=None, body=None):
                with closing(http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)) as c:
                    h = {"Host": host or f"127.0.0.1:{srv.server_port}", **(headers or {})}
                    c.request(method, route, body=body, headers=h)
                    with c.getresponse() as r:
                        return r.status, dict(r.getheaders()), r.read()
            yield call
        finally:
            srv.shutdown()
            worker.join()


class RemoteAccessTests(unittest.TestCase):
    REMOTE = "trade-pc:8765"

    def test_without_token_remote_binding_is_refused(self):
        with mock.patch.dict(os.environ, {"TERMINAN_HOST": "0.0.0.0", "TERMINAN_ACCESS_TOKEN": "short"}), \
                mock.patch.object(server, "ThreadingHTTPServer", side_effect=AssertionError("bound")):
            with self.assertRaises(SystemExit):
                server.run()

    def test_with_token_remote_binding_is_allowed(self):
        with mock.patch.dict(os.environ, {"TERMINAN_HOST": "0.0.0.0", "TERMINAN_ACCESS_TOKEN": TOKEN,
                                          "TERMINAN_PORT": "18765"}), \
                mock.patch.object(server, "ThreadingHTTPServer") as srv:
            srv.return_value.serve_forever.return_value = None
            server.run()
        self.assertEqual(srv.call_args[0][0], ("0.0.0.0", 18765))

    def test_other_pc_needs_the_token(self):
        with terminan({"TERMINAN_ACCESS_TOKEN": TOKEN}) as call:
            status, headers, _ = call("GET", "/", host=self.REMOTE)
            self.assertEqual((status, headers["Location"]), (303, "/login"))
            self.assertEqual(call("GET", "/api/status", host=self.REMOTE)[0], 401)
            self.assertEqual(call("GET", "/login", host=self.REMOTE)[0], 200)
            wrong = call("POST", "/login", host=self.REMOTE, body=b"token=nope",
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(wrong[0], 401)
            status, headers, _ = call("POST", "/login", host=self.REMOTE, body=f"token={TOKEN}".encode(),
                                      headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(status, 303)
            cookie = headers["Set-Cookie"].split(";", 1)[0]
            self.assertIn("HttpOnly", headers["Set-Cookie"])
            self.assertIn("SameSite=Strict", headers["Set-Cookie"])
            self.assertNotIn(TOKEN, headers["Set-Cookie"])
            self.assertEqual(call("GET", "/", host=self.REMOTE, headers={"Cookie": cookie})[0], 200)
            self.assertEqual(call("GET", "/api/status", host=self.REMOTE, headers={"Cookie": cookie})[0], 200)
            bearer = {"Authorization": "Bearer " + TOKEN}
            self.assertEqual(call("GET", "/api/status", host=self.REMOTE, headers=bearer)[0], 200)
            self.assertEqual(call("GET", "/api/status", host=self.REMOTE,
                                  headers={"Cookie": access.COOKIE + "=forged"})[0], 401)

    def test_control_stays_on_the_terminan_pc(self):
        with terminan({"TERMINAN_ACCESS_TOKEN": TOKEN}) as call:
            status, _, body = call("POST", "/api/control/jobs", host=self.REMOTE,
                                   headers={"Authorization": "Bearer " + TOKEN}, body=b"{}")
            self.assertEqual((status, json.loads(body)), (403, {"error": "CONTROL_LOCAL_ONLY"}))

    def test_local_use_needs_no_token(self):
        with terminan({"TERMINAN_ACCESS_TOKEN": TOKEN}) as call:
            self.assertEqual(call("GET", "/api/status")[0], 200)
        with terminan({"TERMINAN_ACCESS_TOKEN": ""}) as call:
            self.assertEqual(call("GET", "/login")[0], 404)


class ClusterViewTests(unittest.TestCase):
    def test_monitor_shows_the_whole_cluster(self):
        with ClusterGrid().serve(), terminan({}) as call:
            status, _, body = call("GET", "/api/monitor")
            cluster = json.loads(call("GET", "/api/cluster")[2])
        mon = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual((mon["source"], mon["online"], mon["total"]), ("grid:/cluster/summary", 1, 2))
        self.assertEqual(mon["totals"]["cpu_count"], 16)
        self.assertEqual(mon["database_sizes"], {"state": "OK", "database_bytes": 123456})
        self.assertEqual(mon["queues"]["compute_jobs"], {"running": 2, "queued": 5})
        self.assertEqual(mon["queues"]["orderbook_progress"], SUMMARY["queues"]["orderbook_progress"])
        self.assertIsNone(mon["queues"]["trade_archive_progress"])
        self.assertEqual(mon["nodes"][0]["capacity_share"], 0.7)
        self.assertEqual(mon["runtime_state"], "STOPPED")
        self.assertEqual(cluster["state"], "OK")
        self.assertNotIn("node_credential", cluster["data"]["nodes"][0])

    def test_older_grid_without_summary_falls_back_to_node_list(self):
        with FakeGrid().serve(), terminan({}) as call:
            mon = json.loads(call("GET", "/api/monitor")[2])
        self.assertEqual((mon["source"], mon["total"]), ("grid./market/v1/nodes", 1))


if __name__ == "__main__":
    unittest.main()


class TokenFileTests(unittest.TestCase):
    def test_token_file_is_used_when_the_variable_is_absent(self):
        import tempfile
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".terminan"))
            with open(os.path.join(home, ".terminan", "access-token"), "w", encoding="utf-8") as f:
                f.write(TOKEN + "\n")
            clean = {k: v for k, v in os.environ.items() if k != "TERMINAN_ACCESS_TOKEN"}
            with mock.patch.dict(os.environ, {**clean, "HOME": home, "USERPROFILE": home}, clear=True):
                self.assertEqual(access.token(), TOKEN)
            with mock.patch.dict(os.environ, {**clean, "HOME": home, "USERPROFILE": home,
                                              "TERMINAN_ACCESS_TOKEN": ""}, clear=True):
                self.assertIsNone(access.token())  # an explicit empty value turns it off
