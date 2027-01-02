"""Read-only client of Grid's /market/v1 API.

Terminan opens no other module's database. Market data, fleet telemetry and
Math/Grid backtest results all come from Grid over HTTP:

- ``TERMINAN_GRID_URL``: Grid coordinator base URL, e.g. ``http://127.0.0.1:8000``.
- ``TERMINAN_GRID_TOKEN``: Grid's read-only token (``GRID_READ_TOKEN``, sent as
  ``x-grid-token``) for every read.
- ``TERMINAN_GRID_OPERATOR_TOKEN``: Grid's operator token (``GRID_OPERATOR_TOKEN``),
  sent only on the operator control POSTs (see :mod:`terminan.control`). Unset,
  those POSTs use ``TERMINAN_GRID_TOKEN`` (older configurations).

Without ``TERMINAN_GRID_URL`` every reader returns no data and the status
says ``NOT_CONFIGURED``.
"""
import http.client
import json
import math
import os
import re
import threading
import time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode, urlsplit
from .http_budget import exchange

SYMBOL = re.compile(r"^[A-Z0-9]{2,30}$")
TIMEFRAMES = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"}
GRID_API = "grid.market.v1"
GRID_DOCUMENT_SCHEMAS = {
    'series-research':'grid.series.research.v1',
    # Grid sends v2 (per-candle ``quality``) by default, v1 when configured for
    # older Math; Terminan forwards the document to Math, which accepts both.
    "history": ("math.backtest.market-history.v1", "math.backtest.market-history.v2"),
    "observations": "grid.market.observations.v1",
    "paper-input": "grid.paper-input.v1",
    "strategy-journal": "grid.strategy-journal.v1",
    "strategy-journal/trades": "grid.strategy-journal.v1",
    "strategy-journal/patterns": "grid.strategy-journal.v1",
    "strategy-journal/stats": "grid.strategy-journal.v1",
    "strategy-journal/detail": "grid.strategy-journal.v1",
    "strategy-journal/entry-stats": "grid.strategy-journal.v1",
    "strategy-journal/configs": "grid.strategy-journal.v1",
    "strategy-journal/records": "grid.strategy-journal.v1",
    "level-reactions": "grid.level-reactions.v1",
    "news": "grid.news-events.v1",
    "chart-layers": "grid.chart-layers.v1",
}
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
TIMEOUT_SECONDS = 5
INSTRUMENTS_TTL_SECONDS = 300
LEVELS_TTL_SECONDS = 60
BREAKER_SECONDS = 10


class GridUnavailable(Exception):
    """Grid is not configured, unreachable or answered outside the contract."""


class DeadlineExceeded(GridUnavailable):
    """The caller's overall deadline passed before the next request."""


class GridRefused(GridUnavailable):
    """Grid answered a well-formed 400/404/409: the request itself was refused.

    ``status`` is Grid's HTTP status. Grid's error text is never kept.
    """

    def __init__(self, status):
        super().__init__(f"Grid refused with HTTP {status}")
        self.status = status


def validate(symbol, timeframe="1m"):
    if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol) or timeframe not in TIMEFRAMES:
        raise ValueError("invalid symbol or timeframe")


_local = threading.local()
_cache_lock = threading.Lock()
_caches = {}
_broken = {}


def _remaining():
    """Seconds left of this thread's overall deadline, or None without one."""
    end = getattr(_local, "deadline", None)
    return None if end is None else end - time.monotonic()


def request_timeout(default):
    """Per-request timeout bounded by the thread's deadline; raises when it passed."""
    left = _remaining()
    if left is None:
        return default
    if left <= 0:
        raise DeadlineExceeded("overall deadline exceeded")
    return max(0.05, min(default, left))


@contextmanager
def deadline(seconds):
    """Bound every Grid and Math request made by this thread inside the block."""
    previous = getattr(_local, "deadline", None)
    end = time.monotonic() + seconds
    _local.deadline = end if previous is None else min(previous, end)
    try:
        yield
    finally:
        _local.deadline = previous


def _service_keys():
    return {"grid": ("grid", os.environ.get("TERMINAN_GRID_URL", "").strip()),
            "math": ("math", os.environ.get("TERMINAN_MATH_URL", "http://127.0.0.1:18780").strip())}


@contextmanager
def guarded(seconds):
    """Overall deadline plus a short circuit: for BREAKER_SECONDS after Grid or
    Math was unavailable inside a guarded call, guarded calls fail at once
    instead of waiting for the same timeouts again."""
    from .math_client import MathBusy, MathUnavailable
    keys = _service_keys()
    now = time.monotonic()
    for name, error in (("grid", GridUnavailable), ("math", MathUnavailable)):
        if _broken.get(keys[name], 0) > now:
            raise error(f"{name} recently unavailable")
    try:
        with deadline(seconds):
            yield
    except GridRefused:
        raise
    except MathBusy:
        raise  # Math is up but saturated: not a reason to short-circuit later calls
    except GridUnavailable:
        _broken[keys["grid"]] = time.monotonic() + BREAKER_SECONDS
        raise
    except MathUnavailable:
        _broken[keys["math"]] = time.monotonic() + BREAKER_SECONDS
        raise


def _cache_key(*parts):
    return (os.environ.get("TERMINAN_GRID_URL", "").strip(),
            os.environ.get("TERMINAN_GRID_TOKEN", ""), *parts)


def cached(name, ttl, compute, *parts):
    """Successful results only, per Grid endpoint/token; failures are never cached."""
    key = (name, *_cache_key(*parts))
    now = time.monotonic()
    with _cache_lock:
        hit = _caches.get(key)
    if hit is not None and hit[0] > now:
        return hit[1]
    value = compute()
    with _cache_lock:
        if len(_caches) > 512:
            _caches.clear()
        _caches[key] = (time.monotonic() + ttl, value)
    return value


