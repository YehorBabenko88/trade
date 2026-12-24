"""503 MATH_BUSY from the Math service: retried with backoff, then surfaced as MATH_BUSY.

Math refuses a CPU-heavy call with 503 ``{"error":"REQUEST_REFUSED","reason":"MATH_BUSY"}``
when its heavy slots stay taken (math_service.HEAVY_WAIT_SECONDS). The refusal
happens before the handler runs, so the call is safe to repeat. It must never
be dropped silently, reported as "Math down", or trip the view breaker.
"""
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from terminan import data, math_client

BUSY = {"error": "REQUEST_REFUSED", "reason": "MATH_BUSY"}


class _Math(BaseHTTPRequestHandler):
    busy_left = 0
    calls = 0

    def log_message(self, *args):
        return

    def do_POST(self):
        type(self).calls += 1
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if type(self).busy_left > 0:
            type(self).busy_left -= 1
            status, body = 503, BUSY
        else:
            status, body = 200, {"schema": "ok", "execution_authority": False}
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class MathBusyTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Math)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env = mock.patch.dict(os.environ, {
            "TERMINAN_MATH_URL": f"http://127.0.0.1:{self.server.server_address[1]}",
            "TERMINAN_MATH_TOKEN": "x" * 40})
        self.env.start()
        self.sleep = mock.patch.object(math_client.time, "sleep")
        self.slept = self.sleep.start()
        _Math.calls = 0
        data._broken.clear()

    def tearDown(self):
        self.sleep.stop()
        self.env.stop()
        self.server.shutdown()
        self.server.server_close()
        data._broken.clear()

    def test_busy_then_free_is_retried_with_backoff(self):
        _Math.busy_left = 2
        self.assertEqual(math_client.compute({"x": 1})["schema"], "ok")
        self.assertEqual(_Math.calls, 3)
        self.assertEqual([c.args[0] for c in self.slept.call_args_list],
                         list(math_client.BUSY_BACKOFF_SECONDS))

    def test_still_busy_is_surfaced_as_math_busy_not_dropped(self):
        _Math.busy_left = 99
        with self.assertRaises(math_client.MathBusy):
            math_client.compute({"x": 1})
        self.assertEqual(_Math.calls, len(math_client.BUSY_BACKOFF_SECONDS) + 1)
        # MathBusy is a MathUnavailable: every existing handler still catches it.
        self.assertTrue(issubclass(math_client.MathBusy, math_client.MathUnavailable))

    def test_busy_does_not_trip_the_view_breaker(self):
        _Math.busy_left = 99
        with self.assertRaises(math_client.MathBusy):
            with data.guarded(5):
                math_client.compute({"x": 1})
        _Math.busy_left = 0
        with data.guarded(5):  # not short-circuited as "math recently unavailable"
            self.assertEqual(math_client.compute({"x": 1})["schema"], "ok")

    def test_no_retry_past_the_callers_deadline(self):
        _Math.busy_left = 99
        with self.assertRaises(math_client.MathBusy):
            with data.deadline(0.2):
                math_client.compute({"x": 1})
        self.assertEqual(_Math.calls, 1)
        self.slept.assert_not_called()

    def test_other_503_is_still_unavailable_without_retry(self):
        class Down(_Math):
            def do_POST(self):
                type(self).calls += 1
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                raw = b'{"error":"MATH_INTERNAL_ERROR"}'
                self.send_response(503)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        self.server.RequestHandlerClass = Down
        Down.calls = 0
        with self.assertRaises(math_client.MathUnavailable) as ctx:
            math_client.compute({"x": 1})
        self.assertNotIsInstance(ctx.exception, math_client.MathBusy)
        self.assertEqual(Down.calls, 1)


if __name__ == "__main__":
    unittest.main()
