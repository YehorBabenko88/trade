"""Simulated (paper) trading for Terminan: orders, fills and statistics in Grid.

SIMULATION ONLY. There is no path to an exchange from here: no exchange
client is imported, no keys are read, no outbound request is made. Orders
placed in Terminan are rows in ``paper_orders``; :class:`PaperMatcher` (a
control-side loop gated on the fleet runtime gate) fills them against the
market data Grid has STORED (``market_events`` public trades and order-book
snapshots), with the rules of :mod:`grid.paper_engine`.

Missing data never fills an order. Each symbol keeps a cursor (``paper_cursor``)
of the exchange time it was matched through. A window is matched only when the
collector's capture continuity is proven for it (:func:`grid.observations.capture_coverage`).
Otherwise:

* ``STALE`` (capture silent, data may still arrive): the cursor stays, orders
  wait, marked ``STALE``; after ``MAX_STALE_WAIT_MS`` the window is a gap.
* ``GAP`` / ``UNKNOWN``: the window is skipped (never matched), working limit
  and stop orders stay working and are marked with the reason; a working
  market order is cancelled (``DATA_GAP``): its "next trade" is unknown.

Routes (``/paper/v1``): place/modify/cancel/close need the operator scope,
reads the read scope. Place, modify, cancel and close are idempotent by the
caller's ``client_id``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from decimal import Decimal

from . import paper_engine as engine
from .runtime_gate import market_work_allowed

log = logging.getLogger(__name__)
D = Decimal
SCHEMA_NAME = "grid.paper.v1"
SYMBOL = re.compile(r"^[A-Z0-9]{2,30}$")
ACCOUNT = re.compile(r"^[a-z0-9_-]{1,32}$")
CLIENT_ID = re.compile(r"^[A-Za-z0-9_.:-]{8,64}$")
SETTLE_MS = 5_000            # late batches: match only up to now - SETTLE_MS
MAX_STALE_WAIT_MS = 600_000  # a silent capture becomes a gap after 10 minutes
MAX_TRADES_PER_TICK = 20_000
MAX_BOOKS_PER_TICK = 2_000
PAUSED_POLL_SECONDS = 10
MAX_QTY = D("1e9")
MAX_PRICE = D("1e12")

SCHEMA = [
"""CREATE TABLE IF NOT EXISTS paper_accounts(
account text PRIMARY KEY CHECK(account ~ '^[a-z0-9_-]{1,32}$'),
starting_balance numeric NOT NULL CHECK(starting_balance>0),
maker_fee_rate numeric NOT NULL CHECK(maker_fee_rate>=0 AND maker_fee_rate<0.01),
taker_fee_rate numeric NOT NULL CHECK(taker_fee_rate>=0 AND taker_fee_rate<0.01),
fallback_slippage_bps numeric NOT NULL CHECK(fallback_slippage_bps>=0 AND fallback_slippage_bps<100),
created_at timestamptz NOT NULL DEFAULT now())""",
# Taker fee and slippage equal Math's PAPER_POLICY_DEFAULTS (fee_rate, slippage_bps).
"""INSERT INTO paper_accounts(account,starting_balance,maker_fee_rate,taker_fee_rate,fallback_slippage_bps)
VALUES('default',10000,0.0002,0.0006,2) ON CONFLICT(account) DO NOTHING""",
"""CREATE TABLE IF NOT EXISTS paper_orders(
id bigserial PRIMARY KEY,
account text NOT NULL REFERENCES paper_accounts(account),
client_id text NOT NULL CHECK(length(client_id) BETWEEN 8 AND 80),
symbol text NOT NULL CHECK(symbol ~ '^[A-Z0-9]{2,30}$'),
side text NOT NULL CHECK(side IN('buy','sell')),
type text NOT NULL CHECK(type IN('market','limit','stop')),
qty numeric NOT NULL CHECK(qty>0),
price numeric CHECK(price>0),
tp numeric CHECK(tp>0), sl numeric CHECK(sl>0),
reduce_only boolean NOT NULL DEFAULT false,
role text NOT NULL DEFAULT 'entry' CHECK(role IN('entry','tp','sl','close')),
parent_id bigint REFERENCES paper_orders(id),
status text NOT NULL DEFAULT 'WORKING' CHECK(status IN('WORKING','FILLED','CANCELLED')),
data_state text NOT NULL DEFAULT 'WAITING_DATA',
data_reason text,
placed_ms bigint NOT NULL,
queue_ahead numeric, touch_volume numeric NOT NULL DEFAULT 0,
marketable boolean NOT NULL DEFAULT false,
filled_ms bigint, fill_price numeric, filled_qty numeric, cancel_reason text,
source text NOT NULL DEFAULT 'terminal' CHECK(source IN('terminal','matcher')),
request jsonb NOT NULL DEFAULT '{}'::jsonb,
created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
UNIQUE(account,client_id))""",
"CREATE INDEX IF NOT EXISTS paper_orders_working_idx ON paper_orders(symbol,id) WHERE status='WORKING'",
"CREATE INDEX IF NOT EXISTS paper_orders_account_idx ON paper_orders(account,symbol,id DESC)",
"""CREATE TABLE IF NOT EXISTS paper_fills(
id bigserial PRIMARY KEY,
order_id bigint NOT NULL UNIQUE REFERENCES paper_orders(id),
account text NOT NULL, symbol text NOT NULL,
side text NOT NULL CHECK(side IN('buy','sell')),
qty numeric NOT NULL CHECK(qty>0), price numeric NOT NULL CHECK(price>0), fee numeric NOT NULL CHECK(fee>=0),
liquidity text NOT NULL CHECK(liquidity IN('maker','taker')),
role text NOT NULL, exchange_ts_ms bigint NOT NULL, trade_id text, basis text NOT NULL,
created_at timestamptz NOT NULL DEFAULT now())""",
"CREATE INDEX IF NOT EXISTS paper_fills_account_idx ON paper_fills(account,symbol,exchange_ts_ms)",
"""CREATE TABLE IF NOT EXISTS paper_audit(
id bigserial PRIMARY KEY, account text NOT NULL, order_id bigint, action text NOT NULL,
client_id text, actor text NOT NULL, detail jsonb NOT NULL DEFAULT '{}'::jsonb,
created_at timestamptz NOT NULL DEFAULT now())""",
"""CREATE UNIQUE INDEX IF NOT EXISTS paper_audit_request_idx ON paper_audit(account,client_id)
WHERE client_id IS NOT NULL""",
"CREATE INDEX IF NOT EXISTS paper_audit_order_idx ON paper_audit(order_id,id)",
"""CREATE TABLE IF NOT EXISTS paper_cursor(
symbol text PRIMARY KEY, through_ms bigint NOT NULL, state text NOT NULL, reason text,
stale_since_ms bigint, updated_at timestamptz NOT NULL DEFAULT now())""",
# Fills and the audit trail are append-only: statistics are never rewritten.
"""CREATE OR REPLACE FUNCTION paper_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'paper fills and audit are append-only'; END $$""",
"""CREATE TRIGGER paper_fills_append_only BEFORE UPDATE OR DELETE ON paper_fills
FOR EACH ROW EXECUTE FUNCTION paper_append_only()""",
"""CREATE TRIGGER paper_audit_append_only BEFORE UPDATE OR DELETE ON paper_audit
FOR EACH ROW EXECUTE FUNCTION paper_append_only()""",
]


# Matching of one symbol is serialized with a two-key advisory lock
# (namespace, hashtext(symbol)) (audit D-3): the two-int key space is separate
# from the single bigint keys of grid's lock constants, so no constant can
# collide with a symbol's key. "PAPR".
PAPER_LOCK_NAMESPACE = 0x50415052

# Retention (audit G-3): fills and audit are append-only and stay. A CANCELLED
# order that never filled (no fill references it) and is no parent of a kept
# order is deleted after PAPER_ORDER_RETENTION_DAYS (``retention_paper_orders_days``).
# Its client_id stays guarded by its audit row (resubmission -> CLIENT_ID_REUSED).
# FILLED orders stay with their fills: their number is bounded by user activity.
PAPER_ORDER_RETENTION_DAYS = 730
PRUNE_ORDERS_SQL = """WITH doomed AS (
  SELECT o.id FROM paper_orders o
  WHERE o.status='CANCELLED' AND o.updated_at < now() - ($1::int * interval '1 day')
    AND NOT EXISTS (SELECT 1 FROM paper_fills f WHERE f.order_id=o.id)
    AND NOT EXISTS (SELECT 1 FROM paper_orders c WHERE c.parent_id=o.id)
  ORDER BY o.updated_at LIMIT $2 FOR UPDATE SKIP LOCKED)
