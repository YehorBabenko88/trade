"""Audit H1: no fleet-wide token on workers; scoped tokens for Terminan.

* Worker endpoints accept only the node's own credential: the admin token
  (GRID_SHARED_TOKEN), the read token and the operator token are refused, and
  a credential works only for the node_id it was issued to.
* GRID_READ_TOKEN opens only read endpoints; it cannot pause, write or ingest.
* GRID_OPERATOR_TOKEN opens exactly Terminan's buttons.

All tokens here are obvious fakes.
"""
import asyncio
import os
import uuid
from types import SimpleNamespace

import asyncpg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from grid import compute_jobs, coordinator, market_api
from grid.enrollment import (authenticate_agent, create_enrollment_token, enroll,
                             ensure_enrollment_schema, issue_node_credential,
                             registered_install_mode)

ADMIN = "fake-admin-token-" + "a" * 24
READ = "fake-read-token-" + "r" * 24
OPERATOR = "fake-operator-token-" + "o" * 24


@pytest.fixture
def tokens(monkeypatch):
    monkeypatch.setattr(coordinator.settings, "grid_shared_token", ADMIN)
    monkeypatch.setattr(coordinator.settings, "grid_read_token", READ)
    monkeypatch.setattr(coordinator.settings, "grid_operator_token", OPERATOR)


def status_of(call):
    with pytest.raises(HTTPException) as error:
        result = call()
        if asyncio.iscoroutine(result):
            asyncio.run(result)
    return error.value.status_code


# --- token scopes (no database) -------------------------------------------

def test_read_token_opens_reads_only(tokens):
    coordinator.read_auth(READ)
    coordinator.read_auth(OPERATOR)
    coordinator.read_auth(ADMIN)
    assert status_of(lambda: coordinator.operator_auth(READ)) == 401
    assert status_of(lambda: coordinator.auth(READ)) == 401
    assert status_of(lambda: coordinator.auth(OPERATOR)) == 401
    assert status_of(lambda: coordinator.read_auth("wrong")) == 401
    assert status_of(lambda: coordinator.read_auth("")) == 401


def test_short_scoped_tokens_are_ignored(monkeypatch):
    monkeypatch.setattr(coordinator.settings, "grid_shared_token", ADMIN)
    monkeypatch.setattr(coordinator.settings, "grid_read_token", "short")
    monkeypatch.setattr(coordinator.settings, "grid_operator_token", "")
    assert status_of(lambda: coordinator.read_auth("short")) == 401
    assert status_of(lambda: coordinator.operator_auth("")) == 401


def test_read_token_cannot_pause_resume_command_or_change_policy(tokens, monkeypatch):
    monkeypatch.setattr(coordinator, "db", SimpleNamespace(pool=None))
    assert status_of(lambda: coordinator.fleet_pause_route({"by": "x"}, READ)) == 401
    assert status_of(lambda: coordinator.fleet_resume_route({"by": "x"}, READ)) == 401
    assert status_of(lambda: coordinator.create_node_command("pc2", {"action": "pause"}, READ)) == 401
    assert status_of(lambda: coordinator.runtime_policy_update(
        {"policy": {}, "expected_version": 1}, READ)) == 401
    assert status_of(lambda: coordinator.submit_data_first({}, READ)) == 401
    assert status_of(lambda: coordinator.issue_credential("pc2", {}, READ)) == 401


def test_read_and_admin_tokens_cannot_ingest_without_node_credential(tokens, monkeypatch):
    monkeypatch.setattr(coordinator, "db", SimpleNamespace(pool=None))
    for token in (READ, OPERATOR, ADMIN):
        assert status_of(lambda: coordinator.ingest_event(
            {"symbol": "BTCUSDT"}, token, "", "pc2")) == 403


def test_operator_token_gets_only_terminan_node_buttons(tokens, monkeypatch):
    queued = []

    async def enqueue(pool, node_id, action, payload):
        queued.append((node_id, action))
        return "cmd-1"

    monkeypatch.setattr(coordinator, "db", SimpleNamespace(pool=None))
    monkeypatch.setattr(coordinator, "enqueue_command", enqueue)
    for action in ("pause", "resume", "restart"):
        assert asyncio.run(coordinator.create_node_command("pc2", {"action": action}, OPERATOR))["status"] == "queued"
    for action in ("uninstall", "update", "rollback", "log_tail", "repair", "stop", "start"):
        assert status_of(lambda: coordinator.create_node_command("pc2", {"action": action}, OPERATOR)) == 403
    # The admin token keeps the full command set.
    assert asyncio.run(coordinator.create_node_command("pc2", {"action": "log_tail"}, ADMIN))["status"] == "queued"
    assert ("pc2", "uninstall") not in queued
    # Operator cannot reach admin-only routes either.
    assert status_of(lambda: coordinator.issue_credential("pc2", {}, OPERATOR)) == 401
    assert status_of(lambda: coordinator.submit_data_first({}, OPERATOR)) == 401


