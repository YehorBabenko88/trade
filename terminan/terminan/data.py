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

def strategy_readiness(symbol):
    validate(symbol)
    from . import math_client
    history=grid_get('history',symbol=symbol,minutes=60)
    result=math_client.request('POST','/math/v1/data/readiness',{'schema':'math.data.readiness.v1','history':history})
    if result.get('schema')!='math.data.readiness.result.v1' or result.get('symbol')!=symbol:
        raise GridUnavailable('invalid completeness report')
    return result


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
