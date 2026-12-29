"""Terminan's simulated orders in Grid: persistence, matching on stored data,
idempotency, data-gap waiting, routes with token scopes, statistics, safety.

All tokens here are obvious fakes. PostgreSQL tests use an isolated schema.
"""
import ast
import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from grid import coordinator, paper_trading as pt

needs_pg = pytest.mark.skipif(not os.getenv("POSTGRES_DSN"), reason="isolated PostgreSQL DSN required")
ADMIN = "fake-admin-token-" + "a" * 24
READ = "fake-read-token-" + "r" * 24
OPERATOR = "fake-operator-token-" + "o" * 24
T = 1_767_268_800_000  # 2026-01-01T12:00:00Z
BASE_TABLES = [
    """CREATE TABLE market_events(id bigserial PRIMARY KEY,symbol text NOT NULL,event_ts timestamptz NOT NULL,
       event_type text NOT NULL,payload jsonb NOT NULL)""",
    """CREATE TABLE candles_1m(symbol text NOT NULL,ts timestamptz NOT NULL,open numeric,high numeric,low numeric,
       close numeric,PRIMARY KEY(symbol,ts))""",
    "CREATE TABLE instruments(symbol text PRIMARY KEY,status text NOT NULL,tick_size numeric)",
    "INSERT INTO instruments VALUES('BTCUSDT','Trading',0.1),('ETHUSDT','Trading',0.01)",
]


