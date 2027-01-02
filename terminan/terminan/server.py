"""Static UI, bounded JSON views, simulated trading and the operator control MVP.

Write routes: ``/api/paper/replay`` (offline), the simulated orders
``/api/paper/orders``, ``/api/paper/orders/<id>/modify|cancel`` and
``/api/paper/close`` (see :mod:`terminan.terminal`; forwarded to Grid's paper
engine, never to an exchange), ``/api/lab/*`` (research lab: Math region
operations, the optional Claude loop and saves to Grid; see
:mod:`terminan.lab`) and ``/api/control/*`` (see :mod:`terminan.control`;
disabled unless ``TERMINAN_CONTROL_TOKEN`` is set).
"""
import json
import os
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, urlsplit
from . import access, control, data, lab, math_client, paper, research_reports, strategy_view, system, terminal
from .monitor import fleet_snapshot

_JSON_HEADERS = (
    ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
    ("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'"))

class Handler(BaseHTTPRequestHandler):
    def _write_body(self, body):
        """Keep send windows bounded, preserving the declared byte length."""
        view = memoryview(body)
        for at in range(0, len(view), 16_384):
            self.wfile.write(view[at:at + 16_384])

    def finish(self):
        # GET responses have no pending POST body to drain. Let the server close
        # them normally; a half-close followed by recv/settimeout can stall a
        # Windows client reading a large static asset after earlier requests.
        if getattr(self, "command", None) != "POST":
            return super().finish()
        # A refusal may leave POST bytes in flight. Closing immediately can
        # reset TCP on Windows and discard the response before the peer reads
        # it. Half-close first, then discard a bounded amount until EOF.
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + 0.2
            remaining = 1024 * 1024
            while remaining and time.monotonic() < deadline:
                self.connection.settimeout(max(0.001, deadline - time.monotonic()))
                chunk = self.connection.recv(min(8192, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            super().finish()

    def _send_json(self, status, result):
        body = json.dumps(result, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        for name, value in _JSON_HEADERS:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._write_body(body)

    def _remote_refused(self):
        """True (and answered) when a request from another PC lacks the token.
        Without TERMINAN_ACCESS_TOKEN Terminan listens on loopback only and the
        per-route loopback checks below answer as before."""
        if not access.remote_enabled() or access.allowed(self.headers, self.client_address[0]):
            return False
        if urlsplit(self.path).path.startswith("/api/"):
            self._send_json(401, {"error": "ACCESS_TOKEN_REQUIRED"})
        else:
            self.send_response(303); self.send_header("Location", "/login")
            self.send_header("Content-Length", "0"); self.end_headers()
        return True

    def _login_page(self, status=200, note=""):
        body = (access.LOGIN_PAGE % note).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self._write_body(body)

    def _login(self):
        import hmac
        from urllib.parse import parse_qs as _qs
        if not access.remote_enabled():
            return self.send_error(404)
        self.connection.settimeout(3)
        length = self.headers.get("Content-Length", "")
        raw = self.rfile.read(int(length)) if length.isdecimal() and int(length) <= 4096 else b""
        given = (_qs(raw.decode("utf-8", "replace")).get("token") or [""])[0]
        if not hmac.compare_digest(given.encode(), access.token().encode()):
            return self._login_page(401, "<p>Неверный токен</p>")
        self.send_response(303); self.send_header("Location", "/")
        self.send_header("Set-Cookie", access.login_cookie())
        self.send_header("Content-Length", "0"); self.end_headers()

    def do_POST(self):
        """Offline paper replay, simulated orders (Grid paper engine) and
        allowlisted operator control. No exchange order route exists."""
        url = urlsplit(self.path)
        if url.path == "/login":
            return self._login()
        if url.path.startswith("/api/paper/") and url.path != "/api/paper/replay":
            if self._remote_refused():
                return
            return self._paper_action(url)
        if url.path.startswith("/api/control/") or url.path == "/api/control":
            # Control stays on the Terminan PC itself (loopback, see access.py).
            if access.remote_enabled() and not access.local_request(self.headers, self.client_address[0]):
                return self._send_json(403, {"error": "CONTROL_LOCAL_ONLY"})
        elif self._remote_refused():
            return
        if url.path.startswith("/api/control/") or url.path == "/api/control":
            if url.query:
                return self._send_json(404, {"error": "UNKNOWN_CONTROL_ACTION"})
            self.connection.settimeout(3)
            try:
                status, result = control.handle(url.path, self.headers, self.rfile,
                                                 self.client_address[0])
            except Exception:
                status, result = 503, {"error": "CONTROL_UNAVAILABLE"}
            return self._send_json(status, result)
        if url.path.startswith("/api/lab/"):
            return self._lab(url)
        return self._paper_replay(url)

    LAB_MAX_BODY = 1 << 20

    def _lab(self, url):
        """Research-lab actions. Same provenance rules as the offline replay
        plus the custom header ``X-Terminan-Lab: 1`` (a cross-origin page
        cannot send it without a preflight Terminan never grants)."""
        action = url.path.removeprefix("/api/lab/")
        handler = lab.ACTIONS.get(action)
        if handler is None or url.query:
            return self._send_json(404, {"error": "UNKNOWN_LAB_ACTION"})
        try:
            self.connection.settimeout(3)
            host = self.headers.get("Host", "")
            local = control._loopback_host(host)
            if (not (local or access.token_ok(self.headers)) or not host.rsplit(":", 1)[-1].isdigit()
                    or self.headers.get("Origin") not in (None, "http://" + host)
                    or self.headers.get("X-Terminan-Lab") != "1"
                    or self.headers.get("Transfer-Encoding") or self.headers.get("Content-Encoding")
                    or (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json"):
                return self._send_json(403, {"error": "LAB_PROVENANCE_REQUIRED"})
            length = self.headers.get("Content-Length", "")
            if not length.isdecimal() or not 0 < int(length) <= self.LAB_MAX_BODY:
                return self._send_json(413, {"error": "LAB_BODY_LIMIT"})
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                raise ValueError("incomplete request")
            body = data._decode_response(raw)
            if type(body) is not dict:
                raise ValueError("JSON object required")
            status, result = 200, handler(body)
        except lab.LabRefused as exc:
            status, result = exc.status, {"error": exc.code}
        except math_client.MathBusy:
            status, result = 503, {"error": "MATH_BUSY"}
        except math_client.MathUnavailable:
            status, result = 503, {"error": "MATH_SERVICE_UNAVAILABLE"}
        except data.GridRefused as exc:
            status, result = 400, {"error": "GRID_REFUSED", "status": exc.status}
        except data.GridUnavailable:
            status, result = 503, {"error": "GRID_UNAVAILABLE"}
        except (ValueError, UnicodeError, RecursionError, TypeError) as exc:
            status, result = 400, {"error": str(exc)[:160] or "INVALID_LAB_REQUEST"}
        except Exception:
            status, result = 503, {"error": "LAB_UNAVAILABLE"}
        return self._send_json(status, result)

    def _paper_action(self, url):
        """Simulated order actions. Same provenance rules as the offline replay
        plus a custom header (no cross-site form can send it)."""
        status, result = 400, {"error": "INVALID_REQUEST"}
        try:
            self.connection.settimeout(3)
            host = self.headers.get("Host", "")
            if (url.query or not (access.loopback_host(host) or access.token_ok(self.headers))
                    or self.headers.get("Origin") != "http://" + host
                    or self.headers.get("X-Terminan-Paper") != "1"
                    or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin")
                    or self.headers.get("Transfer-Encoding") or self.headers.get("Content-Encoding")
                    or (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    != "application/json"):
                raise terminal.TerminalRefused(403, "PAPER_PROVENANCE_REFUSED")
            length = self.headers.get("Content-Length", "")
            if not length.isdecimal() or not 0 < int(length) <= terminal.MAX_BODY_BYTES:
                raise terminal.TerminalRefused(400, "INVALID_REQUEST")
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                raise terminal.TerminalRefused(400, "INVALID_REQUEST")
            result = terminal.action(url.path, data._decode_response(raw))
            status = 200
        except terminal.TerminalRefused as exc:
            status, result = exc.status, {"error": exc.code}
        except data.GridUnavailable:
            status, result = 503, {"error": "GRID_UNAVAILABLE"}
        except (ValueError, UnicodeError, RecursionError):
            pass  # Never leak input or internal errors.
        except Exception:
            status, result = 503, {"error": "PAPER_UNAVAILABLE"}
        self._send_json(status, result)

    def _paper_replay(self, url):
        if url.path != "/api/paper/replay" or url.query:
            return self.send_error(404)
        status, result = 400, {"error": "INVALID_OFFLINE_REPLAY"}
        try:
            self.connection.settimeout(3)
            host = self.headers.get("Host", "")
            local = (host.startswith("127.0.0.1:") or host.startswith("localhost:"))
            # From another PC the token was already checked in do_POST.
            if (not (local or access.token_ok(self.headers)) or
                    not host.rsplit(":", 1)[-1].isdigit() or
                    self.headers.get("Origin") not in
                    (None, "http://" + host) or
                    self.headers.get("Transfer-Encoding") or
                    self.headers.get("Content-Encoding") or
                    (self.headers.get("Content-Type") or "").split(";", 1)[0]
                    .strip().lower() != "application/json"):
                raise ValueError("invalid request provenance")
            length = self.headers.get("Content-Length", "")
            if not length.isdecimal() or not 0 < int(length) <= 262144:
                raise ValueError("bounded offline request required")
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                raise ValueError("incomplete offline request")
            request = data._decode_response(raw)
            if type(request) is not dict:
                raise ValueError("JSON object required")
            result = paper.replay_paper(request)
            status = 200
        except math_client.MathBusy:
            status, result = 503, {"error": "MATH_BUSY"}
        except math_client.MathUnavailable:
            status, result = 503, {"error": "MATH_SERVICE_UNAVAILABLE"}
        except (ValueError, UnicodeError, RecursionError):
            pass  # Never leak input or internal errors.
        except Exception:
            status, result = 503, {"error": "OFFLINE_REPLAY_UNAVAILABLE"}
        self._send_json(status, result)

    def _static(self, path):
        """Allowlisted static files (the 3D view and vendored three.js)."""
        entry = STATIC_FILES.get(path)
        if entry is None:
            return self.send_error(404)
        resource, content_type, cache = entry
        target = files("terminan").joinpath(resource)
        if not target.is_file():  # an optional module (lab.js) not installed
            return self.send_error(404)
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._write_body(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/login":
            return self._login_page() if access.remote_enabled() else self.send_error(404)
        if self._remote_refused():
            return
        if url.path.startswith("/static/"):
            return self._static(url.path)
        if url.path == "/favicon.ico":        # browsers always ask; there is none
            self.send_response(204); return self.end_headers()
        if url.path in ("/", "/monitor", "/strategies", "/math", "/results", "/globe"):
            page = {"/": "index.html", "/monitor": "monitor.html", "/strategies": "strategy_view.html", "/math": "math_view.html", "/results": "results.html", "/globe": "globe.html"}[url.path]
            body = files("terminan").joinpath(page).read_bytes()
            self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8")
        elif url.path.startswith("/api/"):
            if not (control._loopback_host(self.headers.get("Host", ""))
                    or access.token_ok(self.headers)):
                # DNS-rebinding defence: only loopback Host names are served.
                return self._send_json(403, {"error": "HOST_NOT_LOOPBACK"})
            q = parse_qs(url.query)
            symbol = q.get("symbol",["BTCUSDT"])[0]
            timeframe = q.get("timeframe",["1m"])[0]
            try:
                if url.path == '/api/runtime-policy': result=system._view('grid:runtime-policy',lambda:system._get('/control/runtime-policy'))
                elif url.path == '/api/observations':result=data.observations(symbol,depth=_int_param(q,'depth',data.OBSERVATION_DEPTH),seconds=_int_param(q,'seconds',60))
                elif url.path == '/api/paper-input':result=data.paper_input(symbol)
                elif url.path == '/api/strategy-readiness':result=data.strategy_readiness(symbol,_int_param(q,'end_ms'))
                elif url.path == '/api/history-analysis':result=data.history_analysis()
                elif url.path == '/api/strategy-journal':result=data.strategy_journal(symbol,strategy=journal_strategy(q))
                elif url.path == '/api/strategy-journal/patterns':result=data.strategy_journal(symbol,'patterns',strategy=journal_strategy(q))
                elif url.path == '/api/strategy-journal/trades':
                    result=data.strategy_journal(symbol,'trades',strategy=journal_strategy(q),variant=q.get('variant',[''])[0],
                        start_ms=_int_param(q,'start_ms'),end_ms=_int_param(q,'end_ms'),limit=_int_param(q,'limit',200))
                elif url.path == '/api/strategy-view/sources':result=strategy_view.sources()
                elif url.path == '/api/strategy-view/runs':result=strategy_view.runs(symbol,q.get('source',[''])[0])
                elif url.path == '/api/strategy-view/replay':
                    result=strategy_view.replay(symbol,q.get('source',[''])[0],q.get('run',[''])[0],
                        q.get('timeframe',['1h'])[0],_int_param(q,'start_ms'),_int_param(q,'end_ms'))
                elif url.path == '/api/strategy-view/trades':
                    result=strategy_view.trades(symbol,q.get('source',[''])[0],q.get('run',[''])[0],_int_param(q,'start_ms'),
                        _int_param(q,'end_ms'),with_stats=q.get('stats',['1'])[0]!='0')
                elif url.path == '/api/strategy-view/detail':
                    result=strategy_view.detail(symbol,q.get('source',[''])[0],_int_param(q,'level_id'))
                elif url.path == '/api/strategy-view/entry-stats':
                    result=strategy_view.entry_stats(symbol,q.get('source',[''])[0],q.get('run',[''])[0])
                elif url.path == '/api/strategy-view/configs':
                    result=strategy_view.configs(symbol,q.get('source',[''])[0],q.get('name',[''])[0])
                elif url.path == '/api/rating':result=strategy_view.rating(symbol)
                elif url.path == '/api/designed':result=strategy_view.designed(symbol)
                elif url.path == '/api/globe':result=strategy_view.globe(symbol,q.get('layer',[None])[0])
                elif url.path == '/api/math-view':result=strategy_view.engine(symbol)
                elif url.path == '/api/strategy-view/layers':
                    result=strategy_view.layers(symbol,_int_param(q,'start_ms'),_int_param(q,'end_ms'),q.get('layers',[''])[0])
                elif url.path == '/api/news':result=data.news(_int_param(q,'start_ms'),_int_param(q,'end_ms'),_int_param(q,'bucket_ms'))
                elif url.path == '/api/level-reactions':result=data.level_reactions(symbol,_int_param(q,'horizon',60))
                elif url.path == '/api/strategy-journal/stats':
                    result=data.strategy_journal(symbol,'stats',strategy=journal_strategy(q),variant=q.get('variant',[''])[0])
                elif url.path == '/api/geometry':result=data.geometry(symbol,_int_param(q,'end_ms'))
                elif url.path == '/api/series-research':result=data.series_research(symbol)
                elif url.path == '/api/lab/items':result=lab.items(symbol,q.get('kind',[None])[0],_int_param(q,'limit',50))
                elif url.path == '/api/lab/status':result=lab.status()
                elif url.path == '/api/lab/rule-runs':result=lab.rule_runs(symbol)
                elif url.path == '/api/volume-profile':result=data.volume_profile(symbol,_int_param(q,'days',7))
                elif url.path == "/api/monitor": result = fleet_snapshot()
                elif url.path == "/api/cluster": result = system.cluster()
                elif url.path == "/api/instruments": result = data.instruments()
                elif url.path == "/api/candles":
                    result = data.candles(symbol,timeframe,limit=_int_param(q,'limit',300),
                                          poc=q.get('poc',['1'])[0]!='0',end_ms=_int_param(q,'end_ms'),
                                          wait=CANDLES_WAIT_SECONDS)
                elif url.path == "/api/paper/overview": result = terminal.overview(symbol)
                elif url.path == "/api/paper/stats": result = terminal.statistics(q["symbol"][0] if "symbol" in q else None)
                elif url.path == "/api/paper/strategies": result = terminal.strategy_history(symbol)
                elif url.path == "/api/research": result = data.research(symbol)
                elif url.path == "/api/research/orchestrations": result = research_reports.orchestrations(_int_param(q,'limit',20))
                elif url.path == "/api/research/campaign-report": result = research_reports.campaign_report(q.get('id',[''])[0])
                elif url.path == "/api/levels": result = levels_for(symbol)
                elif url.path == "/api/logs":
                    data.validate(symbol)
                    result={"symbol":symbol,"events":[],"state":"SOURCE_ADAPTER_NOT_CONNECTED"}
                elif url.path == "/api/grid/footprint": result = data.footprint(symbol)
                elif url.path == "/api/footprint-candles":
                    result = data.footprint_candles(symbol,timeframe,limit=_int_param(q,'limit',60),
                                                    step=q.get('step',[None])[0],end_ms=_int_param(q,'end_ms'))
                elif url.path == "/api/candle-patterns":
                    result = data.candle_patterns(symbol,timeframe,_int_param(q,'start_ms'),_int_param(q,'end_ms'))
                elif url.path == "/api/cluster-patterns":
                    result = data.cluster_patterns(symbol,timeframe,_int_param(q,'start_ms'),_int_param(q,'end_ms'))
                elif url.path == "/api/grid/source": result = data.grid_source_status()
                elif url.path == "/api/status":
                    ctl = control.status()
                    result = {"mode": "CONTROL_ENABLED" if ctl["control_enabled"] else "READ_ONLY",
                              **ctl, "grid_source": data.grid_source_status()}
                elif url.path == "/api/levels/meta": result = system.meta_levels(symbol)
                else:
                    result = system_view(url.path, q)
                    if result is None: return self.send_error(404)
                body = json.dumps(result,allow_nan=False,default=str).encode()
                self.send_response(200); self.send_header("Content-Type","application/json; charset=utf-8")
                if url.path in ("/api/instruments", "/api/candles"):
                    self.send_header("X-Terminan-Data-Status", data.GRID_API)
            except system.NotFound:
                body = b'{"error":"not found"}'; self.send_response(404); self.send_header("Content-Type","application/json")
            except data.GridUnavailable:
                body = b'{"error":"Grid unavailable"}'; self.send_response(503); self.send_header("Content-Type","application/json")
            except math_client.MathBusy:
                body = b'{"error":"MATH_BUSY"}'; self.send_response(503); self.send_header("Retry-After","1"); self.send_header("Content-Type","application/json")
            except math_client.MathUnavailable:
                body = b'{"error":"Math unavailable"}'; self.send_response(503); self.send_header("Content-Type","application/json")
            except ValueError as exc:
                body = json.dumps({"error":str(exc)}).encode(); self.send_response(400); self.send_header("Content-Type","application/json")
            except Exception:
                body = b'{"error":"source unavailable"}'; self.send_response(503); self.send_header("Content-Type","application/json")
        else:
            return self.send_error(404)
        self.send_header("Cache-Control","no-store"); self.send_header("X-Content-Type-Options","nosniff"); self.send_header("Content-Security-Policy","default-src 'self' 'unsafe-inline'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'")
        self.send_header("Content-Length",str(len(body))); self.end_headers(); self._write_body(body)

LEVEL_TIMEFRAMES = ("1h", "4h", "1d")

_JS = "text/javascript; charset=utf-8"
_VENDOR_CACHE = "public, max-age=604800"  # pinned versions; see static/vendor/README.md
STATIC_FILES = {
    "/static/geometry3d.js": ("static/geometry3d.js", _JS, "no-cache"),
    "/static/terminal.js": ("static/terminal.js", _JS, "no-cache"),
    "/static/dom_ladder.js": ("static/dom_ladder.js", _JS, "no-cache"),
    "/static/cluster_curtain.js": ("static/cluster_curtain.js", _JS, "no-cache"),
    "/static/cluster_patterns.js": ("static/cluster_patterns.js", _JS, "no-cache"),
    "/static/cluster_view.js": ("static/cluster_view.js", _JS, "no-cache"),
    "/static/candle_patterns.js": ("static/candle_patterns.js", _JS, "no-cache"),
    "/static/strategy_reason.js": ("static/strategy_reason.js", _JS, "no-cache"),
    "/static/scalper_reason.js": ("static/scalper_reason.js", _JS, "no-cache"),
    "/static/research_reason.js": ("static/research_reason.js", _JS, "no-cache"),
    "/static/smart_reason.js": ("static/smart_reason.js", _JS, "no-cache"),
    "/static/known_reason.js": ("static/known_reason.js", _JS, "no-cache"),
    "/static/flow_reason.js": ("static/flow_reason.js", _JS, "no-cache"),
    "/static/market_model.js": ("static/market_model.js", _JS, "no-cache"),
    "/static/more_words.js": ("static/more_words.js", _JS, "no-cache"),
    "/static/price_words.js": ("static/price_words.js", _JS, "no-cache"),
    "/static/news_words.js": ("static/news_words.js", _JS, "no-cache"),
    "/static/economy_words.js": ("static/economy_words.js", _JS, "no-cache"),
    "/static/chaos_words.js": ("static/chaos_words.js", _JS, "no-cache"),
    "/static/quantum_words.js": ("static/quantum_words.js", _JS, "no-cache"),
    "/static/rating.js": ("static/rating.js", _JS, "no-cache"),
    "/static/globe.js": ("static/globe.js", _JS, "no-cache"),
    "/static/globe_math.js": ("static/globe_math.js", _JS, "no-cache"),
    "/static/globe.css": ("static/globe.css", "text/css; charset=utf-8", "no-cache"),
    "/static/conductor_reason.js": ("static/conductor_reason.js", _JS, "no-cache"),
    "/static/designed_reason.js": ("static/designed_reason.js", _JS, "no-cache"),
    "/static/accounts_reason.js": ("static/accounts_reason.js", _JS, "no-cache"),
    "/static/sphere_reason.js": ("static/sphere_reason.js", _JS, "no-cache"),
    "/static/tape_reason.js": ("static/tape_reason.js", _JS, "no-cache"),
    "/static/smart_money.js": ("static/smart_money.js", _JS, "no-cache"),
    "/static/news_events.js": ("static/news_events.js", _JS, "no-cache"),
    "/static/math_view.js": ("static/math_view.js", _JS, "no-cache"),
    "/static/winners_reason.js": ("static/winners_reason.js", _JS, "no-cache"),
    "/static/search_reason.js": ("static/search_reason.js", _JS, "no-cache"),
    "/static/learned_reason.js": ("static/learned_reason.js", _JS, "no-cache"),
    "/static/lab.js": ("static/lab.js", _JS, "no-cache"),
    "/static/strategy_reports.js": ("static/strategy_reports.js", _JS, "no-cache"),
    "/static/strategy_journal.js": ("static/strategy_journal.js", _JS, "no-cache"),
    "/static/strategy_view.js": ("static/strategy_view.js", _JS, "no-cache"),
    "/static/strategy_replay.js": ("static/strategy_replay.js", _JS, "no-cache"),
    "/static/strategy_playback.js": ("static/strategy_playback.js", _JS, "no-cache"),
    "/static/rule_runs.js": ("static/rule_runs.js", _JS, "no-cache"),
    "/static/minute_flow.js": ("static/minute_flow.js", _JS, "no-cache"),
    "/static/shell.js": ("static/shell.js", _JS, "no-cache"),
    "/static/results.js": ("static/results.js", _JS, "no-cache"),
    "/static/shell.css": ("static/shell.css", "text/css; charset=utf-8", "no-cache"),
    "/static/market.css": ("static/market.css", "text/css; charset=utf-8", "no-cache"),
    "/static/results.css": ("static/results.css", "text/css; charset=utf-8", "no-cache"),
    "/static/strategy_view.css": ("static/strategy_view.css", "text/css; charset=utf-8", "no-cache"),
    "/static/vendor/three/three.module.js": ("static/vendor/three/three.module.js", _JS, _VENDOR_CACHE),
    "/static/vendor/three/three.core.js": ("static/vendor/three/three.core.js", _JS, _VENDOR_CACHE),
    "/static/vendor/three/OrbitControls.js": ("static/vendor/three/OrbitControls.js", _JS, _VENDOR_CACHE),
    "/static/vendor/three/LICENSE": ("static/vendor/three/LICENSE", "text/plain; charset=utf-8", _VENDOR_CACHE),
    "/static/vendor/README.md": ("static/vendor/README.md", "text/plain; charset=utf-8", "no-cache"),
}

_SYSTEM_VIEWS = {
    "/api/grid/health": system.health,
    "/api/grid/status": system.grid_status,
    "/api/grid/lifecycle": system.lifecycle,
    "/api/grid/update/status": system.update_status,
}


def journal_strategy(query):
    return query.get("strategy", ["legacy_grid"])[0]


def _int_param(query, name, default=None):
    """One optional non-negative decimal integer query parameter; ValueError -> 400."""
    values = query.get(name)
    if not values:
        return default
    if len(values) != 1 or not values[0].isascii() or not values[0].isdigit() or len(values[0]) > 16:
        raise ValueError(f"invalid {name}")
    return int(values[0])


def system_view(path, query):
    """Grid system views and compute jobs; None for an unknown route."""
    if path in _SYSTEM_VIEWS:
        return _SYSTEM_VIEWS[path]()
    if path == "/api/compute/jobs":
        raw = query.get("limit", ["50"])[0]
        if not raw.isdecimal() or len(raw) > 4:
            raise ValueError("invalid limit")
        return system.jobs(int(raw))
    parts = path.split("/")
    if len(parts) in (5, 6) and parts[:4] == ["", "api", "compute", "jobs"]:
        if not system.valid_id(parts[4]):
            raise ValueError("invalid job id")
        if len(parts) == 5:
            return system.job(parts[4])
        if parts[5] == "result":
            return system.job_result(parts[4])
    return None


LEVELS_DEADLINE_SECONDS = 15
CANDLES_WAIT_SECONDS = 12  # Grid rolls 1000 days up in several seconds after a start; the browser waits 15


def levels_for(symbol, now_ms=None):
    """Untouched H1/H4/D1 levels from Grid candles, computed by Math.

    Levels use only t/h/l/complete, so Grid is asked to skip the candle POC
    profiles (``poc=0``). Live results are cached per symbol for
    ``data.LEVELS_TTL_SECONDS``; the whole computation has an overall deadline
    and fails fast for a few seconds after Grid or Math was unavailable.
    """
    from .levels import merge_levels
    data.validate(symbol)
    if data.grid_endpoint() is None:
        return []

    def compute(as_of):
        with data.guarded(LEVELS_DEADLINE_SECONDS):
            series = {tf: data.candles(symbol, tf, 1000, poc=False, wait=LEVELS_DEADLINE_SECONDS) for tf in LEVEL_TIMEFRAMES}
            return merge_levels(series, as_of, tick_size=data.tick_size(symbol))

    if now_ms is not None:
        return compute(now_ms)
    return data.cached("levels", data.LEVELS_TTL_SECONDS,
                       lambda: compute(int(time.time() * 1000)), symbol)


class Server(ThreadingHTTPServer):
    """A page asks for a dozen modules at once; the default queue of 5 refused some of them when two pages opened together."""
    request_queue_size = 128


def run():
    host=os.environ.get("TERMINAN_HOST","127.0.0.1")
    if host not in ("127.0.0.1","localhost","::1") and not access.remote_enabled():
        raise SystemExit("Remote binding needs TERMINAN_ACCESS_TOKEN "
                         f"(at least {access.MIN_TOKEN} characters)")
    raw_port = os.environ.get("TERMINAN_PORT", "8765")
    # Separate port so Terminan and a Grid coordinator (also 8765 by default)
    # can run on one test computer.
    if not (raw_port.isascii() and raw_port.isdigit() and 1 <= int(raw_port) <= 65535):
        raise SystemExit("TERMINAN_PORT must be an integer 1..65535")
    port = int(raw_port)
    server=Server((host,port),Handler)
    mode = "control enabled" if control.enabled() else "read-only"
    where = "any PC of the network, token required" if host not in ("127.0.0.1","localhost","::1") else "this PC only"
    print(f"Terminan ({mode}; {where}): http://127.0.0.1:{port}", flush=True)
    server.serve_forever()
