"""Real PostgreSQL: experiment protocol storage, simulation adapters, campaigns
on compute jobs and paper-forward of a frozen strategy.

Production schema (Database.ensure_schema + apply_migrations) in a throwaway
schema, the production history producer over real ohlcv_1m rows, and the REAL
Math (``math_backtest`` from the monorepo) both in-process (experiments) and
as the ``run-experiment`` subprocess of compute jobs (campaigns). Market data
is a synthetic AR(1) price process; all tokens are obvious fakes.

Requires POSTGRES_DSN; skipped otherwise.
"""
import asyncio
import json
import math
import os
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"),
                                reason="POSTGRES_DSN not set (real PostgreSQL integration)")

T0 = 1_767_225_600_000          # 2026-01-01T00:00:00Z
STEP = 300_000
NBARS = 2400
MATH_PYTHON_PATH = str(Path(__file__).resolve().parents[2] / "math" / "python")
READ = "fake-read-token-" + "r" * 24
OPERATOR = "fake-operator-token-" + "o" * 24


def dt(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def ar_rows(symbol, seed, phi=0.5, sd=0.002, nbars=NBARS):
    rng = random.Random(seed)
    p, prev, out = 100.0, 0.0, []
    for b in range(nbars):
        e = phi * prev + rng.gauss(0, sd)
        prev = e
        for m in range(5):
            o, c = p * math.exp(e * m / 5), p * math.exp(e * (m + 1) / 5)
            out.append((symbol, dt(T0 + (b * 5 + m) * 60_000), round(o, 6), round(max(o, c) * 1.00005, 6),
                        round(min(o, c) * 0.99995, 6), round(c, 6), 1.0, round(c, 6)))
        p *= math.exp(e)
    return out


def spec(**kw):
    raw = {"name": "ar-lag", "data": {"timeframe": "5m", "symbols": ["BTCUSDT"]},
           "features": [{"id": "f0", "method": "momentum", "window": 8}],
           "entry": {"mode": "linear_forecast", "forecast": {"feature": "f0", "min_edge_bps": 0}},
           "exit": {"max_holding_bars": 1},
           "cost_model": {"taker_fee_rate": 0.0, "maker_fee_rate": 0.0, "fallback_half_spread_bps": 0.5,
                          "fallback_slippage_bps": 0.5, "funding": "none"},
           "search": [{"path": "entry.forecast.min_edge_bps", "values": [0, 2]}]}
    raw.update(kw)
    return raw


PROTOCOL = {"folds": 4, "min_trades": 10, "bootstrap": 100}
DEV_END = T0 + (NBARS - 1) * STEP


class Grid:
    def __init__(self, tmp_path, max_size=8):
        self.tmp = tmp_path
        self.max_size = max_size

    async def __aenter__(self):
        import asyncpg
        from grid.db import Database
        from grid.migrations import apply_migrations
        from grid.ml_artifact_store import LocalArtifactStore
        dsn = os.environ["POSTGRES_DSN"]
        self.schema = "research_" + uuid.uuid4().hex
        self.admin = await asyncpg.connect(dsn)
        await self.admin.execute(f'CREATE SCHEMA "{self.schema}"')

        async def setup(conn):
            await conn.execute(f'SET search_path TO "{self.schema}"')
        self.pool = await asyncpg.create_pool(dsn, min_size=1, max_size=self.max_size, setup=setup)
        db = Database()
        db.pool = self.pool
        await db.ensure_schema()
        await apply_migrations(self.pool)
        from grid.instrument_lifecycle import ensure_instrument_schema
        await ensure_instrument_schema(self.pool)
        for i, s in enumerate(("BTCUSDT", "ETHUSDT")):
            await self.pool.copy_records_to_table(
                "ohlcv_1m", records=ar_rows(s, 3 + i),
                columns=["symbol", "ts", "open", "high", "low", "close", "volume", "turnover"])
            await self.pool.execute("INSERT INTO instruments(symbol,status) VALUES($1,'Trading')", s)
        self.store = LocalArtifactStore(self.tmp / "artifacts")
        return self

    async def __aexit__(self, *exc):
        await self.pool.close()
        await self.admin.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        await self.admin.close()

    def http(self):
        import httpx
        from fastapi import FastAPI, HTTPException
        from grid import research_experiments as rx

        def read_auth(token):
            if token not in (READ, OPERATOR):
                raise HTTPException(401, "bad grid token")

        def operator_auth(token):
            if token != OPERATOR:
                raise HTTPException(401, "bad grid token")
        app = FastAPI()
        app.include_router(rx.build_router(lambda: self.pool, read_auth, operator_auth))
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://grid")


def _run(coro):
    asyncio.run(coro)


async def _experiment(g, raw=None, start=T0, end=DEV_END, protocol=PROTOCOL):
    from grid import research_experiments as rx
    sp = rx.normalize_spec(raw or spec())
    return await rx.create_experiment(g.pool, sp, symbols=["BTCUSDT"], peer=None, start_ms=start, end_ms=end,
                                      protocol=protocol)


def test_protocol_settings_are_part_of_experiment_identity(tmp_path):
    async def scenario():
        from grid import research_experiments as rx
        async with Grid(tmp_path) as g:
            first, made = await _experiment(g)
            assert made
            other, made = await _experiment(g, protocol={**PROTOCOL, "folds": 3})
            assert made and other["experiment_id"] != first["experiment_id"]
            same, made = await _experiment(g, protocol={**PROTOCOL, "seed": 0})
            assert not made and same["experiment_id"] == first["experiment_id"]
            for bad in ({"folds": 0}, {"unknown": True}, [], False):
                with pytest.raises(rx.ExperimentRefused, match="BAD_PROTOCOL"):
                    await _experiment(g, protocol=bad)
            assert await g.pool.fetchval("SELECT count(*) FROM research_experiments") == 2
    _run(scenario())


@pytest.mark.parametrize("corruption", ["oversized", "duplicate"])
def test_incomplete_attempt_ledger_cannot_complete_experiment(tmp_path, monkeypatch, corruption):
    async def scenario():
        from grid import research_experiments as rx
        async with Grid(tmp_path) as g:
            row, _ = await _experiment(g)
            eid = row["experiment_id"]
            owner = await rx.claim(g.pool, eid)
            monkeypatch.setattr(rx, "MAX_ATTEMPTS_PER_RUN", 2)
            numbers = [1, 2, 3] if corruption == "oversized" else [1, 1]
            result = {"dev_verdict": "REJECTED", "attempt_ledger": [
                {"attempt_no": n, "params": {"x": i}, "status": "FAILED"}
                for i, n in enumerate(numbers)]}
            with pytest.raises(rx.ExperimentRefused, match="BAD_ATTEMPT_LEDGER"):
                await rx.publish(g.pool, eid, owner, result)
            assert await g.pool.fetchval("SELECT count(*) FROM research_attempts") == 0
            assert await g.pool.fetchval("SELECT status FROM research_experiments WHERE experiment_id=$1", eid) == "RUNNING"
            # A stale worker remains fenced even when its payload is invalid.
            assert not await rx.publish(g.pool, eid, uuid.uuid4(), result)
    _run(scenario())


@pytest.mark.parametrize("changed", ["history", "book"])
def test_holdout_refuses_changed_inputs(tmp_path, changed):
    async def scenario():
        from grid import research_experiments as rx
        async with Grid(tmp_path) as g:
            row, _ = await _experiment(g)
            eid = row["experiment_id"]
            await rx.run_experiment(g.pool, eid)

            async def revised(*args):
                histories, books, hashes = await rx.load_inputs(*args)
                if changed == "history":
                    hashes["BTCUSDT"] = "0" * 64
                else:
                    books["BTCUSDT"] = [{"t": T0, "bids": [["99", "1"]], "asks": [["101", "1"]]}]
                return histories, books, hashes

            with pytest.raises(rx.ExperimentRefused, match="INPUT_DATA_CHANGED"):
                await rx.reveal_holdout(g.pool, eid, "test", loader=revised)
            assert await g.pool.fetchval("SELECT count(*) FROM research_holdout_reveals") == 0
            assert await g.pool.fetchval("SELECT holdout_state FROM research_experiments WHERE experiment_id=$1", eid) == "SEALED"
    _run(scenario())


def test_invalid_worker_ledger_marks_run_failed_without_partial_publication(tmp_path, monkeypatch):
    async def scenario():
        from types import SimpleNamespace
        from grid import research_experiments as rx
        async with Grid(tmp_path) as g:
            row, _ = await _experiment(g)
            eid = row["experiment_id"]
            monkeypatch.setattr(rx, "_math", lambda: SimpleNamespace(run_strategy_experiment=lambda req: {
                "dev_verdict": "REJECTED", "attempt_ledger": [{"attempt_no": 1}, {"attempt_no": 1}]}))
            result = await rx.run_experiment(g.pool, eid)
            assert result["status"] == "FAILED" and "BAD_ATTEMPT_LEDGER" in result["error"]
            assert await g.pool.fetchval("SELECT status FROM research_experiments WHERE experiment_id=$1", eid) == "FAILED"
            assert await g.pool.fetchval("SELECT count(*) FROM research_attempts") == 0
    _run(scenario())


@pytest.mark.parametrize("pool_size", [1, 8])
def test_parallel_holdout_reveals_serialize_by_lineage(tmp_path, monkeypatch, pool_size):
    async def scenario():
        from types import SimpleNamespace
        from grid import research_experiments as rx
        async with Grid(tmp_path, max_size=pool_size) as g:
            first, _ = await _experiment(g)
            second, _ = await _experiment(g, protocol={**PROTOCOL, "seed": 1})
            histories, books, hashes = await rx.load_inputs(g.pool, ["BTCUSDT"], None, "5m", T0, DEV_END)
            for row in (first, second):
                eid = row["experiment_id"]
                owner = await rx.claim(g.pool, eid)
                await rx.publish(g.pool, eid, owner, {
                    "dev_verdict": "OOS_RESEARCH_CANDIDATE", "attempt_ledger": [],
                    "history_sha256": hashes, "books_sha256": rx.sha256_hex(books)})

            async def slow_loader(*args):
                await asyncio.sleep(0.1)
                return await rx.load_inputs(*args)

            monkeypatch.setattr(rx, "_math", lambda: SimpleNamespace(run_strategy_experiment=lambda req: {
                "holdout": {"state": "REVEALED", "passed": True}, "dev_verdict": "OOS_RESEARCH_CANDIDATE"}))
            results = await asyncio.wait_for(asyncio.gather(*[
                rx.reveal_holdout(g.pool, r["experiment_id"], "test", loader=slow_loader)
                for r in (first, second)]), timeout=5)
            assert sorted(r["contaminated"] for r in results) == [False, True]
            assert sum(r["final_verdict"] == "HOLDOUT_PASSED" for r in results) == 1
    _run(scenario())


def test_experiment_ids_are_idempotent_and_claims_are_fenced(tmp_path):
    async def scenario():
        from grid import research_experiments as rx
        async with Grid(tmp_path) as g:
            made = await asyncio.gather(*[_experiment(g) for _ in range(6)])
            ids = {row["experiment_id"] for row, _ in made}
            assert len(ids) == 1 and sum(created for _, created in made) == 1
            eid = ids.pop()
            claims = await asyncio.gather(*[rx.claim(g.pool, eid) for _ in range(6)])
            assert sum(c is not None for c in claims) == 1
            first = next(c for c in claims if c is not None)
            # An abandoned attempt is reclaimed; the stale owner cannot publish.
            await g.pool.execute("""UPDATE research_experiments SET started_at=now()-interval '3 hours'
                WHERE experiment_id=$1""", eid)
            second = await rx.claim(g.pool, eid)
            assert second is not None and second != first
            fake = {"verdict": "REJECTED", "dev_verdict": "REJECTED", "attempt_ledger": [
                {"attempt_no": 1, "kind": "search", "fold": 1, "variant": None, "params": {}, "objective": None,
                 "status": "FAILED", "error": "x", "cpu_seconds": 0.0}], "compute": {}}
            assert await rx.publish(g.pool, eid, first, fake) is False
            assert await g.pool.fetchval("SELECT count(*) FROM research_attempts WHERE experiment_id=$1", eid) == 0
            assert await rx.publish(g.pool, eid, second, fake) is True
            assert await rx.publish(g.pool, eid, second, fake) is False      # DONE: no second publication
            assert await g.pool.fetchval("SELECT count(*) FROM research_attempts WHERE experiment_id=$1", eid) == 1
            with pytest.raises(Exception, match="append-only"):
                await g.pool.execute("UPDATE research_attempts SET status='OK'")
            with pytest.raises(Exception, match="immutable"):
                await g.pool.execute("UPDATE research_experiments SET cost_model='{}'::jsonb")
    _run(scenario())


def test_experiment_holdout_reveal_and_lineage_refusal_with_routes(tmp_path):
    async def scenario():
        from grid import research_experiments as rx
        async with Grid(tmp_path) as g:
            row, _ = await _experiment(g)
            eid = row["experiment_id"]
            out = await rx.run_experiment(g.pool, eid)
            assert out["status"] == "DONE" and out["verdict"] == "OOS_RESEARCH_CANDIDATE", out
            assert out["holdout_state"] == "SEALED"
            assert out["cpu_seconds_per_evaluation"] > 0
            assert await g.pool.fetchval("SELECT count(*) FROM research_attempts WHERE experiment_id=$1", eid) >= 8
            async with g.http() as http:
                view = (await http.get(f"/research/v1/experiments/{eid}", headers={"x-grid-token": READ})).json()
                hold = rx._json(row["data_version"])["holdout_start_ms"]
                assert view["result"]["holdout"] == {"state": "SEALED", "start_ms": hold}
                r = await http.post(f"/research/v1/experiments/{eid}/reveal", headers={"x-grid-token": READ})
                assert r.status_code == 401
                r = await http.post(f"/research/v1/experiments/{eid}/reveal", json={"reason": "final check"},
                                    headers={"x-grid-token": OPERATOR})
                assert r.status_code == 200, r.text
                revealed = r.json()
                assert revealed["holdout"]["state"] == "REVEALED" and "metrics" in revealed["holdout"]
                assert revealed["final_verdict"] == "HOLDOUT_PASSED", revealed["holdout"]
                again = (await http.post(f"/research/v1/experiments/{eid}/reveal",
                                         headers={"x-grid-token": OPERATOR})).json()
                assert again["idempotent"] is True
                # Planner/read views never carry holdout numbers or the holdout verdict.
                view = (await http.get(f"/research/v1/experiments/{eid}", headers={"x-grid-token": READ})).json()
                text = json.dumps(view)
                assert view["verdict"] == "OOS_RESEARCH_CANDIDATE" and "HOLDOUT_PASSED" not in text
                assert view["result"]["holdout"]["state"] == "REVEALED"
                assert set(view["result"]["holdout"]) == {"state", "start_ms"}
                listed = (await http.get("/research/v1/experiments", headers={"x-grid-token": READ})).json()
                assert "HOLDOUT_PASSED" not in json.dumps(listed)
                # Re-tuning the same lineage on the same (revealed) holdout is refused.
                tuned = spec(search=[{"path": "entry.forecast.min_edge_bps", "values": [1, 3]}])
                r = await http.post("/research/v1/experiments", headers={"x-grid-token": OPERATOR},
                                    json={"spec": tuned, "symbols": ["BTCUSDT"], "start_ms": T0, "end_ms": DEV_END,
                                          "protocol": PROTOCOL})
                assert r.status_code == 409 and r.json()["detail"]["error"] == "LINEAGE_HOLDOUT_REVEALED"
                # LLM proposals are counted for the lineage (DSR trials of the next experiment).
                lineage = view["lineage_sha256"]
                key = str(uuid.uuid4())
                body = {"lineage_sha256": lineage, "source": "llm", "idempotency_key": key,
                        "proposals": [{"kind": "llm_proposal", "params": {"min_edge_bps": 7}, "status": "REJECTED"}]}
                a = (await http.post("/research/v1/attempts", json=body, headers={"x-grid-token": OPERATOR})).json()
                b = (await http.post("/research/v1/attempts", json=body, headers={"x-grid-token": OPERATOR})).json()
                assert a["inserted"] == 1 and b["inserted"] == 0 and b["idempotent"] is True
            reveals = await g.pool.fetch("SELECT * FROM research_holdout_reveals")
            assert len(reveals) == 1 and reveals[0]["contaminated"] is False
            with pytest.raises(Exception, match="append-only"):
                await g.pool.execute("DELETE FROM research_holdout_reveals")
            with pytest.raises(Exception, match="sealed again"):
                await g.pool.execute("UPDATE research_experiments SET holdout_state='SEALED'")
    _run(scenario())


def test_series_composition_hypothesis_runs_through_the_protocol_adapter(tmp_path):
    async def scenario():
        from grid.scientific_hypotheses import HypothesisSpec
        from grid.scientific_memory import register_hypothesis
        from grid.scientific_simulation_gate import (PROTOCOL_SIMULATION_VERSION, PROTOCOL_VERDICT_STATUS,
                                                     ScientificSimulationGate)
        async with Grid(tmp_path) as g:
            h = await register_hypothesis(g.pool, HypothesisSpec(
                "series-composition-v1", "momentum", 300000, 1, "series-composition-v1",
                {"timeframe": "5m", "method": "momentum", "window": 16}))
            await g.pool.execute("""INSERT INTO scientific_composition_runs(run_id,symbol,as_of_ms,result)
                VALUES('r1','BTCUSDT',$1,$2::jsonb)""", DEV_END, json.dumps({"runs": [
                {"selected_method": "momentum", "timeframe": "5m", "status": "OOS_RESEARCH_CANDIDATE"}]}))
            # An unregistered method waits with a clear reason.
            other = await register_hypothesis(g.pool, HypothesisSpec("unknown-v9", "x", 60000, 1, "v9", {}))
            await g.pool.execute("UPDATE scientific_hypotheses SET status='VALIDATED' WHERE id=$1", other["id"])
            await g.pool.execute("""INSERT INTO scientific_hypothesis_evidence(id,hypothesis_id,experiment_key,symbol,
                regime,split_key,sample_count,mean_return_bps,hit_rate,cost_bps,dataset_cutoff,passed,metrics)
                VALUES($1,$2,'k','BTCUSDT','R','S',40,3,.6,1,$3,true,'{}'::jsonb)""", uuid.uuid4(), other["id"],
                                 dt(T0))
            gate = ScientificSimulationGate(g.pool)
            cutoff = dt(DEV_END) + timedelta(days=1)
            assert await gate.enqueue_validated(cutoff) == 1
            assert await gate.enqueue_protocol_candidates(cutoff) == 1
            assert await gate.enqueue_protocol_candidates(cutoff) == 0           # one run per day
            results = await gate.run_queued(limit=4)
            by_status = {r["status"] for r in results}
            waiting = [r for r in results if "no simulation adapter registered for method unknown-v9" in
                       str(r.get("reason"))]
            assert len(waiting) == 1 and waiting[0]["status"] == "WAITING_OOS"
            run = await g.pool.fetchrow("""SELECT * FROM scientific_simulation_runs WHERE hypothesis_id=$1
                AND simulation_version=$2""", h["id"], PROTOCOL_SIMULATION_VERSION)
            metrics = json.loads(run["metrics"])
            assert metrics["adapter"] == "experiment-protocol" and metrics["holdout"] == "SEALED", by_status
            assert run["status"] == PROTOCOL_VERDICT_STATUS[metrics["verdict"]]
            exp = await g.pool.fetchrow("SELECT * FROM research_experiments WHERE experiment_id=$1",
                                        metrics["experiment_id"])
            assert exp["status"] == "DONE" and exp["source"] == "simulation-gate"
            assert exp["hypothesis_id"] == h["id"] and exp["holdout_state"] == "SEALED"
            assert json.loads(exp["spec"])["source"]["kind"] == "series-composition-v1"
            trades = await g.pool.fetchval("SELECT count(*) FROM scientific_simulation_trades WHERE run_id=$1",
                                           run["id"])
            assert trades == min(200, json.loads(exp["result"])["oos"]["trades"])
            # The same hypothesis on the same data maps to the same experiment (no recomputation).
            n = await g.pool.fetchval("SELECT count(*) FROM research_experiments")
            from grid import research_experiments as rx
            again = await rx.run_for_hypothesis(g.pool, dict(await g.pool.fetchrow(
                "SELECT * FROM scientific_hypotheses WHERE id=$1", h["id"])),
                int((cutoff.replace(hour=0, minute=0, second=0, microsecond=0)).timestamp() * 1000))
            assert again["experiment"]["experiment_id"] == metrics["experiment_id"]
            assert await g.pool.fetchval("SELECT count(*) FROM research_experiments") == n
    _run(scenario())


def test_campaign_is_distributed_as_compute_jobs_and_aggregated(tmp_path, monkeypatch):
    async def scenario():
        import grid.compute_jobs as cj
        from grid import research_campaigns as rc
        from grid.ml_concurrency import acquire_service_lease
        from grid.ml_dispatcher import MLDispatcher
        from grid.ml_orchestrator_service import MLOrchestratorService
        from grid.ml_worker_protocol import accept_assigned_job
        monkeypatch.setattr(rc.settings, "compute_max_concurrent_jobs", 3)
        node = {"cpu_pct": 5.0, "ram_available": 64 * 1024 ** 3, "disk_free": 500 * 1024 ** 3, "cpu_count": 16,
                "pressure_state": "NORMAL", "disk_pressure_state": "NORMAL"}
        old = dict(node, math_runtime={"ready": True, "entry": "math_backtest", "job_types": ["math.backtest.v1"]})
        new = dict(node, math_runtime={"ready": True, "entry": "math_backtest",
                                       "job_types": ["math.backtest.v1", "math.experiment.v1"]})
        async with Grid(tmp_path) as g:
            camp = await rc.create_campaign(g.pool, {
                "spec": spec(), "symbols": ["BTCUSDT", "ETHUSDT"], "timeframes": ["5m"],
                "start_ms": T0, "end_ms": T0 + NBARS * STEP - 60_000,
                "protocol": dict(PROTOCOL, folds=2, ablations=False),
                "regimes": {"ETHUSDT": [{"t": T0, "label": "early"}, {"t": T0 + 4 * 86_400_000, "label": "late"}]}})
            cid = uuid.UUID(camp["campaign_id"])
            assert camp["evaluations"] == {"PLANNED": 4}
            assert await rc.submit_pending(g.pool) == 3                       # fleet job cap
            assert await rc.submit_pending(g.pool) == 0
            jobs = await g.pool.fetch("SELECT * FROM ml_jobs WHERE job_type='math.experiment.v1'")
            assert len(jobs) == 3 and all(json.loads(j["payload"])["batch"]["id"] == str(cid) for j in jobs)
            svc = MLOrchestratorService(g.pool, None, None)
            assert await acquire_service_lease(g.pool, "ml-orchestrator-leader", svc.owner, 30)

            async def tick(nodes):
                async def provider():
                    return nodes
                return await MLDispatcher(g.pool, provider)(4, leader_owner=svc.owner)
            assert await tick({"old-math": old}) == []                       # runtime without run-experiment
            env = dict(os.environ, PYTHONPATH=os.pathsep.join([MATH_PYTHON_PATH] + sys.path))
            done = 0
            while done < 4:
                placed = await tick({"pc-a": new})
                for _ in placed:
                    job = await accept_assigned_job(g.pool, "pc-a", lease_seconds=120, job_types=cj.COMPUTE_JOB_TYPES)
                    final = await cj.execute_local_math_job(g.pool, job, "pc-a", g.store, python=sys.executable,
                                                            workspace_root=tmp_path / "ws", env=env)
                    assert final["status"] == "done", final
                    done += 1
                await rc.submit_pending(g.pool)
                if not placed:
                    await asyncio.sleep(0.1)
            await rc.collect(g.pool, g.store)
            out = await rc.get_campaign(g.pool, cid)
            assert out["status"] == "DONE" and out["evaluations"] == {"DONE": 4}, out
            summary = out["summary"]
            assert {(r["symbol"], r["timeframe"]) for r in summary["groups"]} == {("BTCUSDT", "5m"), ("ETHUSDT", "5m")}
            assert summary["compute"]["cpu_seconds_per_evaluation"] > 0 and summary["compute"]["evaluations"] > 0
            assert {"early", "late"} & set(summary["regimes"])                # supplied labels used for ETH
            assert summary["trading_authorized"] is False
            groups = await g.pool.fetch("SELECT * FROM research_campaign_groups WHERE campaign_id=$1", cid)
            assert len(groups) == 2 and all(r["verdict"] for r in groups)
            for group in groups:
                result=json.loads(group['summary'])
                assert 'learning_samples' not in result
                if result['oos']['trades']:
                    assert await g.pool.fetchval("SELECT count(*) FROM simulation_learning_outbox WHERE source_key=$1",
                        f"campaign:{cid}:{group['symbol']}:{group['timeframe']}:0") == 1
    _run(scenario())


def test_paper_forward_requires_holdout_pass_and_keeps_the_spec_frozen(tmp_path, monkeypatch):
    async def scenario():
        from grid import paper_trading, research_experiments as rx, strategy_forward as sf
        async with Grid(tmp_path) as g:
            row, _ = await _experiment(g)
            eid = row["experiment_id"]
            await rx.run_experiment(g.pool, eid)
            sha = row["spec_sha256"]
            rules = {"max_days": 30, "max_drawdown_fraction": 0.5, "review_after_trades": 20}
            with pytest.raises(sf.ForwardRefused, match="NOT_HOLDOUT_PASSED"):
                await sf.start_run(g.pool, eid, sha, rules)
            revealed = await rx.reveal_holdout(g.pool, eid, "test")
            assert revealed["final_verdict"] == "HOLDOUT_PASSED"
            with pytest.raises(sf.ForwardRefused, match="SPEC_MISMATCH"):
                await sf.start_run(g.pool, eid, "0" * 64, rules)
            with pytest.raises(sf.ForwardRefused, match="RULES_REQUIRED"):
                await sf.start_run(g.pool, eid, sha, {"max_days": 3})
            run = await sf.start_run(g.pool, eid, sha, rules)
            assert run["status"] == "ACTIVE" and run["account"].startswith("fw-") and run["spec_sha256"] == sha
            assert run["stats_url"] == f"/paper/v1/stats?account={run['account']}"
            with pytest.raises(sf.ForwardRefused, match="ALREADY_RUNNING"):
                await sf.start_run(g.pool, eid, sha, rules)
            with pytest.raises(Exception, match="frozen"):
                await g.pool.execute("UPDATE strategy_forward_runs SET rules='{}'::jsonb")
            with pytest.raises(Exception, match="frozen"):
                await g.pool.execute("UPDATE strategy_forward_runs SET spec_sha256=$1", "1" * 64)
            # Decisions on closed bars place paper orders tagged strategy-forward (no exchange path).
            rows = ar_rows("BTCUSDT", 3)
            bars = []
            for b in range(NBARS):
                chunk = rows[b * 5:(b + 1) * 5]
                bars.append([T0 + b * STEP, chunk[0][2], max(r[3] for r in chunk), min(r[4] for r in chunk),
                             chunk[-1][5], 5.0])
            entered = None
            for k in range(300, 360):
                async def bars_for(pool, symbol, timeframe, now_ms, _k=k):
                    return bars[_k - 300:_k]
                r = await g.pool.fetchrow("SELECT * FROM strategy_forward_runs WHERE run_id=$1",
                                          uuid.UUID(run["run_id"]))
                out = await sf.tick_run(g.pool, r, now_ms=T0 + k * STEP, bars_for=bars_for)
                assert out["state"] == "ACTIVE"
                if out["orders"]:
                    entered = k
                    break
            assert entered is not None
            orders = await g.pool.fetch("SELECT * FROM paper_orders WHERE account=$1", run["account"])
            assert len(orders) == 1 and orders[0]["source"] == "strategy-forward" and orders[0]["type"] == "market"
            assert orders[0]["client_id"].startswith("fw:")
            again = await sf.get_run(g.pool, uuid.UUID(run["run_id"]))
            assert again["positions"]["BTCUSDT"]["client_id"] == orders[0]["client_id"]
            # The same closed bar is never decided twice (cursor).
            r = await g.pool.fetchrow("SELECT * FROM strategy_forward_runs WHERE run_id=$1", uuid.UUID(run["run_id"]))

            async def same(pool, symbol, timeframe, now_ms):
                return bars[entered - 300:entered]
            assert (await sf.tick_run(g.pool, r, now_ms=T0 + entered * STEP, bars_for=same))["decisions"] == 0
            stats = await paper_trading.statistics(g.pool, run["account"])
            assert stats["account"] == run["account"]
            # A stored spec that no longer hashes to the frozen sha halts the run.
            monkeypatch.setattr(sf, "spec_sha", lambda s: "f" * 64)
            assert (await sf.tick_run(g.pool, r, now_ms=T0 + (entered + 1) * STEP, bars_for=same))["state"] == "HALTED"
            stopped = await sf.get_run(g.pool, uuid.UUID(run["run_id"]))
            assert stopped["status"] == "HALTED" and stopped["stop_reason"] == "frozen spec mismatch"
            with pytest.raises(Exception, match="cannot be restarted"):
                await g.pool.execute("UPDATE strategy_forward_runs SET status='ACTIVE'")
    _run(scenario())


def test_holdout_math_runs_without_holding_the_lineage_or_an_open_transaction(tmp_path, monkeypatch):
    """The reveal used to run Math inside its publication transaction: the lineage
    lock, the experiment row and a pooled connection stayed held (idle in
    transaction) for the whole computation. A second connection probes both
    while the computation is running."""
    async def scenario():
        import threading
        from types import SimpleNamespace
        from grid import research_experiments as rx
        async with Grid(tmp_path) as g:
            row, _ = await _experiment(g)
            eid, lineage = row["experiment_id"], row["lineage_sha256"]
            histories, books, hashes = await rx.load_inputs(g.pool, ["BTCUSDT"], None, "5m", T0, DEV_END)
            owner = await rx.claim(g.pool, eid)
            await rx.publish(g.pool, eid, owner, {
                "dev_verdict": "OOS_RESEARCH_CANDIDATE", "attempt_ledger": [],
                "history_sha256": hashes, "books_sha256": rx.sha256_hex(books)})
            running, finish = threading.Event(), threading.Event()

            def holdout(req):
                running.set()
                finish.wait(10)
                return {"holdout": {"state": "REVEALED", "passed": True}, "dev_verdict": "OOS_RESEARCH_CANDIDATE"}
            monkeypatch.setattr(rx, "_math", lambda: SimpleNamespace(run_strategy_experiment=holdout))
            reveal = asyncio.ensure_future(rx.reveal_holdout(g.pool, eid, "test"))
            while not running.is_set():
                await asyncio.sleep(0.01)
            probe = await g.pool.acquire()
            try:
                async with probe.transaction():
                    lineage_free = await probe.fetchval(
                        "SELECT pg_try_advisory_xact_lock(hashtext('grid.research.lineage:' || $1))", lineage)
                    row_free = len(await probe.fetch("""SELECT 1 FROM research_experiments
                        WHERE experiment_id=$1 FOR UPDATE SKIP LOCKED""", eid))
                idle = await probe.fetchval("""SELECT count(*) FROM pg_stat_activity
                    WHERE datname=current_database() AND state LIKE 'idle in transaction%'""")
            finally:
                await g.pool.release(probe)
                finish.set()
            revealed = await asyncio.wait_for(reveal, 10)
            assert (lineage_free, row_free, idle) == (True, 1, 0)
            assert revealed["final_verdict"] == "HOLDOUT_PASSED"
    _run(scenario())


def test_holdout_is_recomputed_when_attempts_change_during_the_math_run(tmp_path, monkeypatch):
    """The multiplicity correction published must match the attempts at commit."""
    async def scenario():
        from types import SimpleNamespace
        from grid import research_experiments as rx
        async with Grid(tmp_path) as g:
            row, _ = await _experiment(g)
            eid, lineage = row["experiment_id"], row["lineage_sha256"]
            histories, books, hashes = await rx.load_inputs(g.pool, ["BTCUSDT"], None, "5m", T0, DEV_END)
            owner = await rx.claim(g.pool, eid)
            await rx.publish(g.pool, eid, owner, {
                "dev_verdict": "OOS_RESEARCH_CANDIDATE", "attempt_ledger": [],
                "history_sha256": hashes, "books_sha256": rx.sha256_hex(books)})
            seen, loop = [], asyncio.get_running_loop()

            def holdout(req):
                seen.append(req["prior_attempts"])
                if len(seen) == 1:  # an LLM proposal is counted while the first run is going
                    asyncio.run_coroutine_threadsafe(rx.record_external_attempts(
                        g.pool, lineage, [{"kind": "llm_proposal", "params": {"x": 1}}],
                        source="test", idempotency_key=uuid.uuid4()), loop).result(10)
                return {"holdout": {"state": "REVEALED", "passed": True, "prior": req["prior_attempts"]},
                        "dev_verdict": "OOS_RESEARCH_CANDIDATE"}
            monkeypatch.setattr(rx, "_math", lambda: SimpleNamespace(run_strategy_experiment=holdout))
            revealed = await asyncio.wait_for(rx.reveal_holdout(g.pool, eid, "test"), 20)
            final = await rx.prior_attempts(g.pool, lineage, eid)
            assert len(seen) == 2 and seen[1] == final != seen[0]
            stored = await g.pool.fetchval("SELECT holdout_result FROM research_experiments WHERE experiment_id=$1", eid)
            assert json.loads(stored)["prior"] == final
            assert revealed["final_verdict"] == "HOLDOUT_PASSED"
    _run(scenario())