def dt(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


async def isolated(body):
    schema = "paper_" + uuid.uuid4().hex[:12]
    admin = await asyncpg.connect(os.environ["POSTGRES_DSN"])
    await admin.execute(f"CREATE SCHEMA {schema}")
    pool = await asyncpg.create_pool(os.environ["POSTGRES_DSN"], min_size=1, max_size=4,
                                     server_settings={"search_path": schema})
    try:
        async with pool.acquire() as con:
            for sql in BASE_TABLES + pt.SCHEMA:
                await con.execute(sql)
        return await body(pool)
    finally:
        await pool.close()
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


async def trades(pool, symbol, rows):
    """One stored public_trade_batch per trade: (t, price, volume)."""
    async with pool.acquire() as con:
        for i, (t, p, v) in enumerate(rows):
            await con.execute("INSERT INTO market_events(symbol,event_ts,event_type,payload) VALUES($1,$2,"
                              "'public_trade_batch',$3::jsonb)", symbol, dt(t),
                              json.dumps({"trades": [{"id": f"{symbol}-{t}-{i}", "t": t, "p": p, "v": v,
                                                      "side": "Buy"}]}))


async def book(pool, symbol, t, bids, asks):
    async with pool.acquire() as con:
        await con.execute("INSERT INTO market_events(symbol,event_ts,event_type,payload) VALUES($1,$2,"
                          "'orderbook_snapshot',$3::jsonb)", symbol, dt(t),
                          json.dumps({"book": {"bids": bids, "asks": asks}}))


def continuous(covered_until=None):
    async def coverage(con, symbol, start, end):
        return {"coverage": "CONTINUOUS", "covered_until_ms": end if covered_until is None else covered_until}
    return coverage


def verdict(coverage, reason):
    async def fn(con, symbol, start, end):
        return {"coverage": coverage, "reason": reason}
    return fn


def place(pool, **kw):
    at = kw.pop("_at", T)
    body = {"client_id": "cid-" + uuid.uuid4().hex[:12], "symbol": "BTCUSDT", "side": "buy",
            "type": "limit", "qty": "1"}
    body.update(kw)
    return pt.place_order(pool, "default", body, at_ms=at)


async def orders_of(pool):
    async with pool.acquire() as con:
        return {r["id"]: r for r in await con.fetch("SELECT * FROM paper_orders ORDER BY id")}


@needs_pg
def test_take_profit_minimum_checked_at_submission_and_again_at_actual_fill():
    async def body(pool):
        with pytest.raises(pt.Rejected) as rejected:
            await place(pool, price="100", tp="101")
        assert rejected.value.code == "TP_MIN_NET_AFTER_FEES"
        accepted = await place(pool, type="market", tp="101.15", sl="97")
        oid = accepted["order"]["id"]
        # A late market fill at 100.2 plus simulated slippage would make
        # the requested TP earn under 1% net. Nothing may enter.
        await trades(pool, "BTCUSDT", [(T + 100, "100.2", "1")])
        await pt.run_once(pool, at_ms=T + 200 + pt.SETTLE_MS, coverage=continuous())
        record = (await orders_of(pool))[oid]
        assert (record["status"], record["cancel_reason"]) == ("CANCELLED", "TP_MIN_NET_AFTER_FEES")
        assert await pool.fetchval("SELECT count(*) FROM paper_fills") == 0

    asyncio.run(isolated(body))


@needs_pg
def test_limit_with_tp_sl_fills_on_stored_trades_and_oco_closes_the_position():
    async def body(pool):
        await book(pool, "BTCUSDT", T - 1000, [["99.5", "4"]], [["100.5", "2"]])
        r = await place(pool, price="99.5", tp="102", sl="98")
        assert r["accepted"] and r["order"]["queue_ahead"] == "4" and r["order"]["marketable"] is False
        oid = r["order"]["id"]
        await trades(pool, "BTCUSDT", [(T - 10, "99", "9"),       # before placement: ignored
                                       (T + 100, "99.5", "3"),    # touch, queue not yet passed (3 < 4+1)
                                       (T + 200, "99.4", "1"),    # through -> fill at 99.5
                                       (T + 300, "102.2", "1")])  # TP fills (sell limit 102 through)
        out = await pt.run_once(pool, at_ms=T + 10_000, coverage=continuous())
        assert out[0]["state"] == "OK" and out[0]["fills"] == 2
        o = await orders_of(pool)
        assert o[oid]["status"] == "FILLED" and o[oid]["filled_ms"] == T + 200 and o[oid]["fill_price"] == D("99.5")
        tp = next(x for x in o.values() if x["role"] == "tp")
        sl = next(x for x in o.values() if x["role"] == "sl")
        assert (tp["status"], tp["parent_id"], tp["fill_price"], tp["source"]) == ("FILLED", oid, D("102"), "matcher")
        assert (sl["status"], sl["cancel_reason"]) == ("CANCELLED", "OCO")
        async with pool.acquire() as con:
            fills = await con.fetch("SELECT * FROM paper_fills ORDER BY exchange_ts_ms")
            actions = [r["action"] for r in await con.fetch("SELECT action FROM paper_audit ORDER BY id")]
            # Fills and audit are append-only.
            with pytest.raises(asyncpg.RaiseError):
                await con.execute("DELETE FROM paper_fills")
            with pytest.raises(asyncpg.RaiseError):
                await con.execute("UPDATE paper_audit SET actor='x'")
        assert [(f["role"], f["liquidity"], f["basis"]) for f in fills] == [
            ("entry", "maker", "through"), ("tp", "maker", "through")]
        assert fills[0]["fee"] == D("99.5") * D("0.0002")
        assert actions.count("oco_child") == 2 and "fill" in actions and actions[0] == "place"
        stats = await pt.statistics(pool, "default")
        assert stats["summary"]["trades"] == 1 and stats["summary"]["wins"] == 1
        [trip] = stats["trades"]
        assert (trip["entry_ts_ms"], trip["exit_ts_ms"], trip["entry_price"], trip["exit_price"]) == \
            (T + 200, T + 300, "99.5", "102")
        assert stats["simulation"] is True and stats["fee_model"]["taker_fee_rate"] == "0.0006"
    asyncio.run(isolated(body))


@needs_pg
def test_market_order_fills_on_next_trade_with_book_slippage_and_cursor_advances():
    async def body(pool):
        await book(pool, "BTCUSDT", T + 50, [["99", "1"]], [["100", "1"], ["101", "1"]])
        r = await place(pool, type="market", qty="2")
        await trades(pool, "BTCUSDT", [(T + 100, "100", "1"), (T + 200, "90", "1")])
        await pt.run_once(pool, at_ms=T + 10_000, coverage=continuous())
        async with pool.acquire() as con:
            f = await con.fetchrow("SELECT * FROM paper_fills")
            cursor = await con.fetchrow("SELECT * FROM paper_cursor WHERE symbol='BTCUSDT'")
        assert f["order_id"] == r["order"]["id"] and f["exchange_ts_ms"] == T + 100
        assert (f["price"], f["basis"], f["liquidity"]) == (D("100.5"), "book_depth", "taker")
        assert (cursor["through_ms"], cursor["state"]) == (T + 10_000 - pt.SETTLE_MS, "OK")
    asyncio.run(isolated(body))


@needs_pg
def test_missing_data_never_fills_stale_waits_and_gap_is_skipped():
    async def body(pool):
        limit = (await place(pool, price="100"))["order"]["id"]
        market = (await place(pool, type="market"))["order"]["id"]
        await trades(pool, "BTCUSDT", [(T + 100, "90", "1")])
        # Capture silent: nothing fills, the cursor stays, orders are marked STALE.
        out = await pt.run_once(pool, at_ms=T + 20_000, coverage=verdict("GAP", "capture_silent"))
        assert out[0]["state"] == "STALE"
        o = await orders_of(pool)
        assert {o[limit]["data_state"], o[market]["data_state"]} == {"STALE"}
        assert o[limit]["status"] == o[market]["status"] == "WORKING"
        # A proven gap: the window is skipped, the market order is cancelled, the limit waits.
        out = await pt.run_once(pool, at_ms=T + 30_000, coverage=verdict("GAP", "missing_batches"))
        assert out[0]["state"] == "GAP" and out[0]["skipped"][1] == T + 30_000 - pt.SETTLE_MS
        o = await orders_of(pool)
        assert (o[market]["status"], o[market]["cancel_reason"]) == ("CANCELLED", "DATA_GAP")
        assert (o[limit]["status"], o[limit]["data_state"], o[limit]["data_reason"]) == ("WORKING", "GAP", "missing_batches")
        async with pool.acquire() as con:
            assert await con.fetchval("SELECT count(*) FROM paper_fills") == 0
        # The trade inside the skipped window can never fill it later.
        await pt.run_once(pool, at_ms=T + 40_000, coverage=continuous())
        assert (await orders_of(pool))[limit]["status"] == "WORKING"
        await trades(pool, "BTCUSDT", [(T + 36_000, "99", "1")])
        await pt.run_once(pool, at_ms=T + 50_000, coverage=continuous())
        o = await orders_of(pool)
        assert (o[limit]["status"], o[limit]["filled_ms"], o[limit]["data_state"]) == ("FILLED", T + 36_000, "OK")
    asyncio.run(isolated(body))


@needs_pg
def test_matching_stops_at_proven_coverage():
    async def body(pool):
        oid = (await place(pool, price="100"))["order"]["id"]
        await trades(pool, "BTCUSDT", [(T + 3000, "99", "1")])
        await pt.run_once(pool, at_ms=T + 20_000, coverage=continuous(covered_until=T + 2000))
        assert (await orders_of(pool))[oid]["status"] == "WORKING"
        await pt.run_once(pool, at_ms=T + 20_000, coverage=continuous())
        assert (await orders_of(pool))[oid]["status"] == "FILLED"
    asyncio.run(isolated(body))


@needs_pg
def test_place_modify_cancel_are_idempotent_and_validated():
    async def body(pool):
        req = {"client_id": "terminal-0001", "symbol": "BTCUSDT", "side": "sell", "type": "limit",
               "qty": "1.5", "price": "105", "tp": "100", "sl": "108"}
        first = await pt.place_order(pool, "default", dict(req), at_ms=T)
        again = await pt.place_order(pool, "default", dict(req), at_ms=T + 5)
        assert first["idempotent"] is False and again["idempotent"] is True
        assert again["order"]["id"] == first["order"]["id"]
        with pytest.raises(pt.Rejected) as e:
            await pt.place_order(pool, "default", dict(req, qty="2"), at_ms=T)
        assert e.value.code == "CLIENT_ID_REUSED"
        for bad, code in ((dict(req, client_id="x"), "INVALID_CLIENT_ID"), (dict(req, client_id="cid-0002", tp="106"), "TP_WRONG_SIDE"),
                          (dict(req, client_id="cid-0003", sl="104"), "SL_WRONG_SIDE"), (dict(req, client_id="cid-0004", qty="-1"), "INVALID_QTY"),
                          (dict(req, client_id="cid-0005", type="market"), "PRICE_NOT_ALLOWED"),
                          (dict(req, client_id="cid-0006", symbol="NOPEUSDT"), "UNKNOWN_SYMBOL"),
                          (dict(req, client_id="cid-0007", qty=1.5), "INVALID_QTY"),
                          (dict(req, client_id="cid-0008", type="limit", role="tp", tp=None, sl=None), "NO_POSITION"),
                          (dict(req, client_id="cid-0009", exchange="bybit"), "UNKNOWN_FIELD")):
            with pytest.raises(pt.Rejected) as e:
                await pt.place_order(pool, "default", bad, at_ms=T)
            assert e.value.code == code, bad
        oid = first["order"]["id"]
        m1 = await pt.modify_order(pool, "default", oid, {"client_id": "terminal-mod-1", "price": "106"}, at_ms=T + 10)
        m2 = await pt.modify_order(pool, "default", oid, {"client_id": "terminal-mod-1", "price": "106"}, at_ms=T + 20)
        assert m1["order"]["price"] == "106" and m1["order"]["placed_ms"] == T + 10 and m2["idempotent"] is True
        assert m2["order"]["placed_ms"] == T + 10
        with pytest.raises(pt.Rejected) as e:
            await pt.modify_order(pool, "default", oid, {"client_id": "terminal-mod-2", "sl": "105"}, at_ms=T)
        assert e.value.code == "SL_WRONG_SIDE"
        c1 = await pt.cancel_order(pool, "default", oid, {"client_id": "terminal-cxl-1"})
        c2 = await pt.cancel_order(pool, "default", oid, {"client_id": "terminal-cxl-1"})
        assert c1["order"]["status"] == "CANCELLED" and c2["idempotent"] is True
        with pytest.raises(pt.Rejected) as e:
            await pt.cancel_order(pool, "default", oid, {"client_id": "terminal-cxl-2"})
        assert e.value.code == "ORDER_NOT_WORKING"
        with pytest.raises(pt.Rejected) as e:
            await pt.cancel_order(pool, "default", oid, {"client_id": "terminal-0001"})
        assert e.value.code == "CLIENT_ID_REUSED"
    asyncio.run(isolated(body))


@needs_pg
def test_close_position_and_stop_gap_fill():
    async def body(pool):
        await place(pool, type="market", qty="2", sl="95")
        await trades(pool, "BTCUSDT", [(T + 100, "100", "1"), (T + 200, "94", "1")])
        await pt.run_once(pool, at_ms=T + 10_000, coverage=continuous())
        async with pool.acquire() as con:
            sl = await con.fetchrow("SELECT * FROM paper_fills WHERE role='sl'")
            assert (sl["price"], sl["basis"], sl["side"]) == (D("93.9812"), "stop_gap", "sell")
        with pytest.raises(pt.Rejected) as e:
            await pt.close_position(pool, "default", {"client_id": "close-0001", "symbol": "BTCUSDT"})
        assert e.value.code == "NO_POSITION"
        await place(pool, type="market", side="sell", qty="1", _at=T + 20_000)
        await trades(pool, "BTCUSDT", [(T + 20_100, "96", "1")])
        await pt.run_once(pool, at_ms=T + 30_000, coverage=continuous())
        r = await pt.close_position(pool, "default", {"client_id": "close-0002", "symbol": "BTCUSDT"}, at_ms=T + 30_000)
        assert (r["order"]["side"], r["order"]["qty"], r["order"]["role"]) == ("buy", "1", "close")
        await trades(pool, "BTCUSDT", [(T + 30_100, "97", "1")])
        await pt.run_once(pool, at_ms=T + 40_000, coverage=continuous())
        stats = await pt.statistics(pool, "default", "BTCUSDT")
        assert stats["open_positions"] == {} and stats["summary"]["trades"] == 2
    asyncio.run(isolated(body))


@pytest.fixture
def tokens(monkeypatch):
    monkeypatch.setattr(coordinator.settings, "grid_shared_token", ADMIN)
    monkeypatch.setattr(coordinator.settings, "grid_read_token", READ)
    monkeypatch.setattr(coordinator.settings, "grid_operator_token", OPERATOR)


class NoPool:
    def __getattr__(self, name):
        raise RuntimeError("no database in this test")


def test_read_token_cannot_place_modify_cancel_or_close(tokens):
    app = FastAPI()
    app.include_router(pt.build_router(lambda: NoPool(), coordinator.read_auth, coordinator.operator_auth))
    client = TestClient(app, raise_server_exceptions=False)
    for token in (READ, "wrong", ""):
        h = {"x-grid-token": token}
        assert client.post("/paper/v1/orders", json={}, headers=h).status_code == 401
        assert client.post("/paper/v1/orders/1/modify", json={}, headers=h).status_code == 401
        assert client.post("/paper/v1/orders/1/cancel", json={}, headers=h).status_code == 401
        assert client.post("/paper/v1/positions/close", json={}, headers=h).status_code == 401
    # Reads accept the read token (then fail on the missing database).
    assert client.get("/paper/v1/orders", headers={"x-grid-token": READ}).status_code == 500
    assert client.get("/paper/v1/orders", headers={"x-grid-token": "wrong"}).status_code == 401


@needs_pg
def test_routes_with_scopes_and_statistics(tokens):
    dsn = os.environ["POSTGRES_DSN"]
    schema = "paper_routes_" + uuid.uuid4().hex[:10]
    state = {}

    async def setup():
        con = await asyncpg.connect(dsn)
        await con.execute(f"CREATE SCHEMA {schema}")
        await con.execute(f"SET search_path TO {schema}")
        for sql in BASE_TABLES + pt.SCHEMA:
            await con.execute(sql)
        await con.execute("INSERT INTO candles_1m VALUES('BTCUSDT',$1,100,101,99,100.5)", dt(T))
        await con.close()

    async def teardown():
        con = await asyncpg.connect(dsn)
        await con.execute(f"DROP SCHEMA {schema} CASCADE")
        await con.close()

    @asynccontextmanager
    async def lifespan(_app):
        state["pool"] = await asyncpg.create_pool(dsn, server_settings={"search_path": schema})
        yield
        await state["pool"].close()

    asyncio.run(setup())
    try:
        app = FastAPI(lifespan=lifespan)
        app.include_router(pt.build_router(lambda: state["pool"], coordinator.read_auth, coordinator.operator_auth))
        with TestClient(app) as client:
            op, rd = {"x-grid-token": OPERATOR}, {"x-grid-token": READ}
            body = {"client_id": "route-0001", "symbol": "BTCUSDT", "side": "buy", "type": "limit", "qty": "1", "price": "99"}
            r = client.post("/paper/v1/orders", json=body, headers=op).json()
            assert r["accepted"] is True and r["simulation"] is True and r["order"]["status"] == "WORKING"
            assert client.post("/paper/v1/orders", json=body, headers=op).json()["idempotent"] is True
            assert client.post("/paper/v1/orders", json=body, headers=rd).status_code == 401
            bad = client.post("/paper/v1/orders", json=dict(body, client_id="route-0002", tp="98"), headers=op).json()
            assert bad == {"schema": "grid.paper.v1", "simulation": True, "accepted": False, "reason": "TP_WRONG_SIDE"}
            orders = client.get("/paper/v1/orders", params={"symbol": "BTCUSDT"}, headers=rd).json()["orders"]
            assert [o["client_id"] for o in orders] == ["route-0001"]
            oid = orders[0]["id"]
            assert client.post(f"/paper/v1/orders/{oid}/modify", json={"client_id": "route-mod-1", "price": "98"},
                               headers=op).json()["order"]["price"] == "98"
            # Simulate a fill through the matcher, then read statistics with the read token.
            # Routes stamp orders with Grid's clock: the stored trade comes after it.
            at = pt.now_ms() + 500
            asyncio.run(_store_trade(dsn, schema, at))
            client.portal.call(pt.run_once, state["pool"], at + 10_000, continuous())
            fills = client.get("/paper/v1/fills", headers=rd).json()["fills"]
            assert [(f["price"], f["exchange_ts_ms"]) for f in fills] == [("98", at)]
            stats = client.get("/paper/v1/stats", headers=rd).json()
            assert stats["open_positions"]["BTCUSDT"]["qty"] == "1"
            assert stats["open_positions"]["BTCUSDT"]["mark"] == "100.5"
            assert stats["open_positions"]["BTCUSDT"]["unrealized_pnl"] == "2.5"
            assert client.get("/paper/v1/matching", params={"symbol": "BTCUSDT"}, headers=rd).json()["cursor"]["state"] == "OK"
            history = client.get("/paper/v1/strategy-history", params={"symbol": "BTCUSDT"}, headers=rd)
            assert history.json() == {"schema": pt.SCHEMA_NAME, "simulation": True,
                                      "symbol": "BTCUSDT", "runs": [], "research_only": True}
            assert client.get("/paper/v1/orders", params={"account": "Bad!"}, headers=rd).status_code == 400
            assert client.get("/paper/v1/stats", params={"account": "nobody"}, headers=rd).status_code == 404
            assert client.post(f"/paper/v1/orders/{oid}/cancel", json={"client_id": "route-cxl-1"},
                               headers=op).json()["reason"] == "ORDER_NOT_WORKING"
    finally:
        asyncio.run(teardown())


async def _store_trade(dsn, schema, at):
    con = await asyncpg.connect(dsn, server_settings={"search_path": schema})
    await con.execute("INSERT INTO market_events(symbol,event_ts,event_type,payload) VALUES('BTCUSDT',$1,"
                      "'public_trade_batch',$2::jsonb)", dt(at),
                      json.dumps({"trades": [{"id": "r1", "t": at, "p": "97.5", "v": "1"}]}))
    await con.close()


def test_coordinator_wires_paper_routes_with_scopes():
    source = Path("grid/coordinator.py").read_text(encoding="utf-8")
    assert ("paper_trading.build_router(lambda: db.pool, lambda token: read_auth(token),\n"
            "                                              lambda token: operator_auth(token))") in source


# --- safety: no path to a real exchange --------------------------------------

FORBIDDEN_MODULES = {"bybit", "pybit", "ccxt", "requests", "httpx", "aiohttp", "urllib", "http", "websockets",
                     "websocket", "socket", "ssl", "credential_store", "live_feed", "telegram_bot"}


def _imports(path):
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add(("." * node.level) + (node.module or ""))
            names |= {("." * node.level) + (node.module or "") + "." + a.name for a in node.names}
    return names


@pytest.mark.parametrize("path", ["grid/paper_engine.py", "grid/paper_trading.py"])
def test_paper_modules_import_no_exchange_or_network_client(path):
    for name in _imports(path):
        parts = set(name.lstrip(".").split("."))
        assert not parts & FORBIDDEN_MODULES, (path, name)
    text = Path(path).read_text(encoding="utf-8").lower()
    for marker in ("api.bybit", "/v5/order", "api_key", "api_secret", "create_order", "place_order(" + "self"):
        assert marker not in text, (path, marker)


def test_paper_routes_send_nothing_outbound(monkeypatch, tokens):
    """Every paper route runs with sockets disabled: no outbound connection."""
    import socket

    def refuse(*a, **k):
        raise AssertionError("outbound connection from a paper route")
    app = FastAPI()
    app.include_router(pt.build_router(lambda: NoPool(), coordinator.read_auth, coordinator.operator_auth))
    h = {"x-grid-token": OPERATOR}
    body = {"client_id": "safety-0001", "symbol": "BTCUSDT", "side": "buy", "type": "market", "qty": "1"}
    # The pool is the only dependency; without one the route fails inside Grid.
    # Create the shared portal before forbidding sockets: Windows uses a local
    # socketpair to bootstrap its event loop. Routes still run with ALL connects
    # forbidden, including loopback, and cannot contact a trading endpoint.
    with TestClient(app, raise_server_exceptions=False) as client, monkeypatch.context() as blocked:
        blocked.setattr(socket.socket, "connect", refuse)
        blocked.setattr(socket, "create_connection", refuse)
        for method, url in (("post", "/paper/v1/orders"), ("post", "/paper/v1/orders/1/modify"),
                            ("post", "/paper/v1/orders/1/cancel"), ("post", "/paper/v1/positions/close"),
                            ("get", "/paper/v1/orders"), ("get", "/paper/v1/stats"),
                            ("get", "/paper/v1/matching?symbol=BTCUSDT"), ("get", "/paper/v1/strategy-history?symbol=BTCUSDT")):
            response = getattr(client, method)(url, headers=h, **({"json": body} if method == "post" else {}))
            assert response.status_code in (200, 500), (url, response.status_code)