DELETE FROM paper_orders o USING doomed d WHERE o.id=d.id"""


async def prune_terminal_orders(pool, keep_days=PAPER_ORDER_RETENTION_DAYS, batch=1000, max_batches=20, *, gate=None):
    """Delete old never-filled CANCELLED orders in bounded batches; returns rows deleted.

    ``gate`` (``async gate(executor) -> bool``) is checked before every batch:
    a paused fleet deletes nothing."""
    if type(keep_days) is not int or keep_days < 1:
        raise ValueError("keep_days must be a positive integer")
    deleted = 0
    for _ in range(int(max_batches)):
        if gate is not None and not await gate(pool):
            break
        async with pool.acquire() as con:
            if await con.fetchval("SELECT to_regclass('paper_orders')") is None:
                return deleted
            n = int((await con.execute(PRUNE_ORDERS_SQL, keep_days, int(batch))).split()[-1])
        deleted += n
        if n < batch:
            break
    return deleted


class Rejected(Exception):
    """A well-formed request the paper engine refuses; ``code`` is a fixed enum."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def now_ms():
    return int(time.time() * 1000)


def _dt(ms):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _ms(value):
    return None if value is None else int(value.timestamp() * 1000)


def _json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _amount(value, code, upper):
    if value is None:
        return None
    if type(value) not in (str, int) or (type(value) is str and len(value) > 40):
        raise Rejected(code)
    try:
        out = engine.dec(value)
    except ValueError:
        raise Rejected(code) from None
    if not D(0) < out <= upper:
        raise Rejected(code)
    return out


# ----------------------------------------------------------------- reading

TRADES_SQL = """SELECT id,t,p,v FROM (
 SELECT DISTINCT ON (x->>'id') x->>'id' AS id,(x->>'t')::bigint AS t,x->>'p' AS p,x->>'v' AS v
 FROM market_events e CROSS JOIN LATERAL jsonb_array_elements(e.payload->'trades') x
 WHERE e.symbol=$1 AND e.event_type='public_trade_batch' AND e.event_ts>=$2 AND e.event_ts<=$3
 AND jsonb_typeof(x->'t')='number' AND jsonb_typeof(x->'id')='string'
 AND (x->>'t')::bigint>$4 AND (x->>'t')::bigint<=$5) q
ORDER BY t,id LIMIT $6"""

BOOKS_SQL = """SELECT event_ts,payload FROM market_events
WHERE symbol=$1 AND event_type='orderbook_snapshot' AND event_ts>=$2 AND event_ts<=$3
ORDER BY event_ts DESC LIMIT $4"""


def _book_rows(rows):
    books = []
    for r in rows:
        payload = _json(r["payload"])
        levels = payload.get("book") if type(payload) is dict else None
        if type(levels) is not dict:
            continue
        books.append(engine.parse_book(_ms(r["event_ts"]), levels.get("bids"), levels.get("asks")))
    return books


async def read_trades(con, symbol, after_ms, through_ms):
    rows = await con.fetch(TRADES_SQL, symbol, _dt(after_ms - 60_000), _dt(through_ms + 60_000),
                           after_ms, through_ms, MAX_TRADES_PER_TICK + 1)
    trades = []
    for r in rows:
        try:
            trades.append(engine.Trade(int(r["t"]), r["id"], engine.dec(r["p"]), engine.dec(r["v"] or "0")))
        except ValueError:
            continue
    if len(rows) > MAX_TRADES_PER_TICK:
        # Cut at a millisecond boundary so nothing up to the new cursor is missing.
        cut = trades[MAX_TRADES_PER_TICK - 1].t
        trades = [t for t in trades[:MAX_TRADES_PER_TICK] if t.t < cut]
        return trades, cut - 1
    return trades, through_ms


