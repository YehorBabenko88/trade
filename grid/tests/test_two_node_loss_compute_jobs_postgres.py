"""Real PostgreSQL: math.backtest.v1 jobs survive the loss of 1 and 2 of 3 nodes.

Uses the production Grid schema (Database.ensure_schema + apply_migrations)
in a throwaway schema, the production MLDispatcher / accept_assigned_job /
MLOrchestratorService.recover lease machinery, the production history
producer over real ohlcv_1m/candles_1m/derivatives_metrics rows, and a FAKE
Math CLI subprocess (tests/_compute_job_support.py). Nodes are simulated in
one process: a "lost" node is one that holds a lease and stops renewing it
and stops heartbeating (drops out of the dispatcher's node view). Lease
expiry is real database time (short leases), not a mocked clock.

Requires POSTGRES_DSN (like the other *_postgres tests); skipped otherwise.
"""
import asyncio
import json
import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"),
                                reason="POSTGRES_DSN not set (real PostgreSQL integration)")

from grid.compute_jobs import COMPUTE_JOB_TYPES  # noqa: E402
from _compute_job_support import PYTHON, T0, fake_env, install_fake_math, request_body, sample_rows  # noqa: E402

NODE = {"cpu_pct": 5.0, "ram_available": 64 * 1024 ** 3, "disk_free": 500 * 1024 ** 3,
        "cpu_count": 16, "pressure_state": "NORMAL", "disk_pressure_state": "NORMAL",
        "math_runtime": {"ready": True, "entry": "math_backtest", "job_types": ["math.backtest.v1"]}}


