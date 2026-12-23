"""Read-only client of Grid's /market/v1 API.

Terminan opens no other module's database. Market data, fleet telemetry and
Math/Grid backtest results all come from Grid over HTTP:

- ``TERMINAN_GRID_URL``: Grid coordinator base URL, e.g. ``http://127.0.0.1:8000``.
- ``TERMINAN_GRID_TOKEN``: Grid's shared token (sent as ``x-grid-token``).

Without ``TERMINAN_GRID_URL`` every reader returns no data and the status
says ``NOT_CONFIGURED``.
"""
import http.client
import json
import math
import os
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode, urlsplit

SYMBOL = re.compile(r"^[A-Z0-9]{2,30}$")
TIMEFRAMES = {"1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d"}
GRID_API = "grid.market.v1"
GRID_DOCUMENT_SCHEMAS = {
    "history": "math.backtest.market-history.v1",
    "observations": "grid.market.observations.v1",
    "paper-input": "grid.paper-input.v1",
}
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
TIMEOUT_SECONDS = 5


class GridUnavailable(Exception):
    """Grid is not configured, unreachable or answered outside the contract."""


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


def _grid_request(method, target, payload=None, max_bytes=MAX_RESPONSE_BYTES):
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
    conn = cls(host, port, timeout=TIMEOUT_SECONDS)
    headers = {"Accept": "application/json", "Connection": "close",
               "x-grid-token": os.environ.get("TERMINAN_GRID_TOKEN", "")}
    body = None
    if payload is not None:
        body = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, base + target, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read(max_bytes + 1)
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