async def read_books(con, symbol, from_ms, through_ms):
    rows = await con.fetch(BOOKS_SQL, symbol, _dt(from_ms), _dt(through_ms), MAX_BOOKS_PER_TICK)
    return _book_rows(rows)


async def latest_book(con, symbol, at_ms):
    books = await read_books(con, symbol, at_ms - engine.BOOK_MAX_AGE_MS, at_ms)
    return engine.book_at(books, at_ms)


async def account_row(con, account):
    row = await con.fetchrow("SELECT * FROM paper_accounts WHERE account=$1", account)
    if row is None:
        raise Rejected("UNKNOWN_ACCOUNT")
    return row


def policy_of(row):
    return engine.Policy(D(row["maker_fee_rate"]), D(row["taker_fee_rate"]), D(row["fallback_slippage_bps"]))


async def positions_of(con, symbol):
    rows = await con.fetch("""SELECT account,sum(CASE side WHEN 'buy' THEN qty ELSE -qty END) AS q
        FROM paper_fills WHERE symbol=$1 GROUP BY account""", symbol)
    return {r["account"]: D(r["q"]) for r in rows}


async def tp_cost_basis(con, account, symbol):
    fills = await con.fetch("""SELECT id,symbol,side,qty,price,fee,exchange_ts_ms,order_id,role
      FROM paper_fills WHERE account=$1 AND symbol=$2 ORDER BY exchange_ts_ms,id""", account, symbol)
    _, open_positions = engine.round_trips(fills)
    return open_positions.get(symbol)


def check_tp_policy(side, entry, target, account):
    if entry is not None and target is not None and not engine.profitable_tp(
            side, entry, target, policy_of(account)):
        raise Rejected("TP_MIN_NET_AFTER_FEES")


async def check_position_tp(con, account, symbol, target, policy):
    basis = await tp_cost_basis(con, account, symbol)
    if basis is None:
        raise Rejected("NO_POSITION")
    check_tp_policy("buy" if basis["side"] == "long" else "sell", D(basis["avg_price"]), target, policy)


def order_json(r):
    out = {k: r[k] for k in ("id", "account", "client_id", "symbol", "side", "type", "reduce_only",
                             "role", "parent_id", "status", "data_state", "data_reason", "placed_ms",
                             "marketable", "filled_ms", "cancel_reason", "source")}
    for k in ("qty", "price", "tp", "sl", "queue_ahead", "touch_volume", "fill_price", "filled_qty"):
        out[k] = engine.text(r[k]) if r[k] is not None else None
    out["simulation"] = True
    return out


def fill_json(r):
    out = {k: r[k] for k in ("id", "order_id", "account", "symbol", "side", "liquidity", "role",
                             "exchange_ts_ms", "trade_id", "basis")}
    for k in ("qty", "price", "fee"):
        out[k] = engine.text(r[k])
    return out


# ----------------------------------------------------------------- writing

def _validate_order(body):
    if type(body) is not dict:
        raise Rejected("INVALID_REQUEST")
    client_id = body.get("client_id")
    if type(client_id) is not str or not CLIENT_ID.fullmatch(client_id):
        raise Rejected("INVALID_CLIENT_ID")
    symbol = body.get("symbol")
    if type(symbol) is not str or not SYMBOL.fullmatch(symbol):
        raise Rejected("INVALID_SYMBOL")
    side, typ = body.get("side"), body.get("type", "limit")
    if side not in ("buy", "sell"):
        raise Rejected("INVALID_SIDE")
    if typ not in ("market", "limit", "stop"):
        raise Rejected("INVALID_TYPE")
    role = body.get("role", "entry")
    if role not in ("entry", "tp", "sl"):
        raise Rejected("INVALID_ROLE")
    qty = _amount(body.get("qty"), "INVALID_QTY", MAX_QTY)
    if qty is None:
        raise Rejected("INVALID_QTY")
    price = _amount(body.get("price"), "INVALID_PRICE", MAX_PRICE)
    if typ == "market" and price is not None:
        raise Rejected("PRICE_NOT_ALLOWED")
    if typ != "market" and price is None:
        raise Rejected("PRICE_REQUIRED")
    tp = _amount(body.get("tp"), "INVALID_TP", MAX_PRICE)
    sl = _amount(body.get("sl"), "INVALID_SL", MAX_PRICE)
    if role != "entry":
        if tp is not None or sl is not None:
            raise Rejected("TP_SL_ON_EXIT_ORDER")
        if (role, typ) not in (("tp", "limit"), ("sl", "stop")):
            raise Rejected("INVALID_ROLE")
    check_levels(side, price, tp, sl)
    extra = set(body) - {"client_id", "symbol", "side", "type", "qty", "price", "tp", "sl", "role", "account"}
    if extra:
        raise Rejected("UNKNOWN_FIELD")
    return {"client_id": client_id, "symbol": symbol, "side": side, "type": typ, "qty": qty,
            "price": price, "tp": tp, "sl": sl, "role": role}


def check_levels(side, price, tp, sl):
    """TP above and SL below the entry of a buy (mirrored for a sell)."""
    up = side == "buy"
    if tp is not None and sl is not None and ((tp <= sl) if up else (tp >= sl)):
        raise Rejected("TP_SL_CROSSED")
    if price is not None:
        if tp is not None and ((tp <= price) if up else (tp >= price)):
            raise Rejected("TP_WRONG_SIDE")
        if sl is not None and ((sl >= price) if up else (sl <= price)):
            raise Rejected("SL_WRONG_SIDE")


def _canonical(request):
    return {k: (engine.text(v) if isinstance(v, Decimal) else v) for k, v in request.items()}


async def _audit(con, account, order_id, action, actor, client_id=None, detail=None):
    await con.execute("""INSERT INTO paper_audit(account,order_id,action,client_id,actor,detail)
        VALUES($1,$2,$3,$4,$5,$6::jsonb)""", account, order_id, action, client_id, actor,
                      json.dumps(detail or {}, default=str, separators=(",", ":")))


