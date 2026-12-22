import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from grid.coordination import ConsulConfig, ConsulSessionAuthority


def test_owned_consul_transport_ignores_environment_proxy(monkeypatch):
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(200 if self.path == '/v1/status/leader' else 502)
            self.end_headers()
            self.wfile.write(b'"leader"')

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        endpoint = f'http://127.0.0.1:{server.server_port}'
        for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
                     'http_proxy', 'https_proxy', 'all_proxy'):
            monkeypatch.setenv(name, endpoint)
        for name in ('NO_PROXY', 'no_proxy'):
            monkeypatch.setenv(name, '')
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            async def scenario():
                config = ConsulConfig(endpoints=(endpoint,), namespace='lab/proxy',
                                      isolated_lab=True)
                authority = ConsulSessionAuthority(config)
                try:
                    assert await authority._request('GET', '/v1/status/leader') == 'leader'
                finally:
                    await authority.close()
            asyncio.run(scenario())
            assert paths == ['/v1/status/leader']
        finally:
            server.shutdown()
            worker.join(timeout=5)