def reset_caches():
    with _cache_lock:
        _caches.clear()
    _broken.clear()


def grid_endpoint():
    """(scheme, host, port, base_path) from TERMINAN_GRID_URL, or None."""
    raw = os.environ.get("TERMINAN_GRID_URL", "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username or parts.password or parts.query or parts.fragment):
        raise GridUnavailable("TERMINAN_GRID_URL must be http(s)://host[:port][/path]")
    try:
        port = parts.port
    except ValueError:
        raise GridUnavailable("invalid TERMINAN_GRID_URL port") from None
    return parts.scheme, parts.hostname, port, parts.path.rstrip("/")


def _grid_request(method, target, payload=None, max_bytes=MAX_RESPONSE_BYTES, token=None):
    """One coordinator request (system views, control): no redirects, bounded
    size, strict JSON object. ``grid_get`` stays a separate GET-only client
    for the read-only ``/market/v1`` API.

    ``target`` is an absolute Grid path (already quoted). The Grid token is
    sent only to Grid and never returned to callers.
    """
    endpoint = grid_endpoint()
    if endpoint is None:
        raise GridUnavailable("TERMINAN_GRID_URL not set")
    scheme, host, port, base = endpoint
    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    timeout=request_timeout(TIMEOUT_SECONDS)
    conn = cls(host, port, timeout=timeout)
    headers = {"Accept": "application/json", "Connection": "close",
               "x-grid-token": os.environ.get("TERMINAN_GRID_TOKEN", "") if token is None else token}
    body = None
    if payload is not None:
        body = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        response,raw=exchange(conn,method,base+target,body=body,headers=headers,timeout=timeout,max_bytes=max_bytes)
        if response.status in (400, 404, 409, 422):
            raise GridRefused(response.status)
        if response.status != 200:
            raise GridUnavailable(f"Grid answered HTTP {response.status}")
        if len(raw) > max_bytes:
            raise GridUnavailable("Grid response too large")
        result = _decode_response(raw)
    except GridUnavailable:
        raise
    except (OSError, http.client.HTTPException, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise GridUnavailable(type(exc).__name__) from None
    finally:
        conn.close()
    if type(result) is not dict:
        raise GridUnavailable("Grid response is not a JSON object")
    return result


def _drop_endpoint_cache():
    prefix = _cache_key()
    with _cache_lock:
        for key in [k for k in _caches if k[1:1 + len(prefix)] == prefix]:
            del _caches[key]


def grid_get(path, *, wait=TIMEOUT_SECONDS, **params):
    """One GET to Grid's read API. No redirects, bounded size, strict JSON.
    ``wait`` is the timeout in seconds, still bounded by the overall deadline.

    Any failure drops the cached Grid reads of this endpoint, so status and
    tick size are re-read from Grid instead of answering from a stale cache.
    """
    try:
        endpoint = grid_endpoint()
        if endpoint is None:
            raise GridUnavailable("TERMINAN_GRID_URL not set")
        scheme, host, port, base = endpoint
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        timeout=request_timeout(wait)
        conn = cls(host, port, timeout=timeout)
        target = base + "/market/v1/" + path + ("?" + urlencode(params) if params else "")
        try:
            response,raw=exchange(conn,"GET",target,timeout=timeout,max_bytes=MAX_RESPONSE_BYTES,headers={
                "Accept": "application/json", "Connection": "close",
                "x-grid-token": os.environ.get("TERMINAN_GRID_TOKEN", "")})
            if response.status != 200:
                raise GridUnavailable(f"Grid answered HTTP {response.status}")
            if len(raw) > MAX_RESPONSE_BYTES:
                raise GridUnavailable("Grid response too large")
            body = _decode_response(raw)
        except (OSError, http.client.HTTPException, UnicodeDecodeError, ValueError, RecursionError) as exc:
            left = _remaining()
            if left is not None and left < 0.1:  # the bounded timeout ran out
                raise DeadlineExceeded("overall deadline exceeded") from None
            raise GridUnavailable(type(exc).__name__) from None
        finally:
            conn.close()
        schema = GRID_DOCUMENT_SCHEMAS.get(path)
        identity_key, identity = ("schema", schema) if schema is not None else ("api", GRID_API)
        accepted = identity if isinstance(identity, tuple) else (identity,)
        if type(body) is not dict or body.get(identity_key) not in accepted:
            raise GridUnavailable("unexpected Grid API version")
        return body
    except GridUnavailable:
        _drop_endpoint_cache()
        raise


class OperatorTokenMissing(Exception):
    """``TERMINAN_GRID_OPERATOR_TOKEN`` is not set: operator actions are refused
    locally with 403 ``OPERATOR_TOKEN_NOT_CONFIGURED`` (audit T-2) instead of
    sending the read token, which Grid answers 401 ("Grid unavailable")."""

    code = "OPERATOR_TOKEN_NOT_CONFIGURED"


def operator_token():
    """Grid token for operator POSTs; raises :class:`OperatorTokenMissing` when unset."""
    token = os.environ.get("TERMINAN_GRID_OPERATOR_TOKEN", "").strip()
    if not token:
        raise OperatorTokenMissing(OperatorTokenMissing.code)
    return token


def grid_call(method, path, payload=None, max_bytes=MAX_RESPONSE_BYTES, token=None, **params):
    """GET/POST one Grid coordinator route outside ``/market/v1``.

    Used for system views and operator control. ``path`` must be an absolute,
    already-validated Grid path. Raises :class:`GridRefused` for 400/404/409/422.
    """
    if method not in ("GET", "POST") or not path.startswith("/") or "?" in path:
        raise ValueError("invalid Grid call")
    target = path + ("?" + urlencode(params) if params else "")
    return _grid_request(method, target, payload if method == "POST" else None, max_bytes, token)


def _reject_constant(_value):
    raise ValueError("non-finite number in Grid response")


def _decode_response(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key in Grid response")
            result[key] = value
        return result

    def finite(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("non-finite number in Grid response")
        return number

    document = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                          parse_float=finite, parse_constant=_reject_constant)
    # Limit nesting independently of the Python decoder's recursion behavior.
    pending = [(document, 0)]
    while pending:
        value, depth = pending.pop()
        if depth > 128:
            raise ValueError("excessive nesting in Grid response")
        if isinstance(value, dict):
            pending.extend((child, depth + 1) for child in value.values())
        elif isinstance(value, list):
            pending.extend((child, depth + 1) for child in value)
    return document


def _list(body, key):
    value = body.get(key)
    if type(value) is not list:
        raise GridUnavailable(f"Grid response has no {key} list")
    return value


def _instrument_rows():
    """Grid's instrument list, cached for INSTRUMENTS_TTL_SECONDS (it changes rarely)."""
    return cached("instruments", INSTRUMENTS_TTL_SECONDS,
                  lambda: _list(grid_get("instruments"), "instruments"))


def instruments():
    if grid_endpoint() is None:
        return []
    rows = _instrument_rows()
    return [r["symbol"] for r in rows if type(r) is dict and SYMBOL.fullmatch(str(r.get("symbol", "")))]


def tick_size(symbol):
    for r in _instrument_rows():
        if type(r) is dict and r.get("symbol") == symbol:
            try:
                value = Decimal(str(r.get("tick_size")))
            except InvalidOperation:
                return 0
            return float(value) if value.is_finite() and value > 0 else 0
    return 0


def candles(symbol, timeframe="1m", limit=300, poc=True, end_ms=None, wait=None):
    """``poc=False`` asks Grid to skip the footprint profiles (``poc=0``).
    ``end_ms`` pages back through stored history (the chart's scroll)."""
    validate(symbol, timeframe)
    if grid_endpoint() is None:
        return []
    limit = max(1, min(int(limit), 1000))
    params = {"symbol": symbol, "timeframe": timeframe, "limit": limit}
    if not poc:
        params["poc"] = 0
    if end_ms is not None:
        if type(end_ms) is not int or not 0 <= end_ms <= 253402300799999:
            raise ValueError("invalid end_ms")
        params["end_ms"] = end_ms
    if wait is not None:
        params["wait"] = wait
    body = grid_get("candles", **params)
    return _list(body, "candles")


def footprint(symbol, minutes=60):
    """Footprint of the last ``minutes`` summed per price, highest price first.

    Grid anchors the window to its newest stored minute, which may be old: each
    row keeps ``t``, the newest minute (UTC ms) that contributed to it, so the
    UI can say as of when the data is.
    """
    validate(symbol)
    if grid_endpoint() is None:
        return []
    minutes = max(1, min(int(minutes), 240))
    levels = {}
    for r in _list(grid_get("footprint", symbol=symbol, minutes=minutes, group_by_price="true", wait=8), "rows"):
        try:
            price = Decimal(r["price"])
            buy, sell = Decimal(r["buy_v"]), Decimal(r["sell_v"])
        except (KeyError, TypeError, InvalidOperation):
            continue
        if not (price.is_finite() and buy.is_finite() and sell.is_finite()):
            continue
        total = levels.setdefault(price, [Decimal(0), Decimal(0), None])
        total[0] += buy
        total[1] += sell
        t = r.get("t")
        if type(t) is int and t >= 0 and (total[2] is None or t > total[2]):
            total[2] = t
    out = []
    for p, (b, s, t) in sorted(levels.items(), reverse=True):
        row = {"price": str(p), "buy": str(b), "sell": str(s), "delta": str(b - s)}
        if t is not None:
            row["t"] = t
        out.append(row)
    return out


def research(symbol, limit=50):
    validate(symbol)
    if grid_endpoint() is None:
        return []
    body = grid_get("research", symbol=symbol, limit=max(1, min(int(limit), 200)))
    return [dict(run_id=r.get("run_id"), strategy=r.get("strategy_id"),
                 version=r.get("strategy_version"), created_at=r.get("created_at"),
                 metrics=r.get("metrics"))
            for r in _list(body, "results") if type(r) is dict]


def nodes():
    if grid_endpoint() is None:
        return []
    return [r for r in _list(grid_get("nodes"), "nodes") if type(r) is dict]

def strategy_journal(symbol, part=None, strategy="legacy_grid", **params):
    """Entries and exits of one simulated strategy over the whole history (Grid)."""
    validate(symbol)
    if strategy not in JOURNAL_STRATEGIES:
        raise ValueError("invalid strategy")
    if grid_endpoint() is None:
        return {"configured": False, "symbol": symbol}
    if part in ("trades", "stats") and not VARIANT.fullmatch(str(params.get("variant") or "")):
        raise ValueError("invalid variant")
    path = "strategy-journal" + ("/" + part if part else "")
    # Totals over millions of trades take Grid several seconds when they are not cached there.
    return grid_get(path, wait=TIMEOUT_SECONDS if part in ("trades", "patterns") else 20, symbol=symbol, strategy=strategy,
                    **{k: v for k, v in params.items() if v is not None})


def account_rating(symbol):
    """The accounts of 1,000 USDT of all settings (Grid, one record counted by the math side)."""
    validate(symbol)
    if grid_endpoint() is None:
        return {"configured": False, "symbol": symbol, "trading_authorized": False}
    return grid_get("strategy-journal/configs", wait=20, symbol=symbol, strategy="every_trade", name="RATING")


def designed(symbol):
    """The built strategies with their portfolio: one record."""
    validate(symbol)
    if grid_endpoint() is None:
        return {"configured": False, "symbol": symbol, "trading_authorized": False}
    return grid_get("strategy-journal/configs", wait=20, symbol=symbol, strategy="designed_strategies", name="PORTFOLIO")


def globe(symbol, layer=None):
    """The globe of knowledge: everything common, or the points of one field of mathematics."""
    validate(symbol)
    if layer is not None and not re.fullmatch(r"[A-Z0-9_]{1,40}", layer):
        raise ValueError("invalid layer")
    if grid_endpoint() is None:
        return {"configured": False, "symbol": symbol, "trading_authorized": False}
    return grid_get("strategy-journal/configs", wait=20, symbol=symbol, strategy="knowledge_globe", name=f"LAYER:{layer}" if layer else "GLOBE")


def level_reactions(symbol, horizon=60):
    validate(symbol)
    if grid_endpoint() is None:
        return {"configured": False, "symbol": symbol, "rows": []}
    return grid_get("level-reactions", symbol=symbol, horizon=horizon)


def news(start_ms, end_ms, bucket_ms):
    """Surges of news by candle (Grid, from GDELT): display only."""
    if None in (start_ms, end_ms, bucket_ms):
        raise ValueError("invalid window")
    if grid_endpoint() is None:
        return {"configured": False, "events": [], "trading_authorized": False}
    return grid_get("news", start_ms=start_ms, end_ms=end_ms, bucket_ms=bucket_ms)


VARIANT = re.compile(r"[A-Z0-9_]{1,40}")
JOURNAL_STRATEGIES = ("legacy_grid", "volatility_harvest", "density_bounce", "poc_reversion", "book_tape_scalp",
                      "strategy_audit", "untouched_levels", "second_scalper", "level_situations", "grid_baskets", "neural_walk", "math_hypotheses",
                      "moving_exits", "learned_filter", "smart_money", "known_methods",
                      "footprint_scalp", "flow_scalp", "level_liquidation", "trader_rules", "winners_losers", "hedge_pairs", "auto_search",
                      "tape_patterns", "market_models", "phase_sphere", "more_methods", "price_action", "accounts",
                      "news_trading", "conductor", "economy_trading", "chaos_trading", "quantum_trading", "channel_sweep", "pattern_timeframes", "designed_strategies")
MINUTE_MS = 60_000
FRONTIER_REASON = re.compile(r"^[a-z0-9_]{1,64}$")


def _readiness_report(symbol, end_ms=None):
    """Math's data-completeness report for the 60 closed minutes ending at ``end_ms``."""
    from . import math_client
    params = {"symbol": symbol, "minutes": 60}
    if end_ms is not None:
        params["end_ms"] = end_ms
    history = grid_get('history', **params)
    result = math_client.request('POST', '/math/v1/data/readiness',
                                 {'schema': 'math.data.readiness.v1', 'history': history})
    if result.get('schema') != 'math.data.readiness.result.v1' or result.get('symbol') != symbol:
        raise GridUnavailable('invalid completeness report')
    return result


def _ready(report):
    strategies = report.get('strategies')
    return type(strategies) is list and any(type(s) is dict and s.get('ready') is True for s in strategies)


def strategy_readiness(symbol, end_ms=None):
    """Math readiness of the live hour, plus the last analyzed history hour when live is not ready.

    The top-level report is always the one for the requested window (``window``
    ``live`` by default, ``history`` for an explicit ``end_ms``): consumers that
    gate on readiness, such as cluster acceptance, keep reading the live window.
    The history report is a separate, labelled entry under ``history`` and never
    makes the live window ready.
    """
    validate(symbol)
    if end_ms is not None:
        if type(end_ms) is not int or end_ms < 0 or end_ms % MINUTE_MS:
            raise ValueError("end_ms must be a minute-aligned UTC millisecond timestamp")
    with guarded(READINESS_DEADLINE_SECONDS):
        if end_ms is not None:
            return {**_readiness_report(symbol, end_ms), 'window': 'history'}
        live = {**_readiness_report(symbol), 'window': 'live'}
        live['history'] = None if _ready(live) else _history_readiness(symbol, live.get('end_ms'))
        return live


READINESS_DEADLINE_SECONDS = 15


def _history_readiness(symbol, live_end_ms):
    """The most recent fully analyzed hour, or why it cannot be evaluated."""
    from . import math_client
    out = {'window': 'history', 'state': 'NOT_ANALYZED', 'analyzed_through': None,
           'frontier_reason': None, 'report': None}
    try:
        rows = history_analysis(symbol)
    except DeadlineExceeded:
        return {**out, 'state': 'DEADLINE_EXCEEDED'}
    except GridUnavailable:
        return {**out, 'state': 'GRID_UNAVAILABLE'}
    row = next((r for r in rows if r['symbol'] == symbol and r['analyzed_through'] is not None), None)
    if row is None:
        return out
    end = row['analyzed_through'] // MINUTE_MS * MINUTE_MS
    out.update(analyzed_through=row['analyzed_through'], frontier_reason=row['frontier_reason'], end_ms=end)
    if type(live_end_ms) is int and end >= live_end_ms:
        # Analysis has caught up with the live window: nothing older to show.
        return {**out, 'state': 'SAME_AS_LIVE'}
    try:
        report = _readiness_report(symbol, end)
    except DeadlineExceeded:
        return {**out, 'state': 'DEADLINE_EXCEEDED'}
    except GridRefused:
        return {**out, 'state': 'GRID_REFUSED'}
    except GridUnavailable:
        return {**out, 'state': 'GRID_UNAVAILABLE'}
    except math_client.MathUnavailable:
        left = _remaining()
        return {**out, 'state': 'DEADLINE_EXCEEDED' if left is not None and left <= 0 else 'MATH_UNAVAILABLE'}
    except ValueError:
        return {**out, 'state': 'MATH_REFUSED'}
    return {**out, 'state': 'EVALUATED', 'report': report}


GEOMETRY_SCHEMA = "terminan.geometry.v1"
GEOMETRY_HISTORY_MINUTES = 240   # Grid's /market/v1/history maximum
GEOMETRY_BACKGROUND = {"windows": 24, "step_minutes": 5}
GEOMETRY_DEADLINE_SECONDS = 20
GEOMETRY_TTL_SECONDS = 30


def _geometry_view(symbol, body, source):
    result = body.get("result")
    if type(result) is not dict or result.get("symbol") != symbol:
        from .math_client import MathUnavailable
        raise MathUnavailable("Math geometry result for another symbol")
    available = body.get("available")
    return {"schema": GEOMETRY_SCHEMA, "symbol": symbol, "source": source,
            "label": "RESEARCH_DIAGNOSTIC", "decision_use": "FORBIDDEN",
            "cache": body.get("cache"), "background": body.get("background"),
            "available": [t for t in available if type(t) is int] if type(available) is list else [],
            "result": result}


def geometry(symbol, end_ms=None):
    """Research geometry of the window ending at ``end_ms`` (default: Grid's
    last closed minute), computed by Math.

    With ``end_ms`` Math's background cache is read first; only on a miss is
    the 240-minute history fetched from Grid and analysed, which also queues
    the earlier windows in Math's background runner. Labelled
    RESEARCH_DIAGNOSTIC: nothing in Terminan feeds it into paper, readiness
    or acceptance.
    """
    from . import math_client
    validate(symbol)
    if end_ms is not None and (type(end_ms) is not int or end_ms < 0 or end_ms % MINUTE_MS):
        raise ValueError("end_ms must be a minute-aligned UTC millisecond timestamp")
    if grid_endpoint() is None:
        return {"schema": GEOMETRY_SCHEMA, "symbol": symbol, "state": "NOT_CONFIGURED", "result": None,
                "available": [], "label": "RESEARCH_DIAGNOSTIC", "decision_use": "FORBIDDEN"}

    def compute():
        with guarded(GEOMETRY_DEADLINE_SECONDS):
            if end_ms is not None:
                cached_body = math_client.geometry_results(symbol, end_ms)
                if cached_body.get("state") == "READY" and type(cached_body.get("result")) is dict:
                    return _geometry_view(symbol, cached_body, "MATH_BACKGROUND_CACHE")
            params = {"symbol": symbol, "minutes": GEOMETRY_HISTORY_MINUTES}
            if end_ms is not None:
                params["end_ms"] = end_ms
            history = grid_get("history", **params)
            body = math_client.geometry_analyze(history, background=GEOMETRY_BACKGROUND)
            return _geometry_view(symbol, body, "MATH_ANALYZE")

    if end_ms is not None:
        return compute()
    return cached("geometry", GEOMETRY_TTL_SECONDS, compute, symbol)


def series_research(symbol):
    validate(symbol)
    body=grid_get('series-research',symbol=symbol)
    result=body.get('result')
    if result is not None and (type(result) is not dict or result.get('schema')!='math.series.composition.result.v1'
                               or result.get('execution_authority') is not False
                               or result.get('trading_authorized') is not False or result.get('qualified') is not False):
        raise GridUnavailable('invalid research composition')
    return body


def history_analysis(symbol=None):
    """Grid's history-analysis progress per symbol (validated, unknown fields dropped)."""
    if symbol is not None:
        validate(symbol)
    if grid_endpoint() is None:
        return []
    params = {} if symbol is None else {"symbol": symbol}
    out = []
    for r in _list(grid_get("history-analysis", **params), "rows"):
        if type(r) is not dict or not SYMBOL.fullmatch(str(r.get("symbol", ""))):
            raise GridUnavailable("invalid history-analysis row")
        stamps = {}
        for key in ("analyzed_through", "frontier", "updated_at"):
            value = r.get(key)
            if value is not None and (type(value) is not int or value < 0):
                raise GridUnavailable("invalid history-analysis time")
            stamps[key] = value
        minutes = r.get("minutes")
        if type(minutes) is not int or minutes < 0:
            raise GridUnavailable("invalid history-analysis minutes")
        reason = r.get("frontier_reason")
        out.append({"symbol": r["symbol"], **stamps, "minutes": minutes,
                    "frontier_reason": reason if type(reason) is str and FRONTIER_REASON.fullmatch(reason) else None})
    return out


def volume_profile(symbol, days=7):
    """Daily POC / VAH / VAL of the last ``days`` compacted days, newest first."""
    validate(symbol)
    if grid_endpoint() is None:
        return []
    days = max(1, min(int(days), 90))
    out = []
    for r in _list(grid_get("volume-profile", symbol=symbol, days=days), "days"):
        if type(r) is not dict or type(r.get("day")) is not str or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", r["day"]):
            raise GridUnavailable("invalid volume-profile day")
        level = {"day": r["day"], "stale": r.get("stale") is True}
        for key in ("poc", "vah", "val", "v"):
            value = r.get(key)
            try:
                number = None if value is None else Decimal(str(value))
            except InvalidOperation:
                raise GridUnavailable("invalid volume-profile number") from None
            if number is not None and (type(value) is not str or not number.is_finite() or number < 0):
                raise GridUnavailable("invalid volume-profile number")
            level[key] = None if number is None else str(number)
        out.append(level)
    return out[:days]


COVERAGE=('CONTINUOUS','GAP','UNKNOWN')


def capture_verdict(body):
    """Grid's capture-continuity verdict, reduced to known fields.

    CONTINUOUS means the collector's own capture had no break, not that the
    exchange delivered every execution.
    """
    coverage=body.get('coverage')
    if coverage not in COVERAGE:raise GridUnavailable('invalid coverage')
    capture=body.get('capture') if type(body.get('capture')) is dict else {}
    reason=capture.get('reason')
    until=capture.get('covered_until_ms')
    if coverage=='CONTINUOUS' and (type(until) is not int or until<0):raise GridUnavailable('invalid coverage')
    return coverage,{'reason':reason if type(reason) is str and len(reason)<=64 else None,
                     'covered_until_ms':until if coverage=='CONTINUOUS' else None}


def paper_input(symbol):
    validate(symbol)
    body=grid_get('paper-input',symbol=symbol)
    if (type(body) is not dict or body.get('schema')!='grid.paper-input.v1'
            or body.get('execution_authority') is not False):
        raise GridUnavailable('invalid paper input contract')
    coverage,capture=capture_verdict(body)
    request=body.get('request')
    if type(request) is not dict or request.get('schema')!='terminan.paper.replay.v1':
        raise GridUnavailable('invalid replay contract')
    events=request.get('events')
    if coverage=='CONTINUOUS' and type(events) is list and any(type(e) is dict and e.get('kind')=='gap' for e in events):
        raise GridUnavailable('continuous input with a gap')
    return {**body,'coverage':coverage,'capture':capture}


OBSERVATION_DEPTH=50      # levels per side served by default (Grid stores the top 50)
MAX_OBSERVATION_DEPTH=200 # hard bound of the depth parameter and of a Grid book side
MAX_OBSERVATION_SECONDS=600


def instrument_tick(symbol):
    """The instrument's tick size from Grid's instrument list as text, or None.

    The DOM ladder builds its price grid from it instead of guessing the step
    from gaps between book prices. A failed instrument read is not fatal here.
    """
    try:rows=_instrument_rows()
    except GridUnavailable:return None
    for r in rows:
        if type(r) is dict and r.get('symbol')==symbol:
            value=r.get('tick_size')
            if type(value) not in (str,int,float) or type(value) is bool:return None
            try:number=Decimal(str(value))
            except InvalidOperation:return None
            return str(number.normalize()) if number.is_finite() and number>0 else None
    return None


def observations(symbol,depth=OBSERVATION_DEPTH,seconds=60):
    """Grid's persisted book and tape: ``depth`` levels per side (1..200), trades of the last ``seconds`` (1..600)."""
    validate(symbol)
    if type(depth) is not int or not 1<=depth<=MAX_OBSERVATION_DEPTH:raise ValueError('invalid depth')
    if type(seconds) is not int or not 1<=seconds<=MAX_OBSERVATION_SECONDS:raise ValueError('invalid seconds')
    if grid_endpoint() is None:return {'state':'NOT_CONFIGURED','symbol':symbol,'book':None,'trades':[],'coverage':'UNKNOWN','capture':{'reason':None,'covered_until_ms':None},'depth':depth,'tick_size':None}
    body=grid_get('observations',symbol=symbol,seconds=seconds)
    if body.get('schema')!='grid.market.observations.v1' or body.get('symbol')!=symbol or body.get('execution_authority') is not False:
        raise GridUnavailable('invalid observations contract')
    coverage,capture=capture_verdict({**body,'coverage':body.get('coverage','UNKNOWN')})
    def positive(value):
        if type(value) not in (str,int,float):raise GridUnavailable('invalid market number')
        try:number=Decimal(str(value))
        except InvalidOperation:raise GridUnavailable('invalid market number') from None
        if not number.is_finite() or number<=0:raise GridUnavailable('invalid market number')
        return str(number)
    def stamp(value):
        if type(value) is not int or value<0:raise GridUnavailable('invalid event time')
        return value
    def age(key):
        # Ages are measured by Grid's clock, so a skewed browser clock cannot
        # make a stale book look fresh (or a fresh one stale).
        value=body.get(key)
        if value is None:return None
        if type(value) is not int or value<0:raise GridUnavailable('invalid age')
        return value
    # A malformed row (level or execution) is dropped and counted; it no
    # longer blanks the whole book or tape. The envelope stays strict.
    dropped_levels=dropped_trades=0
    book=body.get('book');out=None
    if book is not None:
        if type(book) is not dict:raise GridUnavailable('invalid book')
        out={'t':stamp(book.get('t'))}
        for side in ('bids','asks'):
            levels=book.get(side)
            if type(levels) is not list or len(levels)>MAX_OBSERVATION_DEPTH:raise GridUnavailable('invalid depth')
            out[side]=[]
            for level in levels:
                try:
                    if type(level) not in (tuple,list) or len(level)!=2:raise GridUnavailable('invalid level')
                    out[side].append([positive(level[0]),positive(level[1])])
                except GridUnavailable:
                    dropped_levels+=1
        if out['bids'] and out['asks'] and max(Decimal(x[0]) for x in out['bids'])>=min(Decimal(x[0]) for x in out['asks']):raise GridUnavailable('crossed book')
        # Best levels first whatever Grid's order, then the requested depth.
        out['bids']=sorted(out['bids'],key=lambda x:Decimal(x[0]),reverse=True)[:depth]
        out['asks']=sorted(out['asks'],key=lambda x:Decimal(x[0]))[:depth]
    rows=body.get('trades')
    if type(rows) is not list or len(rows)>200:raise GridUnavailable('invalid tape')
    trades=[]
    for row in rows:
        try:
            if type(row) is not dict or type(row.get('id')) is not str or not 1<=len(row['id'])<=128 or row.get('side') not in ('Buy','Sell'):raise GridUnavailable('invalid execution')
            trades.append({'id':row['id'],'t':stamp(row.get('t')),'p':positive(row.get('p')),'v':positive(row.get('v')),'side':row['side']})
        except GridUnavailable:
            dropped_trades+=1
    return {'state':'OBSERVED' if out or trades else 'UNAVAILABLE','symbol':symbol,'book':out,'trades':trades,
            'book_age_ms':age('book_age_ms') if out is not None else None,
            'trades_age_ms':age('trades_age_ms') if trades else None,
            'dropped_levels':dropped_levels,'dropped_trades':dropped_trades,
            'coverage':coverage,'capture':capture,'truncated':body.get('truncated') is True,'execution_authority':False,
            'depth':depth,'tick_size':instrument_tick(symbol)}


def grid_source_status():
    """Whether Grid's read API answers. Never leaks URLs, tokens or errors."""
    status = {"producer": "bybit-cluster-grid", "api": GRID_API,
              "live_l2": False, "execution_authority": False}
    try:
        if grid_endpoint() is None:
            return {**status, "connection": "NOT_CONFIGURED", "instruments": 0}
        # Within INSTRUMENTS_TTL_SECONDS of a successful read this answers from
        # the cached list; any failed Grid read drops the cache (see grid_get).
        count = len(instruments())
    except GridUnavailable:
        return {**status, "connection": "UNAVAILABLE", "instruments": 0}
    return {**status, "connection": "CONNECTED", "instruments": count}


CLUSTER_PATTERNS_SCHEMA = "grid.cluster-patterns.v1"
MAX_CLUSTER_PATTERNS = 10_000


def cluster_patterns(symbol, timeframe, start_ms, end_ms):
    """Stored cluster patterns of a chart window (Grid ``/market/v1/cluster-patterns``), read-only.

    Malformed rows are dropped and counted; a refusal by Grid is ``GRID_REFUSED``."""
    validate(symbol)
    if timeframe not in FOOTPRINT_TIMEFRAMES:
        raise ValueError("invalid timeframe")
    if any(type(x) is not int or not 0 <= x <= 253402300799999 for x in (start_ms, end_ms)) or start_ms >= end_ms:
        raise ValueError("invalid window")
    base = {"schema": "terminan.cluster-patterns.v1", "symbol": symbol, "timeframe": timeframe, "own": None, "longer": [],
            "zone_bars": 0, "events": [], "stats": [], "dropped": 0, "truncated": False, "trading_authorized": False}
    if grid_endpoint() is None:
        return {**base, "state": "NOT_CONFIGURED"}
    try:
        body = grid_call("GET", "/market/v1/cluster-patterns", symbol=symbol, timeframe=timeframe, start_ms=start_ms, end_ms=end_ms)
    except GridRefused as exc:
        return {**base, "state": "GRID_REFUSED", "grid_status": exc.status}
    if (body.get("schema") != CLUSTER_PATTERNS_SCHEMA or body.get("symbol") != symbol
            or body.get("timeframe") != timeframe or body.get("trading_authorized") is not False):
        raise GridUnavailable("invalid cluster-patterns contract")
    rows, stats = body.get("events"), body.get("stats")
    if type(rows) is not list or len(rows) > MAX_CLUSTER_PATTERNS or type(stats) is not list or len(stats) > 2000:
        raise GridUnavailable("invalid cluster patterns")

    def finite(x):
        return type(x) in (int, float) and math.isfinite(x)

    events = [e for e in rows if type(e) is dict and type(e.get("t")) is int and type(e.get("known_ms")) is int
              and e["known_ms"] > e["t"] and e.get("direction") in (1, -1) and finite(e.get("price")) and e["price"] > 0
              and finite(e.get("strength")) and isinstance(e.get("pattern"), str) and re.fullmatch(r"[a-z_]{1,40}", e["pattern"])
              and isinstance(e.get("tf"), str) and type(e.get("features")) is dict]
    return {**base, "state": "OK", "own": body.get("own"), "longer": body.get("longer") or [], "zone_bars": body.get("zone_bars") or 0,
            "events": events, "stats": [s for s in stats if type(s) is dict], "dropped": len(rows) - len(events),
            "truncated": body.get("truncated") is True}


CANDLE_PATTERNS_SCHEMA = "grid.candle-patterns.v1"


def candle_patterns(symbol, timeframe, start_ms, end_ms):
    """Candle patterns of a chart window and of the next longer timeframes (Grid ``/market/v1/candle-patterns``), read-only.

    Malformed rows are dropped and counted; a refusal by Grid is ``GRID_REFUSED``."""
    validate(symbol)
    if timeframe not in TIMEFRAMES:
        raise ValueError("invalid timeframe")
    if any(type(x) is not int or not 0 <= x <= 253402300799999 for x in (start_ms, end_ms)) or start_ms >= end_ms:
        raise ValueError("invalid window")
    base = {"schema": "terminan.candle-patterns.v1", "symbol": symbol, "timeframe": timeframe, "own": timeframe, "longer": [],
            "events": [], "dropped": 0, "trading_authorized": False}
    if grid_endpoint() is None:
        return {**base, "state": "NOT_CONFIGURED"}
    try:
        body = grid_call("GET", "/market/v1/candle-patterns", symbol=symbol, timeframe=timeframe, start_ms=start_ms, end_ms=end_ms)
    except GridRefused as exc:
        return {**base, "state": "GRID_REFUSED", "grid_status": exc.status}
    rows = body.get("events")
    if (body.get("schema") != CANDLE_PATTERNS_SCHEMA or body.get("symbol") != symbol or body.get("timeframe") != timeframe
            or body.get("trading_authorized") is not False or type(rows) is not list or len(rows) > MAX_CLUSTER_PATTERNS):
        raise GridUnavailable("invalid candle-patterns contract")

    def good(e):
        return (type(e) is dict and e.get("tf") in TIMEFRAMES and all(type(e.get(k)) is int for k in ("t", "from_ms", "known_ms"))
                and e["from_ms"] <= e["t"] < e["known_ms"] and e.get("direction") in (1, 0, -1)
                and all(type(e.get(k)) in (int, float) and math.isfinite(e[k]) for k in ("price", "strength", "high", "low"))
                and e["high"] >= e["low"] > 0 and isinstance(e.get("pattern"), str) and re.fullmatch(r"[a-z_]{1,40}", e["pattern"]))

    events = [e for e in rows if good(e)]
    return {**base, "state": "OK", "longer": [x for x in body.get("longer") or [] if x in TIMEFRAMES], "events": events,
            "dropped": len(rows) - len(events)}


FOOTPRINT_CANDLES_SCHEMA = "grid.footprint-candles.v1"
FOOTPRINT_TIMEFRAMES = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h")
MAX_FOOTPRINT_CANDLES = 200
MAX_FOOTPRINT_LEVELS = 400
FOOTPRINT_STEP = re.compile(r"^[0-9]{1,15}(\.[0-9]{1,12})?$")


def footprint_candles(symbol, timeframe="1m", limit=60, step=None, end_ms=None):
    """Footprint cells of ``limit`` candles at price ``step`` for the cluster
    curtain (Grid ``/market/v1/footprint-candles``), read-only.

    Bad parameters raise ValueError (HTTP 400) before Grid is asked. A refusal
    by Grid (for example too many levels for this step) answers
    ``state: GRID_REFUSED`` with Grid's status, so the page can try a coarser
    step. Malformed cells are dropped and counted."""
    validate(symbol)
    if timeframe not in FOOTPRINT_TIMEFRAMES:
        raise ValueError("invalid timeframe")
    if type(limit) is not int or not 1 <= limit <= MAX_FOOTPRINT_CANDLES:
        raise ValueError("invalid limit")
    if not isinstance(step, str) or not FOOTPRINT_STEP.fullmatch(step) or not Decimal(step) > 0:
        raise ValueError("invalid step")
    if end_ms is not None and (type(end_ms) is not int or not 0 < end_ms <= 253402300799999):
        raise ValueError("invalid end_ms")
    base = {"schema": "terminan.footprint-candles.v1", "symbol": symbol, "timeframe": timeframe, "step": step,
            "candles": [], "covered_through_ms": None, "dropped_cells": 0, "trading_authorized": False}
    if grid_endpoint() is None:
        return {**base, "state": "NOT_CONFIGURED"}
    params = {"symbol": symbol, "timeframe": timeframe, "limit": limit, "step": step}
    if end_ms is not None:
        params["end_ms"] = end_ms
    try:
        body = grid_call("GET", "/market/v1/footprint-candles", **params)
    except GridRefused as exc:
        return {**base, "state": "GRID_REFUSED", "grid_status": exc.status}
    if (body.get("schema") != FOOTPRINT_CANDLES_SCHEMA or body.get("symbol") != symbol
            or body.get("timeframe") != timeframe or body.get("trading_authorized") is not False):
        raise GridUnavailable("invalid footprint-candles contract")
    rows = body.get("candles")
    if type(rows) is not list or len(rows) > MAX_FOOTPRINT_CANDLES:
        raise GridUnavailable("invalid footprint candles")

    def number(value, positive):
        if type(value) is not str or len(value) > 40:
            raise ValueError
        n = Decimal(value)
        if not n.is_finite() or n < 0 or (positive and n == 0):
            raise ValueError
        return value

    candles, dropped = [], 0
    for row in rows:
        if type(row) is not dict or type(row.get("t")) is not int or row["t"] < 0:
            raise GridUnavailable("invalid footprint candle")
        levels = row.get("levels")
        if type(levels) is not list or len(levels) > MAX_FOOTPRINT_LEVELS:
            raise GridUnavailable("invalid footprint levels")
        cells = []
        for cell in levels:
            try:
                if type(cell) is not list or len(cell) != 3:
                    raise ValueError
                cells.append([number(cell[0], True), number(cell[1], False), number(cell[2], False)])
            except (ValueError, InvalidOperation):
                dropped += 1
        candles.append({"t": row["t"], "levels": cells})
    covered = body.get("covered_through_ms")
    if covered is not None and (type(covered) is not int or covered < 0):
        raise GridUnavailable("invalid footprint coverage")
    cell_step = body.get("cell_step", step)
    if not isinstance(cell_step, str) or not FOOTPRINT_STEP.fullmatch(cell_step) or not Decimal(cell_step) > 0:
        raise GridUnavailable("invalid footprint step")
    return {**base, "state": "OK", "step": body.get("step") if isinstance(body.get("step"), str) else step,
            "cell_step": cell_step, "start_ms": body.get("start_ms"), "end_ms": body.get("end_ms"),
            "candles": candles, "covered_through_ms": covered, "dropped_cells": dropped}