class NoPool:
    def __getattr__(self, name):
        raise RuntimeError("no database in this test")


def test_compute_router_scopes(tokens):
    app = FastAPI()
    app.include_router(compute_jobs.build_router(
        lambda: NoPool(), coordinator.auth, coordinator.node_auth, lambda: None,
        read_auth=coordinator.read_auth, operator_auth=coordinator.operator_auth))
    client = TestClient(app, raise_server_exceptions=False)
    read = {"x-grid-token": READ}
    assert client.post("/compute/jobs", content=b"{}", headers=read).status_code == 401
    assert client.post("/compute/jobs/j1/cancel", headers=read).status_code == 401
    assert client.post("/compute/batches", content=b"{}", headers=read).status_code == 401
    assert client.post("/compute/batches", content=b"{}",
                       headers={"x-grid-token": OPERATOR}).status_code == 401
    # Reads pass authentication (and then fail on the missing database).
    assert client.get("/compute/jobs", headers=read).status_code == 500
    assert client.get("/compute/jobs/j1", headers=read).status_code not in (401, 403, 503)
    # Operator submit passes authentication and reaches validation.
    assert client.post("/compute/jobs", content=b"{}",
                       headers={"x-grid-token": OPERATOR}).status_code == 400
    # Leased-node history: shared/read tokens are not node credentials.
    assert client.get("/ml/jobs/j1/math/history/BTCUSDT?node_id=pc2&lease_generation=1",
                      headers={"x-grid-token": ADMIN}).status_code == 401


def test_market_router_accepts_read_token(tokens):
    app = FastAPI()
    app.include_router(market_api.build_router(lambda: NoPool(), coordinator.read_auth))
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/market/v1/instruments", headers={"x-grid-token": "wrong"}).status_code == 401
    assert client.get("/market/v1/instruments", headers={"x-grid-token": READ}).status_code not in (401, 403, 503)


def test_coordinator_wires_scoped_auth():
    source = open("grid/coordinator.py", encoding="utf-8").read()
    node_auth = source[source.index("async def node_auth"):source.index('@app.post("/nodes/{node_id}/credential")')]
    # H1: no shared-token fallback for worker endpoints any more.
    assert "auth(fleet_token)" not in node_auth
    assert "read_auth=lambda token: read_auth(token)" in source
    assert "market_api.build_router(lambda: db.pool, lambda token: read_auth(token))" in source


# --- per-node credentials (PostgreSQL) ------------------------------------

needs_pg = pytest.mark.skipif(not os.getenv("POSTGRES_DSN"), reason="isolated PostgreSQL DSN required")


async def isolated(test):
    schema = "h1_auth_" + uuid.uuid4().hex
    connection = await asyncpg.connect(os.environ["POSTGRES_DSN"])
    pool = None
    try:
        await connection.execute(f"CREATE SCHEMA {schema}")
        pool = await asyncpg.create_pool(os.environ["POSTGRES_DSN"], min_size=1, max_size=2,
                                         server_settings={"search_path": schema})
        await pool.execute("""CREATE TABLE pilot_bootstrap_state(
          node_id text PRIMARY KEY, mode text NOT NULL, phase text NOT NULL,
          paused boolean NOT NULL DEFAULT false, progress integer NOT NULL DEFAULT 0,
          updated_at timestamptz NOT NULL DEFAULT now(), completed_at timestamptz)""")
        await ensure_enrollment_schema(pool)
        await test(pool)
    finally:
        if pool is not None:
            await pool.close()
        await connection.execute(f"DROP SCHEMA {schema} CASCADE")
        await connection.close()


