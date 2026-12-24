"""Simulated trading in Terminan: a strict proxy of Grid's ``/paper/v1`` API.

SIMULATION ONLY. Orders placed here are rows in Grid's database, filled by
Grid's paper matcher against STORED market data (see docs/TERMINAL.md). There
is no exchange client, no exchange key and no exchange order endpoint anywhere
on this path: the only peer is Grid, over :func:`terminan.data.grid_call`.

Reads use Grid's read token (``TERMINAN_GRID_TOKEN``); place, modify, cancel
and close use the operator token (``TERMINAN_GRID_OPERATOR_TOKEN``). Grid
refuses the read token on those routes, so a Terminan configured with only
the read token can look but not trade.

The other paper code of Terminan (``paper.py``, ``paper_journal.py``,
``paper_ledger.py``) is a different thing: an offline REPLAY of Math's
next-minute POC strategy with local receipts. It stays as it is.
"""
import re

from . import data

SCHEMA = "grid.paper.v1"
SYMBOL = re.compile(r"^[A-Z0-9]{2,30}$")
CLIENT_ID = re.compile(r"^[A-Za-z0-9_.:-]{8,64}$")
AMOUNT = re.compile(r"^[0-9]{1,15}(\.[0-9]{1,12})?$")
ORDER_ID = re.compile(r"^[1-9][0-9]{0,17}$")
MAX_BODY_BYTES = 4096
_RESULT_KEYS = ("schema", "simulation", "accepted", "idempotent", "reason", "order")


class TerminalRefused(Exception):
    """Refused before or by Grid; ``status`` and ``code`` go to the browser."""

    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


def _symbol(value, optional=False):
    if value is None and optional:
        return None
    if type(value) is not str or not SYMBOL.fullmatch(value):
        raise ValueError("invalid symbol")
    return value


def _get(path, **params):
    params = {k: v for k, v in params.items() if v is not None}
    body = data.grid_call("GET", "/paper/v1/" + path, **params)
    if body.get("schema") != SCHEMA or body.get("simulation") is not True:
        raise data.GridUnavailable("unexpected Grid paper API")
    return body


def overview(symbol):
    """Everything the order ladder needs for one symbol, in one browser call."""
    _symbol(symbol)
    if data.grid_endpoint() is None:
        return {"schema": SCHEMA, "simulation": True, "symbol": symbol, "configured": False,
                "orders": [], "fills": [], "position": None, "matching": None}
    orders = _get("orders", symbol=symbol, limit=200)["orders"]
    fills = _get("fills", symbol=symbol, limit=500)["fills"]
    stats = _get("stats", symbol=symbol)
    matching = _get("matching", symbol=symbol).get("cursor")
    return {"schema": SCHEMA, "simulation": True, "symbol": symbol, "configured": True,
            "orders": orders, "fills": fills, "matching": matching,
            "position": (stats.get("open_positions") or {}).get(symbol),
            "trades": stats.get("trades", [])[-200:], "fee_model": stats.get("fee_model")}


def statistics(symbol=None):
    _symbol(symbol, optional=True)
    if data.grid_endpoint() is None:
        return {"schema": SCHEMA, "simulation": True, "configured": False}
    return _get("stats", symbol=symbol)


def strategy_history(symbol):
    _symbol(symbol)
    if data.grid_endpoint() is None:
        return {"schema": SCHEMA, "simulation": True, "symbol": symbol, "runs": [], "configured": False}
    return _get("strategy-history", symbol=symbol, runs=20)


# ----------------------------------------------------------------- actions

def _amount(body, key, required=False):
    value = body.get(key)
    if value is None:
        if required:
            raise TerminalRefused(400, "INVALID_" + key.upper())
        return None
    if type(value) is not str or not AMOUNT.fullmatch(value):
        raise TerminalRefused(400, "INVALID_" + key.upper())
    return value


def _client_id(body):
    value = body.get("client_id")
    if type(value) is not str or not CLIENT_ID.fullmatch(value):
        raise TerminalRefused(400, "INVALID_CLIENT_ID")
    return value


