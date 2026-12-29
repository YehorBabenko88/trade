"""Math service: the versioned loopback HTTP API other modules use instead of
importing Math.

Routes (all JSON; every route except health needs ``x-math-token``)::

  GET  /math/v1/health          {"api": "math.service.v1", "ready": true, ...}
  POST /math/v1/compute         market_compute_api.compute_batch request/result
  POST /math/v1/kernel          math.kernel.call.v1 -> math.kernel.result.v1
  POST /math/v1/paper/replay    math_paper.paper.replay_paper (terminan.paper.replay.v2)
  POST /math/v1/paper/session   live paper sessions (create / configure / events / close)
  POST /math/v1/geometry/analyze   math_geometry: one causal window plus queued earlier windows
  POST /math/v1/geometry/results   cached geometry results (no computation)
  POST /math/v1/research/compose   bounded causal price-series method graph
  POST /math/v1/research/strategy-spec   normalize a StrategySpec / convert a hypothesis into one
  POST /math/v1/research/experiment      experiment protocol (walk-forward, costs, DSR, SPA);
                                         holdout numbers only in an explicit reveal (reveal_holdout)
  POST /math/v1/research/experiment/summarize   aggregate campaign fold results
  POST /math/v1/research/forward/decision        paper-forward decision with a frozen spec
  POST /math/v1/geometry/compose   research lab: operations on regions selected in the 3D view
  POST /math/v1/geometry/hypothesis/test       DSL hypotheses tested out of sample (research)
  POST /math/v1/geometry/hypothesis/validate   validate a (Claude) reply against the DSL
  POST /math/v1/geometry/fantasize             bounded local enumeration of hypotheses
  POST /math/v1/geometry/lab/brief             compact analysis request + prompt for Claude
  GET  /math/v1/methods            typed method registry: types, versions, qualification digests
  POST /math/v1/methods/chains     type-valid method chains under a budget (with the total count)
  POST /math/v1/methods/evaluate   one method chain on a market-history document as of t
  POST /math/v1/methods/contribution  pre-campaign screen: link contributions, simple baseline, leakage canary

Geometry results are RESEARCH_DIAGNOSTIC: they never feed trading,
simulation, readiness or acceptance decisions.

``/kernel`` calls one allowlisted pure kernel. Arguments and results use a
small typed JSON codec so Decimal values and non-string map keys survive the
wire exactly (see ``encode``/``decode``). Kernels never touch a network,
database, exchange or order route; the service grants no execution or
trading authority.

Configuration (environment): ``MATH_SERVICE_TOKEN`` (required, 32..256
printable ASCII characters), ``MATH_SERVICE_PORT`` (default 18780),
``MATH_SERVICE_HOST`` (loopback only, default 127.0.0.1). Logs are one JSON
object per line on stderr; tokens and request bodies are never logged.
"""
from __future__ import annotations

import copy
import hmac
import json
import os
import secrets
import socket
import sys
import threading
import time
import types
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API = "math.service.v1"
KERNEL_CALL = "math.kernel.call.v1"
KERNEL_RESULT = "math.kernel.result.v1"
LIMITS = {"/math/v1/research/compose": 8 << 20, "/math/v1/methods/evaluate": 8 << 20,
          "/math/v1/methods/contribution": 32 << 20,
          "/math/v1/methods/chains": 16384, "/math/v1/research/experiment": 64 << 20,
          "/math/v1/research/experiment/summarize": 64 << 20, "/math/v1/research/strategy-spec": 256 << 10,
          "/math/v1/research/forward/decision": 2 << 20, "/math/v1/geometry/compose": 4 << 20,
          "/math/v1/geometry/hypothesis/test": 4 << 20, "/math/v1/geometry/fantasize": 4 << 20,
          "/math/v1/geometry/hypothesis/validate": 256 << 10, "/math/v1/geometry/lab/brief": 1 << 20,"/math/v1/geometry/analyze": 2 << 20, "/math/v1/geometry/results": 4096,
          "/math/v1/data/readiness": 1 << 20, "/math/v1/paper/session": 262144, "/math/v1/compute": 262144, "/math/v1/paper/replay": 262144, "/math/v1/kernel": 8 << 20}