async def _previous_request(con, account, client_id, action):
    if await con.fetchval("SELECT 1 FROM paper_orders WHERE account=$1 AND client_id=$2", account, client_id):
        raise Rejected("CLIENT_ID_REUSED")
    row = await con.fetchrow("SELECT action,order_id,detail FROM paper_audit WHERE account=$1 AND client_id=$2",
                             account, client_id)
    if row is None:
        return None
    detail = _json(row["detail"]) or {}
    if row["action"] != action:
        raise Rejected("CLIENT_ID_REUSED")
    return row["order_id"], detail


async def _instrument_known(con, symbol):
    if await con.fetchval("SELECT to_regclass('instruments')") is None:
        return True
    return await con.fetchval("SELECT EXISTS(SELECT 1 FROM instruments WHERE symbol=$1)", symbol)


ORDER_SOURCES = ("terminal", "strategy-forward")


async def place_order(pool, account, body, at_ms=None, actor="terminal", source="terminal"):
    """Insert one working order; idempotent by (account, client_id).

    ``source`` is ``terminal`` (Terminan) or ``strategy-forward`` (the
    paper-forward runner of a frozen research strategy, ``grid.strategy_forward``)."""
    if type(account) is not str or not ACCOUNT.fullmatch(account):
        raise Rejected("UNKNOWN_ACCOUNT")
    if source not in ORDER_SOURCES:
        raise Rejected("INVALID_SOURCE")
    request = _validate_order(body)
    at_ms = now_ms() if at_ms is None else at_ms
    async with pool.acquire() as con:
        async with con.transaction():
            cost_policy = await account_row(con, account)
            existing = await con.fetchrow("SELECT * FROM paper_orders WHERE account=$1 AND client_id=$2",
                                          account, request["client_id"])
            if existing is not None:
                if _json(existing["request"]) != _canonical(request):
                    raise Rejected("CLIENT_ID_REUSED")
                return {"accepted": True, "idempotent": True, "order": order_json(existing)}
            if await con.fetchval("SELECT 1 FROM paper_audit WHERE account=$1 AND client_id=$2",
                                  account, request["client_id"]):
                raise Rejected("CLIENT_ID_REUSED")
            if not await _instrument_known(con, request["symbol"]):
                raise Rejected("UNKNOWN_SYMBOL")
            reduce_only = request["role"] != "entry"
            if reduce_only:
                position = (await positions_of(con, request["symbol"])).get(account, D(0))
                closing = (position > 0 and request["side"] == "sell") or (position < 0 and request["side"] == "buy")
                if not closing:
                    raise Rejected("NO_POSITION")
            if request["role"] == "tp":
                await check_position_tp(con, account, request["symbol"], request["price"], cost_policy)
            elif request["tp"] is not None:
                check_tp_policy(request["side"], request["price"], request["tp"], cost_policy)
            book = await latest_book(con, request["symbol"], at_ms)
            ahead = engine.queue_ahead(book, request["side"], request["price"]) if request["type"] == "limit" else None
            crossing = engine.marketable(book, request["side"], request["price"]) if request["type"] == "limit" else False
            row = await con.fetchrow("""INSERT INTO paper_orders(account,client_id,symbol,side,type,qty,price,tp,sl,
                reduce_only,role,placed_ms,queue_ahead,marketable,request,source)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15::jsonb,$16)
                ON CONFLICT(account,client_id) DO NOTHING RETURNING *""",
                account, request["client_id"], request["symbol"], request["side"], request["type"],
                request["qty"], request["price"], request["tp"], request["sl"], reduce_only, request["role"],
                at_ms, ahead, crossing, json.dumps(_canonical(request)), source)
            if row is None:   # a concurrent duplicate won the insert
                raise Rejected("CLIENT_ID_REUSED")
            await _audit(con, account, row["id"], "place", actor, None,
                         {"request": _canonical(request), "queue_ahead": engine.text(ahead),
                          "marketable": crossing, "book_ms": book.t if book else None})
            return {"accepted": True, "idempotent": False, "order": order_json(row)}


async def modify_order(pool, account, order_id, body, at_ms=None, actor="terminal"):
    """Change price/qty/tp/sl of a working order. A new limit price loses the
    queue position (placed again at ``at_ms``)."""
    if type(body) is not dict or set(body) - {"client_id", "price", "qty", "tp", "sl", "account"}:
        raise Rejected("INVALID_REQUEST")
    client_id = body.get("client_id")
    if type(client_id) is not str or not CLIENT_ID.fullmatch(client_id):
        raise Rejected("INVALID_CLIENT_ID")
    at_ms = now_ms() if at_ms is None else at_ms
    async with pool.acquire() as con:
        async with con.transaction():
            previous = await _previous_request(con, account, client_id, "modify")
            if previous is not None:
                if previous[0] != order_id:
                    raise Rejected("CLIENT_ID_REUSED")
                row = await con.fetchrow("SELECT * FROM paper_orders WHERE id=$1", order_id)
                return {"accepted": True, "idempotent": True, "order": order_json(row)}
            row = await con.fetchrow("SELECT * FROM paper_orders WHERE id=$1 AND account=$2 FOR UPDATE",
                                     order_id, account)
            if row is None:
                raise Rejected("ORDER_NOT_FOUND")
            if row["status"] != "WORKING":
                raise Rejected("ORDER_NOT_WORKING")
            changes = {}
            for key, code in (("price", "INVALID_PRICE"), ("qty", "INVALID_QTY"), ("tp", "INVALID_TP"), ("sl", "INVALID_SL")):
                if key in body:
                    value = _amount(body[key], code, MAX_QTY if key == "qty" else MAX_PRICE) if body[key] is not None else None
                    if key in ("price", "qty") and value is None:
                        raise Rejected(code)
                    changes[key] = value
            if not changes:
                raise Rejected("NOTHING_TO_CHANGE")
            if "price" in changes and row["type"] == "market":
                raise Rejected("PRICE_NOT_ALLOWED")
            if ("tp" in changes or "sl" in changes) and row["role"] != "entry":
                raise Rejected("TP_SL_ON_EXIT_ORDER")
            merged = {k: changes.get(k, row[k]) for k in ("price", "qty", "tp", "sl")}
            check_levels(row["side"], merged["price"], merged["tp"], merged["sl"])
            if row["role"] == "tp" or merged["tp"] is not None:
                cost_policy = await account_row(con, account)
                if row["role"] == "tp":
                    await check_position_tp(con, account, row["symbol"], merged["price"], cost_policy)
                else:
                    check_tp_policy(row["side"], merged["price"], merged["tp"], cost_policy)
            placed, ahead, crossing, touch = row["placed_ms"], row["queue_ahead"], row["marketable"], row["touch_volume"]
            if row["type"] == "limit" and ("price" in changes or "qty" in changes):
                book = await latest_book(con, row["symbol"], at_ms)
                placed, touch = at_ms, D(0)
                ahead = engine.queue_ahead(book, row["side"], merged["price"])
                crossing = engine.marketable(book, row["side"], merged["price"])
            elif row["type"] == "stop" and "price" in changes:
                placed = max(placed, at_ms)
            updated = await con.fetchrow("""UPDATE paper_orders SET price=$2,qty=$3,tp=$4,sl=$5,placed_ms=$6,
                queue_ahead=$7,marketable=$8,touch_volume=$9,updated_at=now() WHERE id=$1 RETURNING *""",
                order_id, merged["price"], merged["qty"], merged["tp"], merged["sl"], placed, ahead, crossing, touch)
            await _audit(con, account, order_id, "modify", actor, client_id,
                         {k: engine.text(v) for k, v in changes.items()})
            return {"accepted": True, "idempotent": False, "order": order_json(updated)}


