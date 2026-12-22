"""Regression tests at Terminan's actual loopback HTTP request boundary."""
import http.client
import json
import os
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from terminan import control
from terminan.server import Handler


def setUpModule():
    # Math is reached only via the real Math service (see math_service_peer).
    import math_service_peer
    math_service_peer.ensure()



TOKEN = "test-only-operator-token"
BAD = (
    b'{"a":1,"a":2}',
    b'{"nested":{"a":1,"a":2}}',
    b'{"a":NaN}',
    b'{"a":Infinity}',
    b'{"a":-Infinity}',
    b'{"a":1e9999}',
    b'{"a":' + b'[' * 129 + b'0' + b']' * 129 + b'}',
    b'{"a":' + b'[' * 1500 + b'0' + b']' * 1500 + b'}',
    b'{"a":"\xff"}',
)
GOOD = b'{"price":"1.00000000000000001"}'


class QuietHandler(Handler):
    def log_message(self, *_):
        pass


class HttpIngressTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.thread.join(3)
        self.server.server_close()

    def post(self, path, raw):
        port = self.server.server_address[1]
        host = f"127.0.0.1:{port}"
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("POST", path, body=raw, headers={
                "Host": host, "Origin": "http://" + host,
                "Content-Type": "application/json",
                "X-Terminan-Control": "1",
                "X-Terminan-Operator-Token": TOKEN,
            })
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_control_bad_json_never_dispatches(self):
        with patch.dict(os.environ, {"TERMINAN_CONTROL_TOKEN": TOKEN}), \
                patch.object(control, "audit") as audit, \
                patch.object(control, "_forward", return_value={"ok": True}) as forward:
            for raw in BAD:
                with self.subTest(raw=raw):
                    self.assertEqual(self.post("/api/control/nodes/n1/pause", raw),
                                     (400, {"error": "INVALID_JSON"}))
                    forward.assert_not_called()
            self.assertEqual(self.post("/api/control/nodes/n1/pause", b"[]"),
                             (400, {"error": "JSON_OBJECT_REQUIRED"}))
            forward.assert_not_called()
            self.assertTrue(all(call.args[0]["event"] == "REFUSED"
                                for call in audit.call_args_list))
            self.assertEqual(self.post("/api/control/nodes/n1/pause", b"{}"),
                             (200, {"ok": True}))
            forward.assert_called_once_with("node.pause", "n1", {})

    def test_replay_bad_json_never_enters_replay(self):
        with patch("terminan.paper.replay_paper", return_value={"ok": True}) as replay:
            for raw in (*BAD, b"[]", b"null"):
                with self.subTest(raw=raw):
                    self.assertEqual(self.post("/api/paper/replay", raw),
                                     (400, {"error": "INVALID_OFFLINE_REPLAY"}))
                    replay.assert_not_called()
            self.assertEqual(self.post("/api/paper/replay", GOOD),
                             (200, {"ok": True}))
            replay.assert_called_once_with({"price": "1.00000000000000001"})


if __name__ == "__main__":
    unittest.main()