MAX_DEPTH = 32
# ThreadingHTTPServer spawns one thread per connection with no cap. CPU-heavy
# routes share a bounded slot pool: excess callers wait briefly, then get 503
# instead of piling up threads that all compete for the GIL.
HEAVY_ROUTES = frozenset(("/math/v1/research/experiment", "/math/v1/research/experiment/summarize",
                          "/math/v1/research/forward/decision", "/math/v1/kernel", "/math/v1/compute", "/math/v1/paper/replay",
                          "/math/v1/data/readiness", "/math/v1/geometry/analyze", "/math/v1/research/compose",
                          "/math/v1/geometry/compose", "/math/v1/geometry/hypothesis/test",
                          "/math/v1/geometry/fantasize", "/math/v1/methods", "/math/v1/methods/chains",
                          "/math/v1/methods/evaluate", "/math/v1/methods/contribution"))
HEAVY_CONCURRENCY = 4
HEAVY_WAIT_SECONDS = 5.0
_HEAVY_SLOTS = threading.BoundedSemaphore(HEAVY_CONCURRENCY)
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def _kernels():
    import market_compute_api as api
    import market_profile_math as profile
    names = ("price_bucket", "volume_profile_poc", "executed_volume_delta", "wall_notional",
             "untouched_decimal_levels", "flow_window_metrics", "wall_turnover_ratios",
             "tape_velocity_metrics", "orderflow_volume_metrics", "large_liquidity_levels")
    table = {name: getattr(profile, name) for name in names}
    table["untouched_timeframe_levels"] = api.untouched_timeframe_levels
    table["aggregate_orderflow_stream"] = api.aggregate_orderflow_stream
    return table


KERNELS = _kernels()
ABIS = {"levels": "math.market.levels.binary64.v1", "orderflow_stream": "math.market.orderflow.stream.v1"}


# -- typed JSON codec -------------------------------------------------------
def encode(value, depth=0):
    """Python value -> JSON-safe value. Decimal {"$d"}, tuple {"$t"}, dict {"$m"}."""
    if depth > MAX_DEPTH:
        raise ValueError("VALUE_TOO_DEEP")
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float:
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("NONFINITE_FLOAT")
        return value
    if isinstance(value, Decimal):
        return {"$d": str(value)}
    if isinstance(value, (tuple, types.GeneratorType)) or type(value).__name__ == "map":
        return {"$t": [encode(item, depth + 1) for item in value]}
    if isinstance(value, list):
        return [encode(item, depth + 1) for item in value]
    if isinstance(value, dict):
        return {"$m": [[encode(k, depth + 1), encode(v, depth + 1)] for k, v in value.items()]}
    raise ValueError("UNSUPPORTED_VALUE_TYPE:" + type(value).__name__)


def decode(value, depth=0):
    if depth > MAX_DEPTH:
        raise ValueError("VALUE_TOO_DEEP")
    if value is None or type(value) in (bool, int, str, float):
        return value
    if type(value) is list:
        return [decode(item, depth + 1) for item in value]
    if type(value) is dict and len(value) == 1:
        (tag, inner), = value.items()
        if tag == "$d" and type(inner) is str and len(inner) <= 1100:
            return Decimal(inner)
        if tag == "$t" and type(inner) is list:
            return tuple(decode(item, depth + 1) for item in inner)
        if tag == "$m" and type(inner) is list:
            out = {}
            for pair in inner:
                if type(pair) is not list or len(pair) != 2:
                    raise ValueError("INVALID_MAP_ENTRY")
                key = decode(pair[0], depth + 1)
                if isinstance(key, list) or key in out:
                    raise ValueError("INVALID_MAP_KEY")
                out[key] = decode(pair[1], depth + 1)
            return out
    raise ValueError("INVALID_TYPED_VALUE")