async def cancel_order(pool, account, order_id, body, actor="terminal"):
    if type(body) is not dict or set(body) - {"client_id", "account"}:
        raise Rejected("INVALID_REQUEST")
    client_id = body.get("client_id")
    if type(client_id) is not str or not CLIENT_ID.fullmatch(client_id):
        raise Rejected("INVALID_CLIENT_ID")
    async with pool.acquire() as con:
        async with con.transaction():
            previous = await _previous_request(con, account, client_id, "cancel")
            if previous is not None:
                if previous[0] != order_id:
                    raise Rejected("CLIENT_ID_REUSED")
                row = await con.fetchrow("SELECT * FROM paper_orders WHERE id=$1", order_id)
                return {"accepted": True, "idempotent": True, "order": order_json(row)}
            row = await con.fetchrow("SELECT * FROM paper_orders WHERE id=$1 AND account=$2 FOR UPDATE",
                                     order_id, account)
            if row is None:
                raise Rejected("ORDER_NOT_FOUND")
            if row["status"] != "WORKING":
                raise Rejected("ORDER_NOT_WORKING")
            updated = await con.fetchrow("""UPDATE paper_orders SET status='CANCELLED',cancel_reason='USER',
                updated_at=now() WHERE id=$1 RETURNING *""", order_id)
            await _audit(con, account, order_id, "cancel", actor, client_id, {})
            return {"accepted": True, "idempotent": False, "order": order_json(updated)}


async def close_position(pool, account, body, at_ms=None, actor="terminal", source="terminal"):
    """A reduce-only market order for the whole position of ``symbol``."""
    if source not in ORDER_SOURCES:
        raise Rejected("INVALID_SOURCE")
    if type(body) is not dict or set(body) - {"client_id", "symbol", "account"}:
        raise Rejected("INVALID_REQUEST")
    symbol, client_id = body.get("symbol"), body.get("client_id")
    if type(symbol) is not str or not SYMBOL.fullmatch(symbol):
        raise Rejected("INVALID_SYMBOL")
    if type(client_id) is not str or not CLIENT_ID.fullmatch(client_id):
        raise Rejected("INVALID_CLIENT_ID")
    at_ms = now_ms() if at_ms is None else at_ms
    async with pool.acquire() as con:
        async with con.transaction():
            existing = await con.fetchrow("SELECT * FROM paper_orders WHERE account=$1 AND client_id=$2",
                                          account, client_id)
            if existing is not None:
                if existing["role"] != "close" or existing["symbol"] != symbol:
                    raise Rejected("CLIENT_ID_REUSED")
                return {"accepted": True, "idempotent": True, "order": order_json(existing)}
            await account_row(con, account)
            position = (await positions_of(con, symbol)).get(account, D(0))
            if position == 0:
                raise Rejected("NO_POSITION")
            side = "sell" if position > 0 else "buy"
            request = {"client_id": client_id, "symbol": symbol, "side": side, "type": "market",
                       "qty": abs(position), "role": "close"}
            row = await con.fetchrow("""INSERT INTO paper_orders(account,client_id,symbol,side,type,qty,
                reduce_only,role,placed_ms,request,source) VALUES($1,$2,$3,$4,'market',$5,true,'close',$6,$7::jsonb,$8)
                RETURNING *""", account, client_id, symbol, side, abs(position), at_ms,
                json.dumps(_canonical(request)), source)
            await _audit(con, account, row["id"], "close", actor, None, _canonical(request))
            return {"accepted": True, "idempotent": False, "order": order_json(row)}


# ----------------------------------------------------------------- matching

def _engine_order(r):
    return {"id": r["id"], "account": r["account"], "side": r["side"], "type": r["type"],
            "qty": D(r["qty"]), "price": None if r["price"] is None else D(r["price"]),
            "tp": None if r["tp"] is None else D(r["tp"]), "sl": None if r["sl"] is None else D(r["sl"]),
            "reduce_only": r["reduce_only"], "role": r["role"], "parent_id": r["parent_id"],
            "placed_ms": r["placed_ms"], "queue_ahead": None if r["queue_ahead"] is None else D(r["queue_ahead"]),
            "touch_volume": D(r["touch_volume"]), "marketable": r["marketable"], "status": "WORKING",
            "client_id": r["client_id"]}


async def _mark(con, symbol, state, reason):
    await con.execute("""UPDATE paper_orders SET data_state=$2,data_reason=$3,updated_at=now()
        WHERE symbol=$1 AND status='WORKING' AND (data_state<>$2 OR data_reason IS DISTINCT FROM $3)""",
                      symbol, state, reason)


async def _save_cursor(con, symbol, through, state, reason, stale_since=None):
    await con.execute("""INSERT INTO paper_cursor(symbol,through_ms,state,reason,stale_since_ms) VALUES($1,$2,$3,$4,$5)
        ON CONFLICT(symbol) DO UPDATE SET through_ms=$2,state=$3,reason=$4,stale_since_ms=$5,updated_at=now()""",
                      symbol, through, state, reason, stale_since)


