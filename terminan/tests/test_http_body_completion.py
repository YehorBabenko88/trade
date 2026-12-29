"""Static and API responses survive bounded transport write windows."""
import io
import json
import unittest
from importlib.resources import files
from unittest.mock import Mock

from terminan.server import Handler


class BoundedWire(io.BytesIO):
    def write(self, data):
        if len(data) > 16_384:
            raise OSError("transport write exceeds bounded send window")
        return super().write(data)


class BodyCompletionTests(unittest.TestCase):
    def handler(self):
        handler = Handler.__new__(Handler)
        handler.wfile = BoundedWire()
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        return handler

    def test_large_static_file_is_byte_exact(self):
        handler = self.handler()
        handler._static("/static/vendor/three/three.module.js")
        expected = files("terminan").joinpath("static/vendor/three/three.module.js").read_bytes()
        self.assertEqual(handler.wfile.getvalue(), expected)
        handler.send_header.assert_any_call("Content-Length", str(len(expected)))

    def test_large_api_response_is_complete(self):
        handler = self.handler()
        value = {"text": "стратегии" * 50_000}
        handler._send_json(200, value)
        encoded = handler.wfile.getvalue()
        self.assertEqual(json.loads(encoded), value)
        handler.send_header.assert_any_call("Content-Length", str(len(encoded)))