def grid_get(path, **params):
    """One GET to Grid's read API. No redirects, bounded size, strict JSON."""
    endpoint = grid_endpoint()
    if endpoint is None:
        raise GridUnavailable("TERMINAN_GRID_URL not set")
    scheme, host, port, base = endpoint
    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = cls(host, port, timeout=TIMEOUT_SECONDS)
    target = base + "/market/v1/" + path + ("?" + urlencode(params) if params else "")
    try:
        conn.request("GET", target, headers={
            "Accept": "application/json", "Connection": "close",
            "x-grid-token": os.environ.get("TERMINAN_GRID_TOKEN", "")})
        response = conn.getresponse()
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        if response.status != 200:
            raise GridUnavailable(f"Grid answered HTTP {response.status}")
        if len(raw) > MAX_RESPONSE_BYTES:
            raise GridUnavailable("Grid response too large")
        body = _decode_response(raw)
    except (OSError, http.client.HTTPException, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise GridUnavailable(type(exc).__name__) from None
    finally:
        conn.close()
    schema = GRID_DOCUMENT_SCHEMAS.get(path)
    identity_key, identity = ("schema", schema) if schema is not None else ("api", GRID_API)
    if type(body) is not dict or body.get(identity_key) != identity:
        raise GridUnavailable("unexpected Grid API version")
    return body


def grid_call(method, path, payload=None, max_bytes=MAX_RESPONSE_BYTES, **params):
    """GET/POST one Grid coordinator route outside ``/market/v1``.

    Used for system views and operator control. ``path`` must be an absolute,
    already-validated Grid path. Raises :class:`GridRefused` for 400/404/409/422.
    """
    if method not in ("GET", "POST") or not path.startswith("/") or "?" in path:
        raise ValueError("invalid Grid call")
    target = path + ("?" + urlencode(params) if params else "")
    return _grid_request(method, target, payload if method == "POST" else None, max_bytes)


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


def instruments():
    if grid_endpoint() is None:
        return []
    rows = _list(grid_get("instruments"), "instruments")
    return [r["symbol"] for r in rows if type(r) is dict and SYMBOL.fullmatch(str(r.get("symbol", "")))]


def tick_size(symbol):
    for r in _list(grid_get("instruments"), "instruments"):
        if type(r) is dict and r.get("symbol") == symbol:
            try:
                value = Decimal(str(r.get("tick_size")))
            except InvalidOperation:
                return 0
            return float(value) if value.is_finite() and value > 0 else 0
    return 0


def candles(symbol, timeframe="1m", limit=300):
    validate(symbol, timeframe)
    if grid_endpoint() is None:
        return []
    limit = max(1, min(int(limit), 1000))
    body = grid_get("candles", symbol=symbol, timeframe=timeframe, limit=limit)
    return _list(body, "candles")


def footprint(symbol, minutes=60):
    """Footprint of the last ``minutes`` summed per price, highest price first."""
    validate(symbol)
    if grid_endpoint() is None:
        return []
    minutes = max(1, min(int(minutes), 240))
    levels = {}
    for r in _list(grid_get("footprint", symbol=symbol, minutes=minutes), "rows"):
        try:
            price = Decimal(r["price"])
            buy, sell = Decimal(r["buy_v"]), Decimal(r["sell_v"])
        except (KeyError, TypeError, InvalidOperation):
            continue
        total = levels.setdefault(price, [Decimal(0), Decimal(0)])
        total[0] += buy
        total[1] += sell
    return [{"price": str(p), "buy": str(b), "sell": str(s), "delta": str(b - s)}
            for p, (b, s) in sorted(levels.items(), reverse=True)]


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
        return {**_readiness_report(symbol, end_ms), 'window': 'history'}
    live = {**_readiness_report(symbol), 'window': 'live'}
    live['history'] = None if _ready(live) else _history_readiness(symbol, live.get('end_ms'))
    return live


def _history_readiness(symbol, live_end_ms):
    """The most recent fully analyzed hour, or why it cannot be evaluated."""
    from . import math_client
    out = {'window': 'history', 'state': 'NOT_ANALYZED', 'analyzed_through': None,
           'frontier_reason': None, 'report': None}
    try:
        rows = history_analysis(symbol)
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
    except GridRefused:
        return {**out, 'state': 'GRID_REFUSED'}
    except GridUnavailable:
        return {**out, 'state': 'GRID_UNAVAILABLE'}
    except math_client.MathUnavailable:
        return {**out, 'state': 'MATH_UNAVAILABLE'}
    except ValueError:
        return {**out, 'state': 'MATH_REFUSED'}
    return {**out, 'state': 'EVALUATED', 'report': report}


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


def observations(symbol):
    validate(symbol)
    if grid_endpoint() is None:return {'state':'NOT_CONFIGURED','symbol':symbol,'book':None,'trades':[],'coverage':'UNKNOWN','capture':{'reason':None,'covered_until_ms':None}}
    body=grid_get('observations',symbol=symbol,seconds=60)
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
    book=body.get('book');out=None
    if book is not None:
        if type(book) is not dict:raise GridUnavailable('invalid book')
        out={'t':stamp(book.get('t'))}
        for side in ('bids','asks'):
            levels=book.get(side)
            if type(levels) is not list or len(levels)>50:raise GridUnavailable('invalid depth')
            out[side]=[]
            for level in levels:
                if type(level) not in (tuple,list) or len(level)!=2:raise GridUnavailable('invalid level')
                out[side].append([positive(level[0]),positive(level[1])])
        if out['bids'] and out['asks'] and max(Decimal(x[0]) for x in out['bids'])>=min(Decimal(x[0]) for x in out['asks']):raise GridUnavailable('crossed book')
    rows=body.get('trades')
    if type(rows) is not list or len(rows)>200:raise GridUnavailable('invalid tape')
    trades=[]
    for row in rows:
        if type(row) is not dict or type(row.get('id')) is not str or not 1<=len(row['id'])<=128 or row.get('side') not in ('Buy','Sell'):raise GridUnavailable('invalid execution')
        trades.append({'id':row['id'],'t':stamp(row.get('t')),'p':positive(row.get('p')),'v':positive(row.get('v')),'side':row['side']})
    return {'state':'OBSERVED' if out or trades else 'UNAVAILABLE','symbol':symbol,'book':out,'trades':trades,
            'coverage':coverage,'capture':capture,'truncated':body.get('truncated') is True,'execution_authority':False}


def grid_source_status():
    """Whether Grid's read API answers. Never leaks URLs, tokens or errors."""
    status = {"producer": "bybit-cluster-grid", "api": GRID_API,
              "live_l2": False, "execution_authority": False}
    try:
        if grid_endpoint() is None:
            return {**status, "connection": "NOT_CONFIGURED", "instruments": 0}
        count = len(instruments())
    except GridUnavailable:
        return {**status, "connection": "UNAVAILABLE", "instruments": 0}
    return {**status, "connection": "CONNECTED", "instruments": count}