async def match_symbol(con, symbol, at_ms, coverage):
    """Match the working orders of one symbol through the stored data (one transaction)."""
    await con.execute("SELECT pg_advisory_xact_lock($1::int, hashtext($2))", PAPER_LOCK_NAMESPACE, symbol)
    rows = await con.fetch("SELECT * FROM paper_orders WHERE symbol=$1 AND status='WORKING' ORDER BY id FOR UPDATE",
                           symbol)
    if not rows:
        return {"symbol": symbol, "state": "IDLE"}
    cursor = await con.fetchrow("SELECT through_ms,stale_since_ms FROM paper_cursor WHERE symbol=$1", symbol)
    earliest = min(r["placed_ms"] for r in rows)
    start = earliest if cursor is None else max(cursor["through_ms"], earliest)
    end = at_ms - SETTLE_MS
    if end <= start:
        return {"symbol": symbol, "state": "WAITING"}
    verdict = await coverage(con, symbol, start, end)
    if verdict.get("coverage") != "CONTINUOUS":
        reason = str(verdict.get("reason") or "unknown")[:64]
        stale_since = cursor["stale_since_ms"] if cursor and cursor["stale_since_ms"] else at_ms
        if reason == "capture_silent" and at_ms - stale_since < MAX_STALE_WAIT_MS:
            await _mark(con, symbol, "STALE", reason)
            await _save_cursor(con, symbol, start, "STALE", reason, stale_since)
            return {"symbol": symbol, "state": "STALE", "reason": reason}
        state = "GAP" if verdict.get("coverage") == "GAP" else "UNKNOWN"
        # Never fill on missing data: skip the window. A market order's "next
        # trade" is unknown inside it, so it is cancelled.
        markets = await con.fetch("""UPDATE paper_orders SET status='CANCELLED',cancel_reason='DATA_GAP',
            data_state=$2,data_reason=$3,updated_at=now()
            WHERE symbol=$1 AND status='WORKING' AND type='market' AND placed_ms<$4 RETURNING id,account""",
                                  symbol, state, reason, end)
        for m in markets:
            await _audit(con, m["account"], m["id"], "cancel", "matcher", None,
                         {"reason": "DATA_GAP", "window": [start, end], "coverage": state, "detail": reason})
        for r in rows:
            if r["type"] != "market" and (r["data_state"], r["data_reason"]) != (state, reason):
                await _audit(con, r["account"], r["id"], "gap_skipped", "matcher", None,
                             {"window": [start, end], "coverage": state, "detail": reason})
        await _mark(con, symbol, state, reason)
        await _save_cursor(con, symbol, end, state, reason)
        return {"symbol": symbol, "state": state, "reason": reason, "skipped": [start, end]}
    through = min(end, int(verdict.get("covered_until_ms") or end))
    if through <= start:
        return {"symbol": symbol, "state": "WAITING"}
    trades, through = await read_trades(con, symbol, start, through)
    books = await read_books(con, symbol, start - engine.BOOK_MAX_AGE_MS, through)
    orders = [_engine_order(r) for r in rows]
    accounts = {r["account"] for r in rows}
    policies = {}
    for account in accounts:
        policies[account] = policy_of(await account_row(con, account))
    positions = await positions_of(con, symbol)
    # One policy per account: match each account's orders separately.
    fills, children, cancels, touched = [], [], [], {}
    by_ref = {o["id"]: o for o in orders}
    for account in sorted(accounts):
        own = [o for o in orders if o["account"] == account]
        averages = {}
        if positions.get(account) and any(o["role"] == "tp" or o["tp"] is not None for o in own):
            basis = await tp_cost_basis(con, account, symbol)
            if basis is not None:
                averages[account] = D(basis["avg_price"])
        result = engine.match(own, trades, books, policies[account], positions, averages=averages)
        fills += result.fills
        children += result.children
        cancels += result.cancels
        touched.update(result.touched)
    ids = dict((k, k) for k in by_ref)
    for child in children:
        parent = by_ref[child["parent_ref"]]
        parent_id = ids[child["parent_ref"]]
        new = await con.fetchrow("""INSERT INTO paper_orders(account,client_id,symbol,side,type,qty,price,reduce_only,
            role,parent_id,status,data_state,placed_ms,queue_ahead,marketable,source,request)
            VALUES($1,$2,$3,$4,$5,$6,$7,true,$8,$9,'WORKING','OK',$10,$11,$12,'matcher','{}'::jsonb) RETURNING id""",
            child["account"], f"{parent['client_id']}:{child['role']}", symbol, child["side"], child["type"],
            child["qty"], child["price"], child["role"], parent_id, child["placed_ms"], child["queue_ahead"],
            child["marketable"])
        ids[child["ref"]] = new["id"]
        child["client_id"] = f"{parent['client_id']}:{child['role']}"
        await _audit(con, child["account"], new["id"], "oco_child", "matcher", None,
                     {"parent_id": parent_id, "role": child["role"], "price": engine.text(child["price"])})
    for f in fills:
        oid = ids[f["order"]]
        await con.execute("""INSERT INTO paper_fills(order_id,account,symbol,side,qty,price,fee,liquidity,role,
            exchange_ts_ms,trade_id,basis) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)""",
            oid, f["account"], symbol, f["side"], f["qty"], f["price"], f["fee"], f["liquidity"], f["role"],
            f["exchange_ts_ms"], f["trade_id"], f["basis"])
        await con.execute("""UPDATE paper_orders SET status='FILLED',filled_ms=$2,fill_price=$3,filled_qty=$4,
            data_state='OK',data_reason=NULL,updated_at=now() WHERE id=$1""",
            oid, f["exchange_ts_ms"], f["price"], f["qty"])
        await _audit(con, f["account"], oid, "fill", "matcher", None,
                     {"price": engine.text(f["price"]), "qty": engine.text(f["qty"]), "fee": engine.text(f["fee"]),
                      "basis": f["basis"], "trade_id": f["trade_id"], "exchange_ts_ms": f["exchange_ts_ms"]})
    for order_ref, reason in cancels:
        oid = ids[order_ref]
        acct = await con.fetchval("""UPDATE paper_orders SET status='CANCELLED',cancel_reason=$2,updated_at=now()
            WHERE id=$1 AND status='WORKING' RETURNING account""", oid, reason)
        if acct:
            await _audit(con, acct, oid, "cancel", "matcher", None, {"reason": reason})
    for order_ref, volume in touched.items():
        if isinstance(order_ref, int):
            await con.execute("UPDATE paper_orders SET touch_volume=$2 WHERE id=$1 AND status='WORKING'",
                              order_ref, volume)
    await _mark(con, symbol, "OK", None)
    await _save_cursor(con, symbol, through, "OK", None)
    return {"symbol": symbol, "state": "OK", "through_ms": through, "trades": len(trades), "fills": len(fills)}