def _strict_loads(raw):
    def pairs(items):
        out = {}
        for key, item in items:
            if key in out:
                raise ValueError("DUPLICATE_KEY")
            out[key] = item
        return out

    def constant(_):
        raise ValueError("NONFINITE_NUMBER")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)


# -- operations -------------------------------------------------------------
def call_kernel(request):
    if (type(request) is not dict or set(request) != {"schema", "kernel", "args", "kwargs"}
            or request["schema"] != KERNEL_CALL or request["kernel"] not in KERNELS
            or type(request["args"]) is not list or type(request["kwargs"]) is not dict
            or any(type(k) is not str for k in request["kwargs"])):
        raise ValueError("INVALID_KERNEL_CALL")
    args = [decode(item) for item in request["args"]]
    kwargs = {k: decode(v) for k, v in request["kwargs"].items()}
    value = KERNELS[request["kernel"]](*args, **kwargs)
    if isinstance(value, types.GeneratorType):
        value = tuple(value)
    return {"schema": KERNEL_RESULT, "kernel": request["kernel"], "value": encode(value),
            "execution_authority": False, "trading_authorized": False}


def compute(request):
    from market_compute_api import compute_batch
    return compute_batch(request)


def paper_replay(request):
    from market_compute_api import compute_batch
    from math_paper.paper import replay_paper
    return json.loads(json.dumps(replay_paper(request, compute=compute_batch), default=str, allow_nan=False))


# -- live paper sessions ----------------------------------------------------
# The companion's paper simulator runs here, in Math, one in-memory engine per
# session. Paper only: there is no exchange client or order route.
SESSION_SCHEMA = "math.paper.session.v1"
SESSION_RESULT = "math.paper.session.result.v1"
MAX_SESSIONS = 32
SESSION_IDLE_SECONDS = 3600
MAX_SESSION_EVENTS = 1000
_PARAMETERS = {"notional", "threshold", "stop_pct", "fee_rate", "slippage_bps"}
_RULES = {"threshold", "stop_pct", "fee_rate"}  # adjustable on a running session
_SESSIONS = {}
_SESSIONS_LOCK = threading.Lock()


def _utc_ms(value):
    from datetime import datetime, timezone
    if type(value) is not int or not 0 <= value < 2**53:
        raise ValueError("INVALID_EVENT_TIME")
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


def _ms(value):
    return int(value.timestamp() * 1000)


def _text_decimal(value):
    if type(value) is not str or not 0 < len(value) <= 64:
        raise ValueError("INVALID_DECIMAL_TEXT")
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError("INVALID_DECIMAL_TEXT")
    return number


def _fill(fill):
    return {"symbol": fill.symbol, "side": fill.side, "entry": str(fill.entry), "exit": str(fill.exit),
            "reason": fill.reason, "gross": str(fill.gross), "fees": str(fill.fees), "net": str(fill.net),
            "exit_time_ms": _ms(fill.exit_time)}


