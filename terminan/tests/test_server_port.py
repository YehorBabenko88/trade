"""TERMINAN_PORT selects the loopback port; the default stays 8765."""
import os
import unittest
from unittest import mock

from terminan import server


class _Bound(Exception):
    pass


class ServerPortTests(unittest.TestCase):
    def _bind(self, **env):
        seen = []

        def fake_server(address, handler):
            seen.append(address)
            raise _Bound()

        clean = {k: v for k, v in os.environ.items() if k not in ("TERMINAN_PORT", "TERMINAN_HOST")}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True), \
                mock.patch.object(server, "ThreadingHTTPServer", fake_server):
            with self.assertRaises(_Bound):
                server.run()
        return seen[0]

    def test_default_port_is_unchanged(self):
        self.assertEqual(self._bind(), ("127.0.0.1", 8765))

    def test_explicit_port(self):
        self.assertEqual(self._bind(TERMINAN_PORT="18765"), ("127.0.0.1", 18765))

    def test_invalid_port_refused_before_binding(self):
        for value in ("0", "65536", "x", " 8765", "+80", "-1", "８７６５", ""):
            clean = {k: v for k, v in os.environ.items() if k != "TERMINAN_PORT"}
            with mock.patch.dict(os.environ, {**clean, "TERMINAN_PORT": value}, clear=True), \
                    mock.patch.object(server, "ThreadingHTTPServer", side_effect=AssertionError("bound")):
                with self.assertRaises(SystemExit, msg=value):
                    server.run()

    def test_remote_host_still_refused(self):
        with mock.patch.dict(os.environ, {"TERMINAN_HOST": "0.0.0.0", "TERMINAN_PORT": "18765"}), \
                mock.patch.object(server, "ThreadingHTTPServer", side_effect=AssertionError("bound")):
            with self.assertRaises(SystemExit):
                server.run()


if __name__ == "__main__":
    unittest.main()