async def run_once(pool, at_ms=None, coverage=None):
    """One matching pass over every symbol with working orders. Not gated
    here: :class:`PaperMatcher` checks the fleet runtime gate first."""
    if coverage is None:
        from .observations import capture_coverage as coverage
    at_ms = now_ms() if at_ms is None else at_ms
    async with pool.acquire() as con:
        symbols = [r["symbol"] for r in await con.fetch(
            "SELECT DISTINCT symbol FROM paper_orders WHERE status='WORKING' ORDER BY symbol LIMIT 500")]
    out = []
    for symbol in symbols:
        async with pool.acquire() as con:
            async with con.transaction():
                out.append(await match_symbol(con, symbol, at_ms, coverage))
    return out


class PaperMatcher:
    """Control-side loop: matches simulated orders while the fleet is ACTIVE.

    Paused (any non-ACTIVE runtime state) it reads only the gate: no order is
    matched and the cursors do not move, so nothing is filled on data that
    was not collected during the pause (the window becomes a gap afterwards).
    """

    def __init__(self, pool, interval=2.0, coverage=None):
        self.pool, self.interval, self.coverage = pool, interval, coverage
        self._stop = asyncio.Event()

    def stop(self):
        self._stop.set()

    async def run(self):
        while not self._stop.is_set():
            wait = self.interval
            try:
                if not await market_work_allowed(self.pool):
                    wait = max(self.interval, min(PAUSED_POLL_SECONDS, self.interval * 5))
                else:
                    await run_once(self.pool, coverage=self.coverage)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("paper matching failed", extra={"event": "paper_matching_failed"})
            try:
                await asyncio.wait_for(self._stop.wait(), wait)
            except asyncio.TimeoutError:
                pass


# ----------------------------------------------------------------- statistics

async def statistics(pool, account, symbol=None):
    async with pool.acquire() as con:
        async with con.transaction(isolation="repeatable_read", readonly=True):
            acct = await account_row(con, account)
            fills = await con.fetch("""SELECT * FROM paper_fills WHERE account=$1 AND ($2::text IS NULL OR symbol=$2)
                ORDER BY exchange_ts_ms,id LIMIT 50000""", account, symbol)
            rows = [dict(fill_json(f), order_id=f["order_id"]) for f in fills]
            stats = engine.statistics(rows, acct["starting_balance"])
            marks = {}
            for sym in stats["open_positions"]:
                row = await con.fetchrow("SELECT ts,close FROM candles_1m WHERE symbol=$1 ORDER BY ts DESC LIMIT 1", sym)
                if row is not None and row["close"] is not None:
                    marks[sym] = row
    for sym, pos in stats["open_positions"].items():
        mark = marks.get(sym)
        if mark is None:
            pos["mark"] = pos["unrealized_pnl"] = pos["mark_ts_ms"] = None
            continue
        qty, avg = D(pos["qty"]), D(pos["avg_price"])
        pos["mark"] = engine.text(mark["close"])
        pos["mark_ts_ms"] = _ms(mark["ts"])
        pos["unrealized_pnl"] = engine.text((D(mark["close"]) - avg) * qty)
    stats.update({"schema": SCHEMA_NAME, "account": account, "symbol": symbol, "simulation": True,
                  "fee_model": {"maker_fee_rate": engine.text(acct["maker_fee_rate"]),
                                "taker_fee_rate": engine.text(acct["taker_fee_rate"]),
                                "fallback_slippage_bps": engine.text(acct["fallback_slippage_bps"])}})
    return stats


STRATEGY_RUNS_SQL = """SELECT r.id,h.method,h.pattern,h.direction,h.horizon_ms,r.simulation_version,r.status,
 r.metrics,r.dataset_cutoff,r.completed_at
FROM scientific_simulation_runs r JOIN scientific_hypotheses h ON h.id=r.hypothesis_id
WHERE EXISTS(SELECT 1 FROM scientific_simulation_trades t WHERE t.run_id=r.id AND t.symbol=$1)
ORDER BY r.created_at DESC LIMIT $2"""
STRATEGY_TRADES_SQL = """SELECT run_id,ordinal,event_ts_ms,split_key,net_return_bps,raw_return_bps,equity_after
FROM scientific_simulation_trades WHERE run_id=ANY($1::uuid[]) AND symbol=$2 ORDER BY run_id,ordinal LIMIT $3"""


def strategy_run_stats(trades):
    n = len(trades)
    nets = [float(t["net_return_bps"]) for t in trades]
    cum, peak, dd = 0.0, 0.0, 0.0
    for x in nets:
        cum += x
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    wins = [x for x in nets if x > 0]
    loss = -sum(x for x in nets if x < 0)
    splits = {}
    for t in trades:
        s = splits.setdefault(t["split_key"], [])
        s.append(float(t["net_return_bps"]))
    return {"trades": n, "win_rate": len(wins) / n if n else None,
            "mean_net_bps": sum(nets) / n if n else None, "sum_net_bps": sum(nets),
            "profit_factor": (sum(wins) / loss) if loss > 0 else None, "max_drawdown_bps": dd,
            "per_split": {k: {"trades": len(v), "mean_net_bps": sum(v) / len(v),
                              "win_rate": sum(1 for x in v if x > 0) / len(v)} for k, v in sorted(splits.items())}}