def paper_session(request):
    from math_paper.paper import ClosedMinute, ExecutionTrade, PaperEngine
    if type(request) is not dict or request.get("schema") != SESSION_SCHEMA:
        raise ValueError("INVALID_SESSION_REQUEST")
    action = request.get("action")
    now = time.monotonic()
    if action == "create":
        if set(request) != {"schema", "action", "parameters"} or type(request["parameters"]) is not dict:
            raise ValueError("INVALID_SESSION_REQUEST")
        params = request["parameters"]
        if not set(params) <= _PARAMETERS or any(type(v) is not str for v in params.values()):
            raise ValueError("INVALID_PAPER_PARAMETERS")
        engine = PaperEngine(**{k: _text_decimal(v) for k, v in params.items()})
        with _SESSIONS_LOCK:
            for key in [k for k, v in _SESSIONS.items() if now - v["used"] > SESSION_IDLE_SECONDS]:
                del _SESSIONS[key]
            if len(_SESSIONS) >= MAX_SESSIONS:
                raise ValueError("SESSION_LIMIT")
            session_id = secrets.token_hex(16)
            _SESSIONS[session_id] = {"engine": engine, "lock": threading.Lock(), "used": now}
        return {"schema": SESSION_RESULT, "session_id": session_id, "enabled": False,
                "execution_authority": False, "trading_authorized": False}
    session_id = request.get("session_id")
    with _SESSIONS_LOCK:
        session = _SESSIONS.get(session_id) if type(session_id) is str else None
        if session is None:
            raise ValueError("UNKNOWN_SESSION")
        if action == "close":
            if set(request) != {"schema", "action", "session_id"}:
                raise ValueError("INVALID_SESSION_REQUEST")
            del _SESSIONS[session_id]
            return {"schema": SESSION_RESULT, "session_id": session_id, "closed": True,
                    "execution_authority": False, "trading_authorized": False}
        session["used"] = now
    if action == "configure":
        params = request.get("parameters")
        if (set(request) != {"schema", "action", "session_id", "parameters"} or type(params) is not dict
                or not params or not set(params) <= _RULES or any(type(v) is not str for v in params.values())):
            raise ValueError("INVALID_SESSION_REQUEST")
        values = {k: _text_decimal(v) for k, v in params.items()}
        if (any(v < 0 for v in values.values()) or values.get("fee_rate", Decimal(0)) >= 1
                or values.get("stop_pct", Decimal(0)) >= 1):
            raise ValueError("INVALID_PAPER_PARAMETERS")
        with session["lock"]:
            engine = session["engine"]
            merged = {key: getattr(engine, key) for key in _PARAMETERS}
            merged.update(values)
            try:
                # Re-run the PaperEngine owner checks on the merged rule set
                # before anything on the live engine changes.
                PaperEngine(**merged)
            except (ValueError, TypeError, ArithmeticError):
                raise ValueError("INVALID_PAPER_PARAMETERS") from None
            for key, value in values.items():
                setattr(engine, key, value)
        return {"schema": SESSION_RESULT, "session_id": session_id, "configured": sorted(values),
                "execution_authority": False, "trading_authorized": False}
    if (action != "events" or set(request) != {"schema", "action", "session_id", "enabled", "events"}
            or type(request["enabled"]) is not bool or type(request["events"]) is not list
            or len(request["events"]) > MAX_SESSION_EVENTS):
        raise ValueError("INVALID_SESSION_REQUEST")
    # Parse and validate the whole batch before touching the engine, then run
    # it against a copy that replaces the live engine only if every event is
    # accepted: a refused batch leaves the session exactly as it was, so no
    # fill is ever applied without being reported to the client.
    parsed = []
    for event in request["events"]:
        kind = event.get("kind") if type(event) is dict else None
        symbol = event.get("symbol") if type(event) is dict else None
        if type(symbol) is not str or not 1 <= len(symbol) <= 64:
            raise ValueError("INVALID_EVENT")
        if kind == "closed_minute" and set(event) == {"kind", "symbol", "start_ms", "poc", "complete"}:
            if type(event["complete"]) is not bool:
                raise ValueError("INVALID_EVENT")
            parsed.append((kind, symbol, ClosedMinute(_utc_ms(event["start_ms"]),
                                                      _text_decimal(event["poc"]), event["complete"])))
        elif kind == "gap" and set(event) == {"kind", "symbol"}:
            parsed.append((kind, symbol, None))
        elif kind == "trade" and set(event) == {"kind", "symbol", "time_ms", "price"}:
            parsed.append((kind, symbol, ExecutionTrade(symbol, _utc_ms(event["time_ms"]),
                                                        _text_decimal(event["price"]))))
        else:
            raise ValueError("INVALID_EVENT")
    fills = []
    with session["lock"]:
        live = session["engine"]
        # Recorded fills are frozen records: share them instead of copying the
        # whole (growing) fill history on every batch.
        engine = copy.deepcopy(live, {id(fill): fill for fill in live.fills})
        engine.enabled = request["enabled"]
        for kind, symbol, item in parsed:
            if kind == "closed_minute":
                engine.on_closed_minute(symbol, item)
            elif kind == "gap":
                engine.on_gap(symbol)
            else:
                fill = engine.on_trade(item)
                if fill is not None:
                    fills.append(_fill(fill))
        session["engine"] = engine
        sides = {symbol: position.side for symbol, position in sorted(engine.positions.items())}
    return {"schema": SESSION_RESULT, "session_id": session_id, "enabled": request["enabled"],
            "fills": fills, "open_positions": len(sides), "position_sides": sides,
            "execution_authority": False, "trading_authorized": False}