class Grid:
    """Throwaway schema + CONTROL-side services + simulated nodes."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.alive = {}

    async def __aenter__(self):
        import asyncpg
        from grid.db import Database
        from grid.migrations import apply_migrations
        from grid.ml_artifact_store import LocalArtifactStore
        dsn = os.environ["POSTGRES_DSN"]
        self.schema = "compute_jobs_" + uuid.uuid4().hex
        self.admin = await asyncpg.connect(dsn)
        await self.admin.execute(f'CREATE SCHEMA "{self.schema}"')

        async def setup(conn):
            await conn.execute(f'SET search_path TO "{self.schema}"')
        self.pool = await asyncpg.create_pool(dsn, min_size=1, max_size=6, setup=setup)
        db = Database()
        db.pool = self.pool
        await db.ensure_schema()
        await apply_migrations(self.pool)
        o, t, d = sample_rows("BTCUSDT", minutes=3)
        for r in o:
            await self.pool.execute("""INSERT INTO ohlcv_1m(symbol,ts,open,high,low,close,volume,turnover)
              VALUES('BTCUSDT',$1,$2,$3,$4,$5,$6,$7)""", r["ts"], r["open"], r["high"], r["low"],
                                    r["close"], r["volume"], r["turnover"])
        for r in t:
            await self.pool.execute("""INSERT INTO candles_1m(symbol,ts,open,high,low,close,buy_volume,
              sell_volume,delta,trade_count) VALUES('BTCUSDT',$1,1,1,1,1,$2,$3,$2::numeric-$3::numeric,$4)""",
                                    r["ts"], r["buy_volume"], r["sell_volume"], r["trade_count"])
        for r in d:
            await self.pool.execute("""INSERT INTO derivatives_metrics(symbol,ts,open_interest,funding_rate,
              mark_price,index_price,extra) VALUES('BTCUSDT',$1,$2,$3,$4,$5,$6::jsonb)""", r["ts"],
                                    r["open_interest"], r["funding_rate"], r["mark_price"],
                                    r["index_price"], r["extra"])
        self.store = LocalArtifactStore(self.tmp / "artifacts")
        self.fake = install_fake_math(self.tmp / "fake-math")
        return self

    async def __aexit__(self, *exc):
        await self.pool.close()
        await self.admin.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        await self.admin.close()

    def http(self):
        import httpx
        from fastapi import FastAPI, HTTPException
        import grid.compute_jobs as cj

        def auth(token):
            if token != "secret":
                raise HTTPException(401, "bad grid token")

        async def node_auth(node_id, cred, token):
            auth(token)
        app = FastAPI()
        app.include_router(cj.build_router(lambda: self.pool, auth, node_auth, lambda: self.store))
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://grid",
                                 headers={"x-grid-token": "secret"})

    async def nodes(self):
        return {n: dict(v) for n, v in self.alive.items()}

    async def control_tick(self):
        """One leader tick: requeue expired leases, then dispatch by capacity."""
        from grid.ml_concurrency import acquire_service_lease
        from grid.ml_dispatcher import MLDispatcher
        from grid.ml_orchestrator_service import MLOrchestratorService
        svc = getattr(self, "svc", None) or MLOrchestratorService(self.pool, None, None)
        self.svc = svc
        assert await acquire_service_lease(self.pool, "ml-orchestrator-leader", svc.owner, 30)
        assert await svc.recover()
        return await MLDispatcher(self.pool, self.nodes)(4, leader_owner=svc.owner)

    async def dispatch_until_assigned(self, timeout=15):
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            out = await self.control_tick()
            if out:
                return out
            await asyncio.sleep(0.25)
        raise AssertionError("job was not re-dispatched")

    async def job_row(self, job_id):
        return await self.pool.fetchrow("SELECT * FROM ml_jobs WHERE id=$1", uuid.UUID(job_id))

    async def node_takes_and_dies(self, node_id):
        """Node accepts its assignment with a 1 s lease, then is lost."""
        from grid.ml_worker_protocol import accept_assigned_job
        job = await accept_assigned_job(self.pool, node_id, lease_seconds=1, job_types=COMPUTE_JOB_TYPES)
        assert job is not None
        self.alive.pop(node_id)  # stops heartbeating
        await asyncio.sleep(1.3)  # and never renews: lease expires
        return job

    async def node_runs(self, node_id, strategy_env=None, renew_every=30):
        import grid.compute_jobs as cj
        from grid.ml_worker_protocol import accept_assigned_job
        job = await accept_assigned_job(self.pool, node_id, lease_seconds=120, job_types=COMPUTE_JOB_TYPES)
        assert job is not None
        return job, await cj.execute_local_math_job(
            self.pool, job, node_id, self.store, python=PYTHON,
            workspace_root=self.tmp / ("ws-" + node_id), renew_every=renew_every,
            env=strategy_env or fake_env(self.fake))


def _run(coro):
    asyncio.run(coro)


async def _submit(grid, strategy="ok"):
    async with grid.http() as http:
        r = await http.post("/compute/jobs", json=request_body(strategy))
        assert r.status_code == 200, r.text
        return r.json()["job_id"]


def test_lost_node_job_is_requeued_and_completed_by_another_node(tmp_path):
    async def scenario():
        import grid.compute_jobs as cj
        from grid.compute_history import market_history_bytes
        async with Grid(tmp_path) as g:
            g.alive = {"pc-a": dict(NODE, cpu_pct=1.0), "pc-b": dict(NODE, cpu_pct=30.0)}
            job_id = await _submit(g)
            first = await g.control_tick()
            assert [d["node_id"] for d in first] == ["pc-a"]  # most headroom wins
            dead = await g.node_takes_and_dies("pc-a")

            again = await g.dispatch_until_assigned()
            assert [d["node_id"] for d in again] == ["pc-b"]
            row = await g.job_row(job_id)
            assert row["error"] == "recovered after expired lease"

            # The lost node cannot read inputs for, or finalize, the job any more.
            assert await cj.history_for_lease(g.pool, job_id, "pc-a", dead["lease_generation"],
                                              "BTCUSDT") is None
            job, final = await g.node_runs("pc-b")
            assert final["status"] == "done" and final["result_status"] == "COMPLETED"
            assert await cj.finalize_math_job(g.pool, g.store, job_id, "pc-a",
                                              dead["lease_generation"], uuid.uuid4()) is None
            row = await g.job_row(job_id)
            assert (row["status"], row["lease_owner"], row["attempts"]) == ("done", "pc-b", 2)

            async with g.http() as http:
                j = (await http.get(f"/compute/jobs/{job_id}")).json()
                assert j["status"] == "done" and j["result_available"] and j["node_id"] == "pc-b"
                res = await http.get(f"/compute/jobs/{job_id}/result")
                assert res.status_code == 200
                result = json.loads(res.content)
                assert result["schema"] == "math.backtest.result.v1" and result["job_id"] == job_id
                hist, sha = await market_history_bytes(g.pool, "BTCUSDT", T0, T0 + 120_000)
                assert result["history_sha256"] == {"BTCUSDT": sha}
                assert result["metrics"] == {"candles": 3}
                listed = (await http.get("/compute/jobs?limit=5")).json()["jobs"]
                assert [x["job_id"] for x in listed] == [job_id]
    _run(scenario())


def test_two_of_three_nodes_lost_remaining_node_completes(tmp_path):
    async def scenario():
        async with Grid(tmp_path) as g:
            g.alive = {"pc-a": dict(NODE, cpu_pct=1.0), "pc-b": dict(NODE, cpu_pct=20.0),
                       "pc-c": dict(NODE, cpu_pct=40.0)}
            job_id = await _submit(g)
            assert [d["node_id"] for d in await g.control_tick()] == ["pc-a"]
            await g.node_takes_and_dies("pc-a")
            assert [d["node_id"] for d in await g.dispatch_until_assigned()] == ["pc-b"]
            await g.node_takes_and_dies("pc-b")
            assert [d["node_id"] for d in await g.dispatch_until_assigned()] == ["pc-c"]
            _, final = await g.node_runs("pc-c")
            assert final["status"] == "done"
            row = await g.job_row(job_id)
            assert (row["status"], row["lease_owner"], row["attempts"], row["max_attempts"]) == \
                ("done", "pc-c", 3, 3)
    _run(scenario())


def test_routes_cancel_result_and_capability_filter(tmp_path):
    async def scenario():
        async with Grid(tmp_path) as g:
            g.alive = {"no-math": {k: v for k, v in NODE.items() if k != "math_runtime"}}
            job_id = await _submit(g)
            assert await g.control_tick() == []  # never placed without math_runtime
            async with g.http() as http:
                assert (await http.get(f"/compute/jobs/{job_id}/result")).status_code == 409
                assert (await http.get(f"/compute/jobs/{uuid.uuid4()}")).status_code == 404
                c = await http.post(f"/compute/jobs/{job_id}/cancel")
                assert c.status_code == 200 and c.json()["status"] == "failed" and c.json()["cancelled"]
                assert (await http.post(f"/compute/jobs/{job_id}/cancel")).status_code == 409
                assert (await http.get(f"/compute/jobs/{job_id}/result")).status_code == 404
                # history route is lease-fenced for nodes
                r = await http.get(f"/ml/jobs/{job_id}/math/history/BTCUSDT",
                                   params={"node_id": "no-math", "lease_generation": 1})
                assert r.status_code == 409

            # Math refusal (exit 2) finalizes as failed with Math's code and keeps the result.
            g.alive = {"pc-a": dict(NODE)}
            refused = await _submit(g, "refuse")
            assert [d["node_id"] for d in await g.control_tick()] == ["pc-a"]
            _, final = await g.node_runs("pc-a")
            assert final["status"] == "failed" and final["error"] == "UNKNOWN_STRATEGY"
            async with g.http() as http:
                j = (await http.get(f"/compute/jobs/{refused}")).json()
                assert j["status"] == "failed" and j["error"] == "MATH_REFUSED: UNKNOWN_STRATEGY"
                assert json.loads((await http.get(f"/compute/jobs/{refused}/result")).content)["status"] == "FAILED"
    _run(scenario())


def test_cancel_while_running_stops_the_math_process(tmp_path):
    async def scenario():
        async with Grid(tmp_path) as g:
            g.alive = {"pc-a": dict(NODE)}
            job_id = await _submit(g, "sleep")
            assert await g.control_tick()
            running = asyncio.create_task(g.node_runs("pc-a", renew_every=0.2))
            await asyncio.sleep(1.0)
            async with g.http() as http:
                assert (await http.post(f"/compute/jobs/{job_id}/cancel")).status_code == 200
            with pytest.raises(RuntimeError, match="lease lost"):
                await asyncio.wait_for(running, 15)
            row = await g.job_row(job_id)
            assert row["status"] == "failed" and row["error"].startswith("CANCELLED")
    _run(scenario())


async def _lease_and_fetch_then_expire(g, node_id):
    """Node leases, receives (pins) the history, then is lost and its lease expires."""
    import grid.compute_jobs as cj
    from grid.ml_worker_protocol import accept_assigned_job
    job = await accept_assigned_job(g.pool, node_id, lease_seconds=60, job_types=COMPUTE_JOB_TYPES)
    data, sha = await cj.history_for_lease(g.pool, job["id"], node_id, job["lease_generation"],
                                           "BTCUSDT")
    g.alive.pop(node_id)
    await g.pool.execute("UPDATE ml_jobs SET lease_until=clock_timestamp()-interval '1 second' "
                         "WHERE id=$1", job["id"])
    return job, sha


def test_retry_with_unchanged_history_completes_with_pinned_input(tmp_path):
    async def scenario():
        async with Grid(tmp_path) as g:
            g.alive = {"pc-a": dict(NODE, cpu_pct=1.0), "pc-b": dict(NODE, cpu_pct=30.0)}
            job_id = await _submit(g)
            await g.control_tick()
            _, sha = await _lease_and_fetch_then_expire(g, "pc-a")
            assert [d["node_id"] for d in await g.dispatch_until_assigned()] == ["pc-b"]
            _, final = await g.node_runs("pc-b")
            assert final["status"] == "done"
            async with g.http() as http:
                result = json.loads((await http.get(f"/compute/jobs/{job_id}/result")).content)
            assert result["history_sha256"] == {"BTCUSDT": sha}
    _run(scenario())


def test_history_changed_after_first_lease_is_a_typed_refusal_not_a_silent_recompute(tmp_path):
    async def scenario():
        import grid.compute_jobs as cj
        async with Grid(tmp_path) as g:
            g.alive = {"pc-a": dict(NODE, cpu_pct=1.0), "pc-b": dict(NODE, cpu_pct=30.0)}
            job_id = await _submit(g)
            await g.control_tick()
            await _lease_and_fetch_then_expire(g, "pc-a")
            # A corrected historical row lands between the two attempts.
            await g.pool.execute("UPDATE ohlcv_1m SET close=close+1 WHERE symbol='BTCUSDT' "
                                 "AND ts=(SELECT min(ts) FROM ohlcv_1m WHERE symbol='BTCUSDT')")
            assert [d["node_id"] for d in await g.dispatch_until_assigned()] == ["pc-b"]
            with pytest.raises(cj.ComputeJobError) as err:
                await g.node_runs("pc-b")
            assert err.value.code == "HISTORY_CHANGED"
            row = await g.job_row(job_id)
            assert row["status"] == "failed" and row["error"].startswith("HISTORY_CHANGED: BTCUSDT")
            async with g.http() as http:
                assert (await http.get(f"/compute/jobs/{job_id}/result")).status_code == 404
    _run(scenario())


def test_finalize_refuses_valid_looking_result_with_wrong_history_digest(tmp_path):
    async def scenario():
        import hashlib
        import grid.compute_jobs as cj
        from grid.compute_history import canonical_json
        from grid.ml_worker_protocol import accept_assigned_job
        async with Grid(tmp_path) as g:
            g.alive = {"pc-a": dict(NODE, cpu_pct=1.0)}
            job_id = await _submit(g)
            await g.control_tick()
            job = await accept_assigned_job(g.pool, "pc-a", lease_seconds=60, job_types=COMPUTE_JOB_TYPES)
            gen = job["lease_generation"]
            await cj.history_for_lease(g.pool, job_id, "pc-a", gen, "BTCUSDT")
            request = cj.job_request(job)
            forged = {"schema": "math.backtest.result.v1", "job_id": job_id, "status": "COMPLETED",
                      "error": None, "request_sha256": hashlib.sha256(canonical_json(request)).hexdigest(),
                      "history_sha256": {"BTCUSDT": "1" * 64}, "metrics": {}, "trades": 0,
                      "math_version": "x", "execution_authority": False, "trading_authorized": False}
            saved = g.store.put_bytes(canonical_json(forged))
            reg = await cj.register_result_artifact(g.pool, job["id"], "pc-a", gen, saved)
            with pytest.raises(cj.ComputeJobError) as err:
                await cj.finalize_math_job(g.pool, g.store, job_id, "pc-a", gen, reg["artifact_id"])
            assert err.value.code == "RESULT_INVALID"
            row = await g.job_row(job_id)
            assert row["status"] == "running"  # not marked done; retried after lease expiry
    _run(scenario())


def test_generic_worker_claim_paths_lease_math_jobs(tmp_path):
    """Candidate workers lease typed kinds: the generic DB-less claim must include Math jobs."""
    async def scenario():
        from grid.ml_transport import claim
        async with Grid(tmp_path) as g:
            g.alive = {"pc-a": dict(NODE, cpu_pct=1.0)}
            job_id = await _submit(g)
            assert [d["node_id"] for d in await g.control_tick()] == ["pc-a"]
            leased = await claim(g.pool, "pc-a")
            assert leased is not None and leased["id"] == job_id
            assert leased["job_type"] == "math.backtest.v1"
    _run(scenario())


def test_artifact_from_an_earlier_lease_cannot_be_finalized_by_the_new_holder(tmp_path):
    """Cross-generation replay (Math B #7707777937 / UNI B #7707786061)."""
    async def scenario():
        import hashlib
        import grid.compute_jobs as cj
        from grid.compute_history import canonical_json
        from grid.ml_worker_protocol import accept_assigned_job
        async with Grid(tmp_path) as g:
            g.alive = {"pc-a": dict(NODE, cpu_pct=1.0), "pc-b": dict(NODE, cpu_pct=30.0)}
            job_id = await _submit(g)
            await g.control_tick()
            a = await accept_assigned_job(g.pool, "pc-a", lease_seconds=60, job_types=COMPUTE_JOB_TYPES)
            _, sha = await cj.history_for_lease(g.pool, job_id, "pc-a", a["lease_generation"], "BTCUSDT")
            request = cj.job_request(a)
            valid = {"schema": "math.backtest.result.v1", "job_id": job_id, "status": "COMPLETED",
                     "error": None, "request_sha256": hashlib.sha256(canonical_json(request)).hexdigest(),
                     "history_sha256": {"BTCUSDT": sha}, "metrics": {}, "trades": 0,
                     "math_version": "x", "execution_authority": False, "trading_authorized": False}
            old = await cj.register_result_artifact(g.pool, job_id, "pc-a", a["lease_generation"],
                                                    g.store.put_bytes(canonical_json(valid)))
            # pc-a is lost before finalizing; pc-b takes the job over
            g.alive.pop("pc-a")
            await g.pool.execute("UPDATE ml_jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE id=$1",
                                 a["id"])
            assert [d["node_id"] for d in await g.dispatch_until_assigned()] == ["pc-b"]
            b = await accept_assigned_job(g.pool, "pc-b", lease_seconds=60, job_types=COMPUTE_JOB_TYPES)
            assert await cj.finalize_math_job(g.pool, g.store, job_id, "pc-b", b["lease_generation"],
                                              old["artifact_id"]) is None
            assert (await g.job_row(job_id))["status"] == "running"
            # positive control: the current holder's own upload finalizes, and only once
            mine = await cj.register_result_artifact(g.pool, job_id, "pc-b", b["lease_generation"],
                                                     g.store.put_bytes(canonical_json(valid)))
            final = await cj.finalize_math_job(g.pool, g.store, job_id, "pc-b", b["lease_generation"],
                                               mine["artifact_id"])
            assert final["status"] == "done"
            assert await cj.finalize_math_job(g.pool, g.store, job_id, "pc-b", b["lease_generation"],
                                              mine["artifact_id"]) is None
    _run(scenario())


def test_history_change_cannot_refuse_job_after_lease_expires_between_pin_and_refusal(tmp_path, monkeypatch):
    """Force the race with real database time, without sleeps or a second runner."""
    async def scenario():
        import grid.compute_jobs as cj
        from grid.ml_worker_protocol import accept_assigned_job
        async with Grid(tmp_path) as g:
            g.alive = {"pc-a": dict(NODE, cpu_pct=1.0), "pc-b": dict(NODE, cpu_pct=30.0)}
            job_id = await _submit(g)
            await g.control_tick()
            await _lease_and_fetch_then_expire(g, "pc-a")
            await g.pool.execute("UPDATE ohlcv_1m SET close=close+1 WHERE symbol='BTCUSDT' "
                                 "AND ts=(SELECT min(ts) FROM ohlcv_1m WHERE symbol='BTCUSDT')")
            assert [d["node_id"] for d in await g.dispatch_until_assigned()] == ["pc-b"]
            job = await accept_assigned_job(g.pool, "pc-b", lease_seconds=60, job_types=COMPUTE_JOB_TYPES)
            assert job is not None
            original_pin = cj._pin_history
            async def pin_then_expire(*args, **kwargs):
                pinned = await original_pin(*args, **kwargs)
                assert pinned is not None
                await g.pool.execute("UPDATE ml_jobs SET lease_until=clock_timestamp()-interval '1 second' "
                                     "WHERE id=$1", job["id"])
                return pinned
            before_row = await g.job_row(job_id)
            before = await g.pool.fetchval("SELECT count(*) FROM ml_resource_reservations WHERE job_id=$1",
                                           job["id"])
            assert before > 0
            monkeypatch.setattr(cj, "_pin_history", pin_then_expire)
            async with g.http() as http:
                response = await http.get(f"/ml/jobs/{job_id}/math/history/BTCUSDT",
                                          params={"node_id": "pc-b", "lease_generation": job["lease_generation"]})
            assert response.status_code == 409, response.text
            row = await g.job_row(job_id)
            assert row["status"] == "running"
            assert row["error"] == before_row["error"]
            assert await g.pool.fetchval("SELECT count(*) FROM ml_resource_reservations WHERE job_id=$1",
                                         job["id"]) == before
    _run(scenario())


def test_finalize_refuses_when_lease_expires_during_verification(tmp_path, monkeypatch):
    """The final status write is fenced by lease expiry, not only the initial SELECT."""
    async def scenario():
        import hashlib
        import time
        import grid.compute_jobs as cj
        from grid.compute_history import canonical_json
        from grid.ml_worker_protocol import accept_assigned_job
        async with Grid(tmp_path) as g:
            g.alive = {"pc-a": dict(NODE, cpu_pct=1.0)}
            job_id = await _submit(g)
            await g.control_tick()
            a = await accept_assigned_job(g.pool, "pc-a", lease_seconds=60, job_types=COMPUTE_JOB_TYPES)
            _, sha = await cj.history_for_lease(g.pool, job_id, "pc-a", a["lease_generation"], "BTCUSDT")
            request = cj.job_request(a)
            valid = {"schema": "math.backtest.result.v1", "job_id": job_id, "status": "COMPLETED",
                     "error": None, "request_sha256": hashlib.sha256(canonical_json(request)).hexdigest(),
                     "history_sha256": {"BTCUSDT": sha}, "metrics": {}, "trades": 0,
                     "math_version": "x", "execution_authority": False, "trading_authorized": False}
            up = await cj.register_result_artifact(g.pool, job_id, "pc-a", a["lease_generation"],
                                                   g.store.put_bytes(canonical_json(valid)))
            original = cj.validate_result

            def slow_validate(*args, **kwargs):
                time.sleep(0.8)  # verification outlasts the remaining lease
                return original(*args, **kwargs)

            monkeypatch.setattr(cj, "validate_result", slow_validate)
            await g.pool.execute("UPDATE ml_jobs SET lease_until=clock_timestamp()+interval '300 milliseconds' "
                                 "WHERE id=$1", a["id"])
            assert await cj.finalize_math_job(g.pool, g.store, job_id, "pc-a", a["lease_generation"],
                                              up["artifact_id"]) is None
            row = await g.job_row(job_id)
            assert row["status"] == "running"  # rolled back: recovery stays with lease expiry
            art = await g.pool.fetchrow("SELECT artifact_type FROM ml_artifacts WHERE id=$1::uuid",
                                        up["artifact_id"])
            assert art["artifact_type"] == cj.UPLOAD_ARTIFACT_TYPE
            # positive control: with a live lease the same upload finalizes
            monkeypatch.setattr(cj, "validate_result", original)
            await g.pool.execute("UPDATE ml_jobs SET lease_until=clock_timestamp()+interval '60 seconds' "
                                 "WHERE id=$1", a["id"])
            final = await cj.finalize_math_job(g.pool, g.store, job_id, "pc-a", a["lease_generation"],
                                               up["artifact_id"])
            assert final["status"] == "done"
    _run(scenario())


def test_batch_spreads_symbols_over_pcs_by_capacity(tmp_path):
    """One request for many symbols becomes one job per symbol; the dispatcher
    gives a stronger PC more parts and a weak PC at least what it can carry."""
    async def scenario():
        import grid.compute_jobs as cj
        symbols = [f"S{i}USDT" for i in range(8)]
        async with Grid(tmp_path) as g:
            g.alive = {"pc-big": dict(NODE, cpu_count=8, cpu_pct=5.0),
                       "pc-mid": dict(NODE, cpu_count=6, cpu_pct=5.0),
                       "pc-small": dict(NODE, cpu_count=4, cpu_pct=5.0)}
            async with g.http() as http:
                r = await http.post("/compute/batches", json=request_body(symbols=symbols))
                assert r.status_code == 200, r.text
                batch = r.json()
                assert batch["size"] == 8 and batch["state"] == "queued"
                assert [j["request"]["symbols"] for j in batch["jobs"]] == [[s] for s in symbols]
                from grid.ml_concurrency import acquire_service_lease
                from grid.ml_dispatcher import MLDispatcher
                from grid.ml_orchestrator_service import MLOrchestratorService
                svc = MLOrchestratorService(g.pool, None, None)
                assert await acquire_service_lease(g.pool, "ml-orchestrator-leader", svc.owner, 30)
                placed = await MLDispatcher(g.pool, g.nodes)(8, leader_owner=svc.owner)
                per = {}
                for d in placed:
                    per[d["node_id"]] = per.get(d["node_id"], 0) + 1
                assert set(per) == {"pc-big", "pc-mid", "pc-small"}
                assert per["pc-big"] >= per["pc-mid"] >= per["pc-small"] >= 1
                state = (await http.get(f"/compute/batches/{batch['batch_id']}")).json()
                assert state["state"] == "running" and state["nodes"] == sorted(per)
                assert (await http.get(f"/compute/batches/{uuid.uuid4()}")).status_code == 404
                bad = dict(request_body(), symbols=[])
                assert (await http.post("/compute/batches", json=bad)).status_code == 400
            assert cj.batch_state(["done", "done"]) == "done"
            assert cj.batch_state(["done", "failed"]) == "failed"
            assert cj.batch_state(["queued"]) == "queued"
    _run(scenario())
