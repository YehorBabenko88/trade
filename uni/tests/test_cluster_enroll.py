"""scripts/cluster.py, audit H1: per-node Grid credentials instead of a fleet token.

All tokens here are obvious fakes.
"""
import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("cluster_tool_enroll", ROOT / "scripts" / "cluster.py")
cluster = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cluster)

ISSUED = "fake-issued-node-credential-" + "i" * 40


class EnrollStageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.inv = {"repo": "C:/trade", "coordinator": "pc1", "coordinator_port": 19001,
                    "terminan_port": 19002, "math_service_port": 19003,
                    "hosts": [{"name": "pc1", "ssh": "u@pc1", "roles": ["control"]},
                              {"name": "pc2", "ssh": "u@pc2", "roles": ["worker", "archive"]},
                              {"name": "pc3", "ssh": "u@pc3", "roles": ["worker", "terminan"]}]}
        path = self.tmp / "cluster.json"
        path.write_text(json.dumps(self.inv))
        self.args = type("Args", (), {"inventory": str(path), "dry_run": False, "hosts": None, "timeout": 12})()
        cluster.load_secrets(self.args, create=True)

    def run_enroll(self, answers):
        calls, written, out = [], {}, io.StringIO()

        def coordinator_call(_inv, _args, method, path, body=None):
            calls.append((method, path, body))
            return answers[path]

        def run_python(_args, _inv, host, script, params, _timeout):
            self.assertIs(script, cluster.CONFIG_SCRIPT)
            written[host["name"]] = params["files"]
            return 0, json.dumps({"ok": True, "files": list(params["files"])})

        with mock.patch.object(cluster, "coordinator_call", side_effect=coordinator_call), \
                mock.patch.object(cluster, "run_python", side_effect=run_python):
            code = cluster.stage_enroll(self.inv, self.args, out)
        return code, calls, written, out.getvalue()

    def test_enroll_writes_each_worker_only_its_own_credential(self):
        other = ISSUED.replace("i", "j")
        code, calls, written, out = self.run_enroll({
            "/nodes/pc2/credential": {"ok": True, "status": 200,
                                      "body": {"node_id": "pc2", "rotated": True, "credential": ISSUED}},
            "/nodes/pc3/credential": {"ok": True, "status": 200,
                                      "body": {"node_id": "pc3", "rotated": True, "credential": other}},
        })
        self.assertEqual(code, 0, out)
        # Only worker PCs are enrolled; the control-only PC is not.
        self.assertEqual([c[1] for c in calls], ["/nodes/pc2/credential", "/nodes/pc3/credential"])
        self.assertEqual(set(written), {"pc2", "pc3"})
        pc2 = written["pc2"]["C:/trade/grid/.env"]
        pc3 = written["pc3"]["C:/trade/grid/.env"]
        self.assertIn(f"NODE_CREDENTIAL={ISSUED}\n", pc2)
        self.assertNotIn(other, pc2)
        self.assertIn(f"NODE_CREDENTIAL={other}\n", pc3)
        self.assertNotIn(ISSUED, pc3)
        sec = cluster.load_secrets(self.args)
        for content in (pc2, pc3):
            self.assertNotIn("GRID_SHARED_TOKEN", content)
            self.assertNotIn(sec["grid_token"], content)
        self.assertEqual(sec["node_credentials"], {"pc2": ISSUED, "pc3": other})
        self.assertNotIn(ISSUED, out)                          # never printed

        # A second run sends the known credential and keeps it (no rotation).
        code, calls, written, out = self.run_enroll({
            "/nodes/pc2/credential": {"ok": True, "status": 200, "body": {"node_id": "pc2", "rotated": False}},
            "/nodes/pc3/credential": {"ok": True, "status": 200, "body": {"node_id": "pc3", "rotated": False}},
        })
        self.assertEqual(code, 0, out)
        self.assertEqual(calls[0], ("POST", "/nodes/pc2/credential", {"current": ISSUED}))
        self.assertIn(f"NODE_CREDENTIAL={ISSUED}\n", written["pc2"]["C:/trade/grid/.env"])
        self.assertEqual(cluster.load_secrets(self.args)["node_credentials"]["pc2"], ISSUED)

    def test_refused_enrollment_fails_and_writes_nothing(self):
        code, _, written, out = self.run_enroll({
            "/nodes/pc2/credential": {"ok": False, "error": "HTTP Error 401: Unauthorized"},
            "/nodes/pc3/credential": {"ok": True, "status": 200,
                                      "body": {"node_id": "pc3", "rotated": True, "credential": "short"}},
        })
        self.assertEqual(code, 1)
        self.assertEqual(written, {})
        self.assertIn("pc2          FAIL  coordinator refused enrollment", out)
        self.assertIn("pc3          FAIL  coordinator answered without a valid credential", out)
        self.assertNotIn("node_credentials", cluster.load_secrets(self.args))

    def test_old_secrets_file_gains_scoped_grid_tokens(self):
        path = cluster.secrets_path(self.args)
        old = {k: v for k, v in json.loads(path.read_text()).items()
               if k not in ("grid_read_token", "grid_operator_token")}
        path.write_text(json.dumps(old))
        upgraded = cluster.load_secrets(self.args)
        self.assertEqual({k: upgraded[k] for k in old}, old)
        self.assertNotEqual(upgraded["grid_read_token"], upgraded["grid_operator_token"])
        self.assertNotEqual(upgraded["grid_read_token"], upgraded["grid_token"])

    def test_invalid_saved_node_credentials_are_refused(self):
        path = cluster.secrets_path(self.args)
        data = json.loads(path.read_text())
        data["node_credentials"] = {"pc2": "bad value"}
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(cluster.InventoryError, "node_credentials"):
            cluster.load_secrets(self.args)


class NetworkProbeTests(unittest.TestCase):
    def test_worker_probe_uses_its_node_credential(self):
        seen = []

        class Fixture(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("X-Grid-Token"), self.headers.get("X-Node-Credential")))
                if self.path == "/health":
                    status, payload = 200, {"service": "Bybit Cluster Grid Coordinator"}
                elif self.path == "/nodes/pc2/acceptance" and self.headers.get("X-Node-Credential") == ISSUED:
                    status, payload = 200, {"accepted": False, "reason": "heartbeat_not_seen"}
                else:
                    status, payload = 403, {}
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                envfile = pathlib.Path(temp) / ".env"

                def probe(content, needs_credential=True):
                    envfile.write_text(content)
                    script = cluster.with_params(cluster.NETWORK_PROBE, {
                        "address": "127.0.0.1", "port": server.server_port, "envfile": str(envfile),
                        "terminan_envfile": "", "needs_credential": needs_credential})
                    done = subprocess.run([sys.executable, "-"], input=script, capture_output=True,
                                          text=True, check=True, timeout=12)
                    return json.loads(done.stdout)

                self.assertEqual(probe(f"NODE_ID=pc2\nNODE_CREDENTIAL={ISSUED}\n"),
                                 {"ok": True, "state": "node credential accepted"})
                self.assertEqual(probe("NODE_ID=pc2\nNODE_CREDENTIAL=wrong\n")["layer"], "authentication")
                self.assertEqual(probe("NODE_ID=pc2\n")["layer"], "configuration")
                self.assertEqual(probe("NODE_ID=pc9\n", needs_credential=False),
                                 {"ok": True, "state": "reachable"})
        finally:
            server.shutdown()
            thread.join(5)
            server.server_close()
        self.assertTrue(all(token is None for _, token, _ in seen))   # no admin token from workers


if __name__ == "__main__":
    unittest.main()