def data_readiness(request):
    from math_backtest.market_store import load_market_history
    from math_backtest.engine.executor import requirements_report
    from math_backtest.strategies.registry import default_registry
    if type(request) is not dict or set(request)!={'schema','history'} or request['schema']!='math.data.readiness.v1':
        raise ValueError('INVALID_READINESS_REQUEST')
    history=request['history']
    store=load_market_history(history)
    return {'schema':'math.data.readiness.result.v1','symbol':history['symbol'],
            'start_ms':history['start_ms'],'end_ms':history['end_ms'],
            'execution_authority':False,'scope':'registered_backtest_strategies',
            'strategies':[dict(requirements_report(d,store,history['symbol'],history['start_ms'],history['end_ms']),
                               version=d.version) for d in default_registry().discover()]}


# -- research geometry (diagnostic only) -------------------------------------
GEOMETRY_RESULT = "math.geometry.analyze.result.v1"
GEOMETRY_RESULTS = "math.geometry.results.v1"
_GEOMETRY_JOBS = None
_GEOMETRY_LOCK = threading.Lock()


def geometry_jobs():
    """The process-wide background runner; it takes one heavy slot per task."""
    global _GEOMETRY_JOBS
    with _GEOMETRY_LOCK:
        if _GEOMETRY_JOBS is None:
            from math_geometry.jobs import GeometryJobs
            _GEOMETRY_JOBS = GeometryJobs(slots=lambda: _HEAVY_SLOTS)
        return _GEOMETRY_JOBS


def geometry_analyze(request):
    from math_geometry.analysis import LABELS, parse_request
    prepared, end_ms, params, windows, step = parse_request(request)
    jobs = geometry_jobs()
    result, hit = jobs.analyze(prepared, end_ms, params)
    background = jobs.submit(prepared, end_ms, params, windows, step)
    return {"schema": GEOMETRY_RESULT, **LABELS, "cache": "HIT" if hit else "MISS",
            "result": result, "background": background,
            "available": jobs.available(prepared["symbol"], params)}


def geometry_results(request):
    from math_geometry.analysis import LABELS, params_of
    if (type(request) is not dict or request.get("schema") != GEOMETRY_RESULTS
            or not set(request) <= {"schema", "symbol", "params", "end_ms"}
            or type(request.get("symbol")) is not str or not 1 <= len(request["symbol"]) <= 64):
        raise ValueError("INVALID_GEOMETRY_RESULTS_REQUEST")
    params = params_of(request.get("params"))
    jobs = geometry_jobs()
    out = {"schema": GEOMETRY_RESULTS, **LABELS, "symbol": request["symbol"],
           "available": jobs.available(request["symbol"], params), "pending": jobs.pending()}
    end_ms = request.get("end_ms")
    if end_ms is not None:
        if type(end_ms) is not int or not 0 <= end_ms < 2**53 or end_ms % 60_000:
            raise ValueError("INVALID_END")
        out["end_ms"] = end_ms
        out["state"] = jobs.state(request["symbol"], params, end_ms)
        out["result"] = jobs.lookup(request["symbol"], params, end_ms)
    return out


def series_composition(request):
    from market_compute_api import compose_price_series
    return compose_price_series(request)

def methods_list(request=None):
    from math_research_methods.service import methods_list as run
    return run(request)


def methods_chains(request):
    from math_research_methods.service import methods_chains as run
    return run(request)


def methods_evaluate(request):
    from math_research_methods.service import methods_evaluate as run
    return run(request)