@needs_pg
def test_node_credential_works_only_for_its_node(tokens, monkeypatch):
    async def scenario(pool):
        monkeypatch.setattr(coordinator, "db", SimpleNamespace(pool=pool))
        cred_a = await issue_node_credential(pool, "pc2")
        cred_b = await issue_node_credential(pool, "pc3")
        assert cred_a and cred_b and cred_a != cred_b
        stored = await pool.fetchval("SELECT credential_hash FROM agent_credentials WHERE node_id='pc2'")
        assert stored != cred_a and len(stored) == 64  # only the hash is stored
        await coordinator.node_auth("pc2", cred_a, "")
        await coordinator.node_auth("pc3", cred_b, "")
        for node, credential, token in (("pc3", cred_a, ""), ("pc2", cred_b, ""),
                                        ("pc2", "", ADMIN), ("pc2", "", READ), ("pc2", "", OPERATOR),
                                        ("pc2", ADMIN, ADMIN), ("missing", cred_a, ADMIN)):
            with pytest.raises(HTTPException) as error:
                await coordinator.node_auth(node, credential, token)
            assert error.value.status_code == 401
        # A still-valid credential is kept (no churn on re-install) ...
        assert await issue_node_credential(pool, "pc2", cred_a) is None
        # ... a wrong one rotates the node, and the old credential stops working.
        rotated = await issue_node_credential(pool, "pc2", "stale")
        assert rotated and rotated != cred_a
        assert not await authenticate_agent(pool, "pc2", cred_a)
        assert await authenticate_agent(pool, "pc2", rotated)
        assert await registered_install_mode(pool, "pc2") == "UNKNOWN"
        with pytest.raises(ValueError):
            await issue_node_credential(pool, "../pc2")
    asyncio.run(isolated(scenario))


@needs_pg
def test_worker_with_shared_token_is_refused_on_worker_endpoints(tokens, monkeypatch):
    async def scenario(pool):
        monkeypatch.setattr(coordinator, "db", SimpleNamespace(pool=pool))
        credential = await issue_node_credential(pool, "pc2")
        calls = (
            lambda token, cred: coordinator.heartbeat({"node_id": "pc2"}, token, cred),
            lambda token, cred: coordinator.claim_data_first_job({"node_id": "pc2"}, token, cred),
            lambda token, cred: coordinator.claim_ml_job({"node_id": "pc2"}, token, cred),
            lambda token, cred: coordinator.post_command_result(str(uuid.uuid4()), {"node_id": "pc2", "ok": True},
                                                                token, cred),
        )
        for call in calls:
            for token, cred in ((ADMIN, ""), (READ, ""), (OPERATOR, ""), (ADMIN, "not-the-credential")):
                with pytest.raises(HTTPException) as error:
                    await call(token, cred)
                assert error.value.status_code == 401
        # The node's own credential passes authentication on claims.
        monkeypatch.setattr(coordinator, "ml_claim", lambda pool, node: asyncio.sleep(0, None))
        assert await coordinator.claim_ml_job({"node_id": "pc2"}, "", credential) == {"job": None}
    asyncio.run(isolated(scenario))


@needs_pg
def test_admin_issue_endpoint_and_later_role_enrollment(tokens, monkeypatch):
    async def scenario(pool):
        monkeypatch.setattr(coordinator, "db", SimpleNamespace(pool=pool))
        first = await coordinator.issue_credential("pc2", {}, ADMIN)
        assert first["rotated"] is True and first["node_id"] == "pc2"
        again = await coordinator.issue_credential("pc2", {"current": first["credential"]}, ADMIN)
        assert again == {"node_id": "pc2", "rotated": False}
        with pytest.raises(HTTPException) as error:
            await coordinator.issue_credential("bad id", {}, ADMIN)
        assert error.value.status_code == 400
        # A role-less cluster credential may later take a CONTROL-issued PILOT role.
        from datetime import datetime, timedelta, timezone
        token = await create_enrollment_token(pool, "pilot", datetime.now(timezone.utc) + timedelta(minutes=5), "PILOT")
        credential = await enroll(pool, token, "pc2")
        assert await registered_install_mode(pool, "pc2") == "PILOT"
        assert not await authenticate_agent(pool, "pc2", first["credential"])
        assert await authenticate_agent(pool, "pc2", credential)
        # The kept role survives a later cluster re-issue.
        await issue_node_credential(pool, "pc2", "stale")
        assert await registered_install_mode(pool, "pc2") == "PILOT"
    asyncio.run(isolated(scenario))