async def strategy_history(pool, symbol, runs=20, max_trades=5000):
    """Stored research-simulation runs of ``symbol`` (Grid scientific simulation):
    per-run statistics and the trades with entry/exit times for chart markers."""
    async with pool.acquire() as con:
        async with con.transaction(isolation="repeatable_read", readonly=True):
            if await con.fetchval("SELECT to_regclass('scientific_simulation_trades')") is None:
                return {"schema": SCHEMA_NAME, "simulation": True, "symbol": symbol,
                        "runs": [], "research_only": True}
            run_rows = await con.fetch(STRATEGY_RUNS_SQL, symbol, runs)
            trade_rows = await con.fetch(STRATEGY_TRADES_SQL, [r["id"] for r in run_rows], symbol, max_trades) \
                if run_rows else []
    by_run = {}
    for t in trade_rows:
        by_run.setdefault(t["run_id"], []).append(t)
    out = []
    for r in run_rows:
        trades = by_run.get(r["id"], [])
        direction = 1 if r["direction"] >= 0 else -1
        out.append({"run_id": str(r["id"]), "method": r["method"], "pattern": r["pattern"],
                    "direction": "long" if direction > 0 else "short", "horizon_ms": r["horizon_ms"],
                    "simulation_version": r["simulation_version"], "status": r["status"],
                    "dataset_cutoff_ms": _ms(r["dataset_cutoff"]), "completed_ms": _ms(r["completed_at"]),
                    "metrics": _json(r["metrics"]), "stats": strategy_run_stats(trades),
                    "trades": [{"entry_ts_ms": t["event_ts_ms"], "exit_ts_ms": t["event_ts_ms"] + r["horizon_ms"],
                                "split": t["split_key"], "net_return_bps": float(t["net_return_bps"]),
                                "equity_after": float(t["equity_after"])} for t in trades]})
    return {"schema": SCHEMA_NAME, "simulation": True, "symbol": symbol,
            "runs": out, "research_only": True}


# ----------------------------------------------------------------- routes

def build_router(get_pool, read_auth, operator_auth):
    """``/paper/v1``: reads with the read scope, order actions with the operator scope."""
    from fastapi import APIRouter, Body, Header, HTTPException

    router = APIRouter(prefix="/paper/v1")

    def account_of(value):
        if type(value) is not str or not ACCOUNT.fullmatch(value):
            raise HTTPException(400, "invalid account")
        return value

    def symbol_of(value, optional=False):
        if value is None and optional:
            return None
        if type(value) is not str or not SYMBOL.fullmatch(value):
            raise HTTPException(400, "invalid symbol")
        return value

    def limit_of(value, upper):
        if not 1 <= value <= upper:
            raise HTTPException(400, f"limit must be 1..{upper}")
        return value

    async def act(call):
        try:
            return {"schema": SCHEMA_NAME, "simulation": True, **(await call)}
        except Rejected as exc:
            return {"schema": SCHEMA_NAME, "simulation": True, "accepted": False, "reason": exc.code}

    @router.post("/orders")
    async def place(payload: dict | None = Body(default=None), account: str = "default",
                    x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        return await act(place_order(get_pool(), account_of(account), payload))

    @router.post("/orders/{order_id}/modify")
    async def modify(order_id: int, payload: dict | None = Body(default=None), account: str = "default",
                     x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        return await act(modify_order(get_pool(), account_of(account), order_id, payload))

    @router.post("/orders/{order_id}/cancel")
    async def cancel(order_id: int, payload: dict | None = Body(default=None), account: str = "default",
                     x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        return await act(cancel_order(get_pool(), account_of(account), order_id, payload))

    @router.post("/positions/close")
    async def close(payload: dict | None = Body(default=None), account: str = "default",
                    x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        return await act(close_position(get_pool(), account_of(account), payload))

    @router.get("/orders")
    async def orders(account: str = "default", symbol: str | None = None, status: str | None = None,
                     limit: int = 200, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        account_of(account); symbol_of(symbol, True); limit_of(limit, 1000)
        if status not in (None, "WORKING", "FILLED", "CANCELLED"):
            raise HTTPException(400, "invalid status")
        async with get_pool().acquire() as con:
            rows = await con.fetch("""SELECT * FROM paper_orders WHERE account=$1 AND ($2::text IS NULL OR symbol=$2)
                AND ($3::text IS NULL OR status=$3) ORDER BY id DESC LIMIT $4""", account, symbol, status, limit)
        return {"schema": SCHEMA_NAME, "simulation": True, "orders": [order_json(r) for r in rows]}

    @router.get("/fills")
    async def fills(account: str = "default", symbol: str | None = None, limit: int = 500,
                    x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        account_of(account); symbol_of(symbol, True); limit_of(limit, 5000)
        async with get_pool().acquire() as con:
            rows = await con.fetch("""SELECT * FROM paper_fills WHERE account=$1 AND ($2::text IS NULL OR symbol=$2)
                ORDER BY exchange_ts_ms DESC,id DESC LIMIT $3""", account, symbol, limit)
        return {"schema": SCHEMA_NAME, "simulation": True, "fills": [fill_json(r) for r in rows]}

    @router.get("/stats")
    async def stats(account: str = "default", symbol: str | None = None, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        account_of(account); symbol_of(symbol, True)
        try:
            return await statistics(get_pool(), account, symbol)
        except Rejected as exc:
            raise HTTPException(404, exc.code) from None

    @router.get("/matching")
    async def matching(symbol: str, x_grid_token: str = Header(default="")):
        """Where matching of ``symbol`` stands: cursor, data state and reason."""
        read_auth(x_grid_token)
        symbol_of(symbol)
        async with get_pool().acquire() as con:
            row = await con.fetchrow("SELECT * FROM paper_cursor WHERE symbol=$1", symbol)
        state = None if row is None else {"through_ms": row["through_ms"], "state": row["state"],
                                          "reason": row["reason"], "updated_ms": _ms(row["updated_at"])}
        return {"schema": SCHEMA_NAME, "simulation": True, "symbol": symbol, "cursor": state}

    @router.get("/strategy-history")
    async def strategies(symbol: str, runs: int = 20, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        symbol_of(symbol); limit_of(runs, 100)
        return await strategy_history(get_pool(), symbol, runs)

    return router