def methods_contribution(request):
    from math_research_methods.service import methods_contribution as run
    return run(request)


def research_strategy_spec(request):
    from market_compute_api import strategy_spec
    return strategy_spec(request)


def research_experiment(request):
    """The protocol result; a planner view (no holdout numbers) unless this
    request is the explicit holdout reveal."""
    from market_compute_api import experiment_planner_view, run_strategy_experiment
    result = run_strategy_experiment(request)
    return result if request.get("reveal_holdout") is True else experiment_planner_view(result)


def research_experiment_summarize(request):
    from market_compute_api import summarize_experiment_folds
    return summarize_experiment_folds(request)


def research_forward_decision(request):
    from market_compute_api import strategy_forward_decision
    return strategy_forward_decision(request)


def geometry_compose(request):
    from math_geometry.lab import compose
    return compose(request)


def geometry_hypothesis_test(request):
    from math_geometry.hypothesis import run_hypothesis_test
    return run_hypothesis_test(request)


def geometry_hypothesis_validate(request):
    from math_geometry.hypothesis import validate_request
    return validate_request(request)


def geometry_fantasize(request):
    from math_geometry.hypothesis import fantasize
    return fantasize(request)


def geometry_lab_brief(request):
    from math_geometry.hypothesis import brief
    return brief(request)


ROUTES = {"/math/v1/geometry/compose": geometry_compose, "/math/v1/geometry/hypothesis/test": geometry_hypothesis_test,
          "/math/v1/geometry/hypothesis/validate": geometry_hypothesis_validate,
          "/math/v1/geometry/fantasize": geometry_fantasize, "/math/v1/geometry/lab/brief": geometry_lab_brief,
          "/math/v1/research/compose":series_composition, "/math/v1/methods/chains": methods_chains,
          "/math/v1/methods/evaluate": methods_evaluate, "/math/v1/methods/contribution": methods_contribution,
          "/math/v1/research/strategy-spec": research_strategy_spec, "/math/v1/research/experiment": research_experiment,
          "/math/v1/research/experiment/summarize": research_experiment_summarize,
          "/math/v1/research/forward/decision": research_forward_decision,"/math/v1/geometry/analyze": geometry_analyze, "/math/v1/geometry/results": geometry_results,
          "/math/v1/data/readiness": data_readiness,"/math/v1/compute": compute, "/math/v1/kernel": call_kernel, "/math/v1/paper/replay": paper_replay,
          "/math/v1/paper/session": paper_session}


GET_ROUTES = {"/math/v1/methods": methods_list}


def _version():
    try:
        from importlib.metadata import version
        return version("math-sdk")
    except Exception:
        return "unknown"


def _log(event, **fields):
    sys.stderr.write(json.dumps({"ts": round(time.time(), 3), "logger": "math_service",
                                 "event": event, **fields}, sort_keys=True) + "\n")
    sys.stderr.flush()


