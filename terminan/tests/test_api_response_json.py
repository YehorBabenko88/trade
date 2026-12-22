"""Transport-level JSON acceptance, with a real loopback HTTP response."""
import os
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from terminan import data


@contextmanager
def response(raw, status=200):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with patch.dict(os.environ, {"TERMINAN_GRID_URL": f"http://127.0.0.1:{server.server_port}",
                                         "TERMINAN_GRID_TOKEN": "synthetic-test"}):
                yield
        finally:
            server.shutdown()
            worker.join(timeout=5)


class ApiResponseJsonTests(unittest.TestCase):
    def assert_rejected_by_both(self, raw):
        with response(raw):
            for call in (lambda: data.grid_get("nodes"), lambda: data.grid_call("GET", "/compute/jobs")):
                with self.subTest(call=call), self.assertRaises(data.GridUnavailable):
                    call()

    def test_duplicate_root(self):
        self.assert_rejected_by_both(b'{"api":"other.v9","api":"grid.market.v1"}')

    def test_duplicate_nested(self):
        self.assert_rejected_by_both(b'{"api":"grid.market.v1","result":{"state":"failed","state":"done"}}')

    def test_exponent_overflow(self):
        self.assert_rejected_by_both(b'{"api":"grid.market.v1","value":1e9999}')

    def test_overdeep_json(self):
        self.assert_rejected_by_both(b'{"api":"grid.market.v1","value":' + b'[' * 5000 + b'0' + b']' * 5000 + b'}')

    def test_nonfinite_constant(self):
        self.assert_rejected_by_both(b'{"api":"grid.market.v1","value":NaN}')

    def test_valid_document_and_decimal_strings(self):
        raw = b'{"api":"grid.market.v1","value":1.25,"price":"1.00000000000000001"}'
        with response(raw):
            for got in (data.grid_get("nodes"), data.grid_call("GET", "/compute/jobs")):
                self.assertEqual(got, {"api": "grid.market.v1", "value": 1.25, "price": "1.00000000000000001"})

    def test_existing_typed_refusal(self):
        with response(b'{}', status=404):
            with self.assertRaises(data.GridRefused) as cm:
                data.grid_call("GET", "/compute/jobs")
            self.assertEqual(cm.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