def _post(path, payload):
    if data.grid_endpoint() is None:
        raise TerminalRefused(503, "GRID_NOT_CONFIGURED")
    try:
        token = data.operator_token()
    except data.OperatorTokenMissing:
        raise TerminalRefused(403, data.OperatorTokenMissing.code) from None
    try:
        result = data.grid_call("POST", "/paper/v1/" + path, payload, token=token)
    except data.GridRefused:
        raise TerminalRefused(400, "GRID_REFUSED_REQUEST") from None
    except data.GridUnavailable as exc:
        if str(exc) in ("Grid answered HTTP 401", "Grid answered HTTP 403"):
            # Grid refused the token: Terminan has no operator token for Grid.
            raise TerminalRefused(403, "GRID_OPERATOR_TOKEN_REQUIRED") from None
        raise
    if result.get("schema") != SCHEMA or result.get("simulation") is not True:
        raise data.GridUnavailable("unexpected Grid paper API")
    return {k: result[k] for k in _RESULT_KEYS if k in result}


def place(body):
    if type(body) is not dict:
        raise TerminalRefused(400, "INVALID_REQUEST")
    if set(body) - {"client_id", "symbol", "side", "type", "qty", "price", "tp", "sl", "role"}:
        raise TerminalRefused(400, "UNKNOWN_FIELD")
    payload = {"client_id": _client_id(body)}
    try:
        payload["symbol"] = _symbol(body.get("symbol"))
    except ValueError:
        raise TerminalRefused(400, "INVALID_SYMBOL") from None
    if body.get("side") not in ("buy", "sell"):
        raise TerminalRefused(400, "INVALID_SIDE")
    if body.get("type") not in ("market", "limit", "stop"):
        raise TerminalRefused(400, "INVALID_TYPE")
    if body.get("role", "entry") not in ("entry", "tp", "sl"):
        raise TerminalRefused(400, "INVALID_ROLE")
    payload.update(side=body["side"], type=body["type"], qty=_amount(body, "qty", True))
    if body.get("role", "entry") != "entry":
        payload["role"] = body["role"]
    for key in ("price", "tp", "sl"):
        value = _amount(body, key)
        if value is not None:
            payload[key] = value
    return _post("orders", payload)


def _order_id(order_id):
    if type(order_id) is not str or not ORDER_ID.fullmatch(order_id):
        raise TerminalRefused(404, "UNKNOWN_ORDER")
    return order_id


def modify(order_id, body):
    if type(body) is not dict or set(body) - {"client_id", "price", "qty", "tp", "sl"}:
        raise TerminalRefused(400, "INVALID_REQUEST")
    payload = {"client_id": _client_id(body)}
    for key in ("price", "qty", "tp", "sl"):
        if key in body:
            # null clears TP/SL of a working entry order.
            payload[key] = None if body[key] is None and key in ("tp", "sl") else _amount(body, key, True)
    return _post(f"orders/{_order_id(order_id)}/modify", payload)


def cancel(order_id, body):
    if type(body) is not dict or set(body) - {"client_id"}:
        raise TerminalRefused(400, "INVALID_REQUEST")
    return _post(f"orders/{_order_id(order_id)}/cancel", {"client_id": _client_id(body)})


def close(body):
    if type(body) is not dict or set(body) - {"client_id", "symbol"}:
        raise TerminalRefused(400, "INVALID_REQUEST")
    try:
        symbol = _symbol(body.get("symbol"))
    except ValueError:
        raise TerminalRefused(400, "INVALID_SYMBOL") from None
    return _post("positions/close", {"client_id": _client_id(body), "symbol": symbol})


def action(path, body):
    """Dispatch ``/api/paper/...`` POST paths (orders, modify, cancel, close)."""
    if path == "/api/paper/orders":
        return place(body)
    if path == "/api/paper/close":
        return close(body)
    parts = path.split("/")
    if len(parts) == 6 and parts[:4] == ["", "api", "paper", "orders"]:
        if parts[5] == "modify":
            return modify(parts[4], body)
        if parts[5] == "cancel":
            return cancel(parts[4], body)
    raise TerminalRefused(404, "UNKNOWN_PAPER_ACTION")