class Handler(BaseHTTPRequestHandler):
    server_version = "math-service"
    sys_version = ""

    def finish(self):
        # Refused POST bodies can still be in flight. Give the peer EOF on
        # our response before closing with unread bytes (TCP RST on Windows).
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + 0.2
            remaining = max(LIMITS.values()) + 8192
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

    def log_message(self, format, *args):  # request lines are not logged
        return

    def _send(self, status, body):
        data = json.dumps(body, allow_nan=False, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        # Bound each send window. A single large sendall can lose its tail on
        # Windows loopback transports even though headers were already read.
        view = memoryview(data)
        for at in range(0, len(view), 16_384):
            self.wfile.write(view[at:at + 16_384])

    def _authorized(self):
        values = self.headers.get_all("x-math-token", [])
        return (len(values) == 1 and values[0].isascii()
                and hmac.compare_digest(values[0], self.server.token))

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def do_GET(self):
        if self.path in GET_ROUTES:
            return self._get_authorized(self.path)
        if self.path != "/math/v1/health":
            return self._send(404, {"error": "UNKNOWN_ROUTE"})
        return self._send(200, {"api": API, "ready": True, "version": _version(), "abis": ABIS,
                                "kernels": sorted(KERNELS), "execution_authority": False,
                                "trading_authorized": False})

    def _get_authorized(self, route):
        started = time.monotonic()
        if not self._authorized():
            _log("refused", route=route, reason="AUTHORIZATION_REQUIRED")
            return self._send(401, {"error": "AUTHORIZATION_REQUIRED"})
        status, reason = 200, "OK"
        if not _HEAVY_SLOTS.acquire(timeout=HEAVY_WAIT_SECONDS):
            status, reason, body = 503, "MATH_BUSY", {"error": "REQUEST_REFUSED", "reason": "MATH_BUSY"}
        else:
            try:
                body = GET_ROUTES[route]()
            except Exception as exc:
                status, reason, body = 500, type(exc).__name__, {"error": "MATH_INTERNAL_ERROR"}
            finally:
                _HEAVY_SLOTS.release()
        _log("request", route=route, status=status, reason=reason,
             ms=round((time.monotonic() - started) * 1000, 2))
        return self._send(status, body)

    def do_POST(self):
        started = time.monotonic()
        route = self.path
        handler = ROUTES.get(route)
        if handler is None:
            return self._send(404, {"error": "UNKNOWN_ROUTE"})
        if not self._authorized():
            _log("refused", route=route, reason="AUTHORIZATION_REQUIRED")
            return self._send(401, {"error": "AUTHORIZATION_REQUIRED"})
        status, body, reason = 200, None, "OK"
        try:
            if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Encoding"):
                raise ValueError("ENCODED_BODY_REFUSED")
            if (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
                raise ValueError("JSON_CONTENT_TYPE_REQUIRED")
            length = self.headers.get("Content-Length", "")
            if not length.isdecimal() or not 0 < int(length) <= LIMITS[route]:
                status, reason = 413, "BODY_LIMIT"
                raise ValueError(reason)
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                raise ValueError("TRUNCATED_BODY")
            request = _strict_loads(raw)
            if route in HEAVY_ROUTES:
                if not _HEAVY_SLOTS.acquire(timeout=HEAVY_WAIT_SECONDS):
                    status, reason = 503, "MATH_BUSY"
                    raise ValueError(reason)
                try:
                    body = handler(request)
                finally:
                    _HEAVY_SLOTS.release()
            else:
                body = handler(request)
        except (ValueError, TypeError, ArithmeticError, UnicodeError, RecursionError) as exc:
            if status == 200:
                status = 400
            reason = (str(exc) or type(exc).__name__)[:120]
            body = {"error": "REQUEST_REFUSED", "reason": reason}
        except Exception as exc:
            status, reason = 500, type(exc).__name__
            body = {"error": "MATH_INTERNAL_ERROR"}
        _log("request", route=route, status=status, reason=reason,
             ms=round((time.monotonic() - started) * 1000, 2))
        return self._send(status, body)


def make_server(token, host="127.0.0.1", port=18780):
    if host not in LOOPBACK:
        raise ValueError("Math service binds loopback only")
    if type(token) is not str or not 32 <= len(token) <= 256 or not token.isascii() or not token.isprintable():
        raise ValueError("MATH_SERVICE_TOKEN must be 32..256 printable ASCII characters")
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.token = token
    return server


def main(argv=None):
    raw_port = os.environ.get("MATH_SERVICE_PORT", "18780")
    if not (raw_port.isascii() and raw_port.isdigit() and 1 <= int(raw_port) <= 65535):
        raise SystemExit("MATH_SERVICE_PORT must be an integer 1..65535")
    try:
        server = make_server(os.environ.get("MATH_SERVICE_TOKEN", ""),
                             os.environ.get("MATH_SERVICE_HOST", "127.0.0.1"), int(raw_port))
    except ValueError as exc:
        raise SystemExit(str(exc))
    _log("listening", host=server.server_address[0], port=server.server_address[1], version=_version())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        _log("stopped")


if __name__ == "__main__":
    main()
