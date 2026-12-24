import json,threading,time,unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from unittest.mock import patch
from terminan import data,math_client

@contextmanager
def dripping(payload):
    raw=json.dumps(payload).encode()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def serve(self):
            if self.command=='POST':self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200);self.send_header('Content-Length',str(len(raw)));self.end_headers()
            try:
                for byte in raw:self.wfile.write(bytes([byte]));self.wfile.flush();time.sleep(.02)
            except OSError:pass
        do_GET=serve;do_POST=serve
    with ThreadingHTTPServer(('127.0.0.1',0),Handler) as server:
        server.daemon_threads=True
        thread=threading.Thread(target=server.serve_forever);thread.start()
        try:yield f'http://127.0.0.1:{server.server_port}'
        finally:server.shutdown();thread.join()

class TotalDeadlineTests(unittest.TestCase):
    def test_grid_drip_cannot_extend_the_overall_deadline(self):
        with dripping({'api':data.GRID_API}) as url,patch.dict('os.environ',{'TERMINAN_GRID_URL':url}):
            start=time.monotonic()
            with data.deadline(.15),self.assertRaises(data.GridUnavailable):data.grid_get('instruments')
            self.assertLess(time.monotonic()-start,.6)
    def test_math_drip_cannot_extend_the_overall_deadline(self):
        with dripping({'execution_authority':False,'schema':'fixture'}) as url,patch.dict('os.environ',{'TERMINAN_MATH_URL':url}):
            start=time.monotonic()
            with data.deadline(.15),self.assertRaises(math_client.MathUnavailable):math_client.request('POST','/fixture',{})
            self.assertLess(time.monotonic()-start,.6)
