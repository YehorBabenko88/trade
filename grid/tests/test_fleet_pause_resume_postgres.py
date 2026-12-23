"""Pause and resume of the whole system through the fleet gate, on PostgreSQL."""
import asyncio
import os
import uuid

import pytest

from grid import fleet_control
from grid.control_plane import ensure_control_schema, command_result
from grid.enrollment import ensure_enrollment_schema
from grid.runtime_gate import ensure_runtime_gate, market_work_allowed

pytestmark = pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"), reason="POSTGRES_DSN not set")


def _with_pool(body):
    async def run():
        import asyncpg
        schema = "fleet_" + uuid.uuid4().hex[:10]
        admin = await asyncpg.connect(os.environ["POSTGRES_DSN"])
        await admin.execute(f"CREATE SCHEMA {schema}")
        pool = await asyncpg.create_pool(os.environ["POSTGRES_DSN"], min_size=1, max_size=3,
                                         server_settings={"search_path": schema})
        try:
            await ensure_control_schema(pool)
            await ensure_enrollment_schema(pool)
            await ensure_runtime_gate(pool)
            await body(pool)
        finally:
            await pool.close()
            await admin.execute(f"DROP SCHEMA {schema} CASCADE")
            await admin.close()
    asyncio.run(run())


async def _ack_all(pool):
    for row in await pool.fetch("SELECT id FROM agent_commands WHERE status<>'done'"):
        assert await command_result(pool, row["id"], True, {"state": "ok"})


NODES = {"pc1": {}, "pc2": {}}


def test_start_opens_active_only_after_every_pc_acknowledges():
    async def body(pool):
        assert not await market_work_allowed(pool)          # INFRA_ONLY by default
        view = await fleet_control.resume_fleet(pool, NODES, "api:test")
        assert view["state"] == "RESUMING"
        assert not await market_work_allowed(pool)
        await _ack_all(pool)
        assert (await fleet_control.fleet_view(pool))["state"] == "ACTIVE"
        assert await market_work_allowed(pool)
    _with_pool(body)


def test_pause_closes_the_gate_before_any_pc_answers_and_resume_reopens_it():
    async def body(pool):
        await fleet_control.resume_fleet(pool, NODES, "api:test")
        await _ack_all(pool)
        view = await fleet_control.pause_fleet(pool, NODES, "api:test")
        assert view["state"] == "STOPPING"                  # no ACK needed to stop new work
        assert not await market_work_allowed(pool)
        stops = await pool.fetch("SELECT node_id FROM agent_commands WHERE action='stop'")
        assert sorted(r["node_id"] for r in stops) == ["pc1", "pc2"]
        await _ack_all(pool)
        assert (await fleet_control.fleet_view(pool))["state"] == "STOPPED"
        again = await fleet_control.pause_fleet(pool, NODES, "api:test")   # idempotent
        assert again["state"] == "STOPPED"
        await fleet_control.resume_fleet(pool, NODES, "api:test")
        await _ack_all(pool)
        assert (await fleet_control.fleet_view(pool))["state"] == "ACTIVE"
    _with_pool(body)


def test_a_pending_resume_cannot_reopen_active_behind_a_pause():
    async def body(pool):
        await fleet_control.resume_fleet(pool, NODES, "api:test")   # start commands unanswered
        await fleet_control.pause_fleet(pool, NODES, "api:test")
        await _ack_all(pool)                                         # late start ACKs + stop ACKs
        view = await fleet_control.fleet_view(pool)
        assert view["state"] == "STOPPED"
        assert not await market_work_allowed(pool)
        status = await pool.fetchval("SELECT status FROM fleet_operations WHERE action='RESUME'")
        assert status == "SUPERSEDED"
    _with_pool(body)

def test_concurrent_resume_requests_enqueue_one_operation():
    async def body(pool):
        first, second = await asyncio.gather(
            fleet_control.resume_fleet(pool, NODES, "api:test"),
            fleet_control.resume_fleet(pool, NODES, "api:test"),
        )
        assert first["state"] == second["state"] == "RESUMING"
        assert await pool.fetchval("SELECT count(*) FROM fleet_operations") == 1
        assert await pool.fetchval("SELECT count(*) FROM agent_commands") == len(NODES)
    _with_pool(body)


def test_failed_fanout_rolls_back_operation_and_commands(monkeypatch):
    insert = fleet_control.insert_command

    async def fail_second(con, node_id, action, payload):
        if node_id == "pc2":
            raise RuntimeError("fanout interrupted")
        return await insert(con, node_id, action, payload)

    async def body(pool):
        monkeypatch.setattr(fleet_control, "insert_command", fail_second)
        with pytest.raises(RuntimeError, match="fanout interrupted"):
            await fleet_control.resume_fleet(pool, NODES, "api:test")
        assert (await fleet_control.fleet_view(pool))["state"] == "INFRA_ONLY"
        assert await pool.fetchval("SELECT count(*) FROM fleet_operations") == 0
        assert await pool.fetchval("SELECT count(*) FROM agent_commands") == 0
    _with_pool(body)


def test_coordinator_serves_fleet_routes_behind_the_token():
    import inspect
    from grid import coordinator
    paths = {getattr(r, "path", None) for r in coordinator.app.routes}
    assert {"/fleet/state", "/fleet/pause", "/fleet/resume"} <= paths
    for fn in (coordinator.fleet_state_route, coordinator.fleet_pause_route,
               coordinator.fleet_resume_route):
        assert "auth(x_grid_token)" in inspect.getsource(fn)
