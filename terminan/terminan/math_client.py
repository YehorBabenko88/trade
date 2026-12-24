"""Terminan's only way to reach Math: the versioned Math service HTTP API.

Terminan never imports Math modules. Configure ``TERMINAN_MATH_URL``
(``http://127.0.0.1:18780`` by default) and ``TERMINAN_MATH_TOKEN`` (the Math
service token). Bad input is reported as ``ValueError`` (HTTP 400, the same
exception the Math kernels raise); a missing or failing service as
``MathUnavailable``. Tokens are sent only to the Math service and never
returned or logged.
"""
from __future__ import annotations

import http.client
import json
import os
import time
import types
from decimal import Decimal
from urllib.parse import urlsplit
from .http_budget import exchange

API = "math.service.v1"
KERNEL_CALL = "math.kernel.call.v1"
KERNEL_RESULT = "math.kernel.result.v1"
SESSION_SCHEMA = "math.paper.session.v1"
LEVELS_ABI = "math.market.levels.binary64.v1"
STREAM_ABI = "math.market.orderflow.stream.v1"
TIMEOUT_SECONDS = 15
MAX_RESPONSE_BYTES = 16 << 20
MAX_DEPTH = 32


class MathUnavailable(RuntimeError):
    """The Math service is not configured, not reachable or failed."""


class MathBusy(MathUnavailable):
    """Math refused a CPU-heavy call with 503 ``MATH_BUSY`` (all heavy slots taken).

    The service is up; the request was refused before its handler ran, so it
    is safe to repeat. ``request`` retries it a bounded number of times and
    then raises this, which callers surface as ``MATH_BUSY`` instead of
    reporting Math as down (and the view breaker does not trip on it).
    """


# 503 MATH_BUSY: retried after these pauses (seconds), within the caller's deadline.
BUSY_BACKOFF_SECONDS = (0.25, 0.75)


def endpoint():
    raw = os.environ.get("TERMINAN_MATH_URL", "http://127.0.0.1:18780").strip()
    parts = urlsplit(raw)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username
            or parts.password or parts.query or parts.fragment):
        raise MathUnavailable("TERMINAN_MATH_URL must be http(s)://host[:port][/path]")
    try:
        port = parts.port
    except ValueError:
        raise MathUnavailable("invalid TERMINAN_MATH_URL port") from None
    if parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        # The token must never cross a network in clear text.
        raise MathUnavailable("plain-http TERMINAN_MATH_URL must be loopback; use https")
    return parts.scheme, parts.hostname, port, parts.path.rstrip("/")


# -- typed JSON codec (wire format of math.kernel.call.v1) ------------------
def encode(value, depth=0):
    if depth > MAX_DEPTH:
        raise ValueError("value too deep for Math call")
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float:
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("non-finite float")
        return value
    if isinstance(value, Decimal):
        return {"$d": str(value)}
    if isinstance(value, (tuple, types.GeneratorType)) or type(value).__name__ == "map":
        return {"$t": [encode(item, depth + 1) for item in value]}
    if isinstance(value, list):
        return [encode(item, depth + 1) for item in value]
    if isinstance(value, dict):
        return {"$m": [[encode(k, depth + 1), encode(v, depth + 1)] for k, v in value.items()]}
    raise ValueError("unsupported value for Math call: " + type(value).__name__)


def decode(value, depth=0):
    if depth > MAX_DEPTH:
        raise MathUnavailable("Math response too deep")
    if value is None or type(value) in (bool, int, str, float):
        return value
    if type(value) is list:
        return [decode(item, depth + 1) for item in value]
    if type(value) is dict and len(value) == 1:
        (tag, inner), = value.items()
        if tag == "$d" and type(inner) is str:
            return Decimal(inner)
        if tag == "$t" and type(inner) is list:
            return tuple(decode(item, depth + 1) for item in inner)
        if tag == "$m" and type(inner) is list:
            out = {}
            for pair in inner:
                if type(pair) is not list or len(pair) != 2:
                    raise MathUnavailable("invalid Math map entry")
                out[decode(pair[0], depth + 1)] = decode(pair[1], depth + 1)
            return out
    raise MathUnavailable("invalid Math typed value")


