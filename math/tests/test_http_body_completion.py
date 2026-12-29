"""Large responses retain byte length and contents on bounded transports."""
import io
import json
from unittest.mock import Mock

import math_service


class BoundedWire(io.BytesIO):
    def write(self, data):
        if len(data) > 16_384:
            raise OSError("transport write exceeds bounded send window")
        return super().write(data)


def test_large_json_response_is_complete_with_bounded_writes():
    handler = math_service.Handler.__new__(math_service.Handler)
    handler.wfile = BoundedWire()
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    value = {"text": "математика" * 50_000, "execution_authority": False}
    handler._send(200, value)
    encoded = handler.wfile.getvalue()
    assert json.loads(encoded) == value
    handler.send_header.assert_any_call("Content-Length", str(len(encoded)))
