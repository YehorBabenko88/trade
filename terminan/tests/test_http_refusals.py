"""An early POST refusal must survive a body arriving after its headers."""
import http.client
import os
import socket
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from terminan.server import Handler


class RefusalTests(unittest.TestCase):
    def test_refused_post_with_delayed_body_returns_complete_response(self):
        with mock.patch.dict(os.environ, {"TERMINAN_CONTROL_TOKEN": ""}), \
                mock.patch.object(Handler, "log_message"), \
                ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for _ in range(50):
                    with socket.create_connection(server.server_address, timeout=3) as sock:
                        self.check_response(sock, server.server_port)
            finally:
                server.shutdown()
                thread.join(5)

    def check_response(self, sock, port):
        sock.sendall(("POST /api/control/jobs HTTP/1.1\r\n"
                      "Host: 127.0.0.1:%d\r\nContent-Length: 2\r\n\r\n"
                      % port).encode())
        sock.sendall(b"{}")
        response = http.client.HTTPResponse(sock)
        response.begin()
        self.assertEqual(response.status, 403)
        self.assertIn(b"CONTROL_DISABLED", response.read())
        response.close()