def _loads(raw):
    def pairs(items):
        out = {}
        for key, item in items:
            if key in out:
                raise ValueError("duplicate key")
            out[key] = item
        return out

    def constant(_):
        raise ValueError("non-finite number")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)


def _busy(status, result):
    return status == 503 and type(result) is dict and result.get("reason") == "MATH_BUSY"


def request(method, path, payload=None, timeout_seconds=TIMEOUT_SECONDS):
    """One Math call; a 503 ``MATH_BUSY`` is retried with backoff, then raised as ``MathBusy``."""
    from . import data
    for pause in BUSY_BACKOFF_SECONDS + (None,):
        try:
            return _request_once(method, path, payload, timeout_seconds)
        except MathBusy:
            left = data._remaining()
            if pause is None or (left is not None and left <= pause + 0.1):
                raise
            time.sleep(pause)


def _request_once(method, path, payload=None, timeout_seconds=TIMEOUT_SECONDS):
    scheme, host, port, base = endpoint()
    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    from . import data  # overall deadline of the calling view, if any
    try:
        timeout = data.request_timeout(timeout_seconds)
    except data.DeadlineExceeded:
        raise MathUnavailable("overall deadline exceeded") from None
    conn = cls(host, port, timeout=timeout)
    headers = {"Accept": "application/json", "Connection": "close",
               "x-math-token": os.environ.get("TERMINAN_MATH_TOKEN", "")}
    body = None
    if payload is not None:
        body = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        response,raw=exchange(conn,method,base+path,body=body,headers=headers,timeout=timeout,max_bytes=MAX_RESPONSE_BYTES)
        status = response.status
    except (OSError, http.client.HTTPException) as exc:
        raise MathUnavailable(type(exc).__name__) from None
    finally:
        conn.close()
    if len(raw) > MAX_RESPONSE_BYTES:
        raise MathUnavailable("Math response too large")
    try:
        result = _loads(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise MathUnavailable("Math response is not strict JSON") from None
    if status == 400 or status == 413:
        reason = result.get("reason") if type(result) is dict else None
        raise ValueError(reason if type(reason) is str else "Math refused the request")
    if _busy(status, result):
        raise MathBusy("MATH_BUSY")
    if status != 200:
        raise MathUnavailable(f"Math answered HTTP {status}")
    if type(result) is not dict or result.get("execution_authority", False) is not False:
        raise MathUnavailable("Math response not admitted")
    return result


def health():
    result = request("GET", "/math/v1/health")
    if result.get("api") != API:
        raise MathUnavailable("unexpected Math API version")
    return result


def kernel(name, *args, **kwargs):
    result = request("POST", "/math/v1/kernel", {
        "schema": KERNEL_CALL, "kernel": name,
        "args": [encode(a) for a in args],
        "kwargs": {k: encode(v) for k, v in kwargs.items()}})
    if result.get("schema") != KERNEL_RESULT or result.get("kernel") != name:
        raise MathUnavailable("Math kernel result not admitted")
    return decode(result.get("value"))


def compute(batch):
    return request("POST", "/math/v1/compute", batch)


def paper_replay(replay):
    return request("POST", "/math/v1/paper/replay", replay)


GEOMETRY_ANALYZE = "math.geometry.analyze.v1"
GEOMETRY_RESULT = "math.geometry.analyze.result.v1"
GEOMETRY_RESULTS = "math.geometry.results.v1"


def _research_only(result):
    # Geometry is a research diagnostic: refuse anything claiming authority.
    if (result.get("label") != "RESEARCH_DIAGNOSTIC" or result.get("decision_use") != "FORBIDDEN"
            or result.get("trading_authorized") is not False):
        raise MathUnavailable("Math geometry response not admitted")
    return result


def geometry_analyze(history, params=None, end_ms=None, background=None):
    """One causal window analysed by Math, plus earlier windows queued in Math's background."""
    payload = {"schema": GEOMETRY_ANALYZE, "history": history}
    if params:
        payload["params"] = params
    if end_ms is not None:
        payload["end_ms"] = end_ms
    if background:
        payload["background"] = background
    result = request("POST", "/math/v1/geometry/analyze", payload)
    if result.get("schema") != GEOMETRY_RESULT or type(result.get("result")) is not dict:
        raise MathUnavailable("Math geometry result not admitted")
    return _research_only(result)


def geometry_results(symbol, end_ms=None, params=None):
    """Precomputed geometry results from Math's cache (no computation)."""
    payload = {"schema": GEOMETRY_RESULTS, "symbol": symbol}
    if params:
        payload["params"] = params
    if end_ms is not None:
        payload["end_ms"] = end_ms
    result = request("POST", "/math/v1/geometry/results", payload)
    if result.get("schema") != GEOMETRY_RESULTS or result.get("symbol") != symbol:
        raise MathUnavailable("Math geometry results not admitted")
    return _research_only(result)


LAB_TIMEOUT_SECONDS = 60
LAB_ROUTES = {
    "compose": ("/math/v1/geometry/compose", "math.geometry.compose.v1", "math.geometry.compose.result.v1"),
    "hypothesis_test": ("/math/v1/geometry/hypothesis/test", "math.geometry.hypothesis.test.v1",
                        "math.geometry.hypothesis.test.result.v1"),
    "validate": ("/math/v1/geometry/hypothesis/validate", "math.geometry.hypothesis.validate.v1",
                 "math.geometry.hypothesis.validate.result.v1"),
    "fantasize": ("/math/v1/geometry/fantasize", "math.geometry.fantasize.v1", "math.geometry.fantasize.result.v1"),
    "brief": ("/math/v1/geometry/lab/brief", "math.geometry.lab.brief.v1", "math.geometry.lab.brief.result.v1"),
}


def lab(kind, payload):
    """One research-lab call (region ops, hypothesis tests, DSL validation,
    local fantasizing, the Claude brief). Results must be research only."""
    path, schema, result_schema = LAB_ROUTES[kind]
    result = request("POST", path, {**payload, "schema": schema}, timeout_seconds=LAB_TIMEOUT_SECONDS)
    if result.get("schema") != result_schema or result.get("qualified") is not False:
        raise MathUnavailable("Math lab result not admitted")
    return _research_only(result)


def paper_session(payload):
    return request("POST", "/math/v1/paper/session", {"schema": SESSION_SCHEMA, **payload})


def _kernel(name):
    def call(*args, **kwargs):
        return kernel(name, *args, **kwargs)
    call.__name__ = call.__qualname__ = name
    call.__doc__ = f"Math kernel {name!r} via the Math service."
    return call


price_bucket = _kernel("price_bucket")
volume_profile_poc = _kernel("volume_profile_poc")
executed_volume_delta = _kernel("executed_volume_delta")
wall_notional = _kernel("wall_notional")
untouched_decimal_levels = _kernel("untouched_decimal_levels")
flow_window_metrics = _kernel("flow_window_metrics")
wall_turnover_ratios = _kernel("wall_turnover_ratios")
tape_velocity_metrics = _kernel("tape_velocity_metrics")
orderflow_volume_metrics = _kernel("orderflow_volume_metrics")
large_liquidity_levels = _kernel("large_liquidity_levels")
untouched_timeframe_levels = _kernel("untouched_timeframe_levels")


def aggregate_orderflow_stream(rows, **kwargs):
    # The service needs a finite body; materialize the caller's rows once.
    return kernel("aggregate_orderflow_stream", list(rows), **kwargs)
