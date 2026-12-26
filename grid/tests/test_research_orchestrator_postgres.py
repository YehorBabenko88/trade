"""Real PostgreSQL: the research orchestrator end to end.

Same throwaway-schema Grid as ``test_research_experiments_postgres`` (real
Math in-process and as compute-job subprocesses, synthetic AR(1) market). The
language model is a deterministic fake (no HTTP); Lean is whatever the host
has (UNAVAILABLE here, never blocking).

Covers: plan + estimate, operator approvals, campaigns as compute jobs, the
reviewers, the per-hypothesis report with layer contributions, reveal and
forward approvals, idempotent replay after a crash at every step (no duplicate
attempts, LLM calls, campaigns or forward runs) and LangGraph parity.
"""
import asyncio
import json
import os
import sys
import uuid

import pytest

from test_research_experiments_postgres import MATH_PYTHON_PATH, NBARS, OPERATOR, READ, STEP, T0, Grid

pytestmark = pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"),
                                reason="POSTGRES_DSN not set (real PostgreSQL integration)")

COST = {"taker_fee_rate": 0.0, "maker_fee_rate": 0.0, "fallback_half_spread_bps": 0.5,
        "fallback_slippage_bps": 0.5, "funding": "none"}


def plan(**kw):
    out = {"name": "pilot", "symbols": ["BTCUSDT"], "timeframes": ["5m"], "folds": 2, "nodes": ["time_series"],
           "chains_per_node": 1, "llm": True, "budget": {"max_llm_calls": 2, "max_hypotheses": 4},
           "protocol": {"min_trades": 10, "bootstrap": 100}, "cores": 4, "cost_model": COST,
           "end_ms": T0 + NBARS * STEP - 60_000, "start_ms": T0}
    out.update(kw)
    return out


HYPOTHESES = {"hypotheses": [
    {"node": "time_series", "rationale": "AR(1) persistence of 5m returns",
     "spec": {"name": "ar", "features": [{"id": "f0", "chain": [{"method": "ts.ar_forecast", "params": []}]}],
              "entry": {"mode": "linear_forecast", "side": "both", "conditions": []},
              "exit": {"max_holding_bars": 1}}},
    {"node": "volatility", "rationale": "made-up method",
     "spec": {"name": "bad", "features": [{"id": "f0", "chain": [{"method": "ts.magic_oracle", "params": []}]}],
              "entry": {"mode": "linear_forecast", "side": "both", "conditions": []},
              "exit": {"max_holding_bars": 1}}}]}


class FakeClaude:
    """Records every prompt; proposes the AR chain and one unknown method."""

    def __init__(self, crash_on=None):
        self.prompts, self.crash_on = [], crash_on

    def __call__(self, prompt, schema):
        from grid.research_orchestrator import SimulatedCrash
        self.prompts.append(prompt)
        if self.crash_on and self.crash_on in prompt:
            self.crash_on = None
            raise SimulatedCrash("llm-in-flight")
        if schema is None:
            return {"model": "fake-model", "text": "Слой AR даёт вклад после издержек.", "usage": {}}
        return {"model": "fake-model", "reply": json.loads(json.dumps(HYPOTHESES)), "usage": {}}


@pytest.fixture(autouse=True)
def fake_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key-not-real")
    from grid import research_llm

    def no_network(request, timeout):
        raise AssertionError("no HTTP in tests")
    monkeypatch.setattr(research_llm, "_open", no_network)


async def drive_campaigns(g, tmp_path):
    """Place, run and collect every campaign fold job (the real dispatcher)."""
    import grid.compute_jobs as cj
    from grid import research_campaigns as rc
    from grid.ml_concurrency import acquire_service_lease
    from grid.ml_dispatcher import MLDispatcher
    from grid.ml_orchestrator_service import MLOrchestratorService
    from grid.ml_worker_protocol import accept_assigned_job
    node = {"cpu_pct": 5.0, "ram_available": 64 * 1024 ** 3, "disk_free": 500 * 1024 ** 3, "cpu_count": 16,
            "pressure_state": "NORMAL", "disk_pressure_state": "NORMAL",
            "math_runtime": {"ready": True, "entry": "math_backtest",
                             "job_types": ["math.backtest.v1", "math.experiment.v1"]}}
    svc = MLOrchestratorService(g.pool, None, None)
    assert await acquire_service_lease(g.pool, "ml-orchestrator-leader", svc.owner, 30)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([MATH_PYTHON_PATH] + sys.path))

    async def provider():
        return {"pc-a": node}
    for _ in range(200):
        await rc.submit_pending(g.pool)
        placed = await MLDispatcher(g.pool, provider)(4, leader_owner=svc.owner)
        for _ in placed:
            job = await accept_assigned_job(g.pool, "pc-a", lease_seconds=120, job_types=cj.COMPUTE_JOB_TYPES)
            final = await cj.execute_local_math_job(g.pool, job, "pc-a", g.store, python=sys.executable,
                                                    workspace_root=tmp_path / "ws", env=env)
            assert final["status"] == "done", final
        await rc.collect(g.pool, g.store)
        left = await g.pool.fetchval("SELECT count(*) FROM research_campaigns WHERE status IN ('PLANNED','RUNNING')")
        if not left:
            return
        if not placed:
            await asyncio.sleep(0.05)
    raise AssertionError("campaigns did not finish")


async def run_experiments(g):
    from grid import research_experiments as rx
    for r in await g.pool.fetch("SELECT experiment_id FROM research_experiments WHERE status='QUEUED'"):
        await rx.run_experiment(g.pool, r["experiment_id"])


async def expire_lease(g, oid):
    await g.pool.execute("UPDATE research_orchestrations SET owner_until=now()-interval '1 second' "
                         "WHERE orchestration_id=$1", oid)


async def advance(g, oid, llm, crash_after=()):
    from grid import research_orchestrator as ro
    return await ro.advance(g.pool, oid, deps={"llm": llm}, crash_after=crash_after)


async def drive(g, tmp_path, oid, llm, approve=True, crash_points=()):
    """Run an orchestration to the end; optionally crash once at each point."""
    from grid import research_orchestrator as ro
    pending = list(crash_points)
    for _ in range(80):
        crash = {pending[0]} if pending else set()
        try:
            out = await advance(g, oid, llm, crash)
        except ro.SimulatedCrash as exc:
            assert pending and str(exc) == pending[0]
            pending.pop(0)
            await expire_lease(g, oid)
            continue
        state, waiting = out["state"], out.get("waiting")
        if state in ("DONE", "FAILED", "ERROR"):
            return out
        if waiting == "AWAITING_SUBMIT_APPROVAL":
            if not approve:
                return out
            await ro.record_approval(g.pool, oid, "submit", "*", "operator")
        elif waiting == "CAMPAIGNS_RUNNING":
            await drive_campaigns(g, tmp_path)
        elif waiting == "EXPERIMENTS_RUNNING":
            await run_experiments(g)
        elif waiting == "AWAITING_OPERATOR_DECISIONS":
            assert not pending, pending                 # every crash point was reached
            return out
    raise AssertionError("orchestration did not settle")


async def fingerprint(g, oid):
    """Every external effect of an orchestration (for replay comparisons)."""
    props = await g.pool.fetch("""SELECT node,source,chain,spec_sha256,status,refusal,verdict,campaign_id IS NOT NULL
        AS has_campaign,experiment_id FROM research_orchestrator_proposals WHERE orchestration_id=$1
        ORDER BY spec_sha256 NULLS LAST,refusal""", oid)
    attempts = await g.pool.fetch("""SELECT lineage_sha256,kind,count(*) AS n FROM research_attempts
        WHERE source='orchestrator' GROUP BY 1,2 ORDER BY 1,2""")
    llm = await g.pool.fetch("""SELECT node,purpose,status,prompt_sha256 FROM research_llm_calls
        WHERE orchestration_id=$1 ORDER BY node,purpose""", oid)
    camps = await g.pool.fetchval("SELECT count(*) FROM research_campaigns")
    jobs = await g.pool.fetchval("SELECT count(*) FROM ml_jobs WHERE job_type='math.experiment.v1'")
    exps = await g.pool.fetchval("SELECT count(*) FROM research_experiments")
    return {"proposals": [dict(r) for r in props], "attempts": [dict(r) for r in attempts],
            "llm": [dict(r) for r in llm], "campaigns": camps, "fold_jobs": jobs, "experiments": exps}


def _floats(value):
    if isinstance(value, float) and abs(value) > 1e-6 and value != int(value):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _floats(v)
    elif isinstance(value, list):
        for v in value:
            yield from _floats(v)


def _run(coro):
    asyncio.run(coro)


def test_full_cycle_with_approvals_report_reveal_and_forward(tmp_path):
    async def scenario():
        from grid import research_orchestrator as ro
        async with Grid(tmp_path) as g:
            llm = FakeClaude()
            oid, created = await ro.create_orchestration(g.pool, plan())
            assert created and (await ro.create_orchestration(g.pool, plan()))[1] is False     # idempotent plan
            out = await advance(g, oid, llm)
            assert out == {"state": "WAITING", "waiting": "AWAITING_SUBMIT_APPROVAL", "step": "await_submit"}
            v = await ro.view(g.pool, oid)
            est = v["estimate"]
            admitted = est["proposals"].get("ADMITTED", 0)
            assert admitted >= 1 and est["evaluations"] == admitted * 1 * 1 * 2
            assert est["cpu_seconds_per_evaluation"]["basis"] == "ASSUMED_NO_MEASUREMENT"
            # nothing is submitted without the operator
            assert (await advance(g, oid, llm))["waiting"] == "AWAITING_SUBMIT_APPROVAL"
            assert await g.pool.fetchval("SELECT count(*) FROM research_campaigns") == 0
            by_chain = {p["chain"]: p for p in v["proposals"]}
            assert by_chain["ts.ar_forecast"]["status"] == "ADMITTED" and by_chain["ts.ar_forecast"]["source"] == "llm"
            refused = [p for p in v["proposals"] if p["status"] == "REFUSED"]
            assert refused and all("UNKNOWN_METHOD" in p["refusal"] for p in refused)
            # every proposal with a spec is counted as a trial of its lineage
            n_specs = sum(1 for p in v["proposals"] if p["spec_sha256"])
            assert await g.pool.fetchval("SELECT count(*) FROM research_attempts WHERE source='orchestrator'") == n_specs
            # the LLM saw no holdout and was called once for proposals
            assert len(llm.prompts) == 1 and "HOLDOUT_PASSED" not in llm.prompts[0]

            out = await drive(g, tmp_path, oid, llm)
            assert out.get("waiting") == "AWAITING_OPERATOR_DECISIONS", out
            v = await ro.view(g.pool, oid)
            ar = next(p for p in v["proposals"] if p["chain"] == "ts.ar_forecast")
            assert ar["verdict"] == "CANDIDATE_FOR_HOLDOUT", ar
            assert v["explanation"]["status"] == "DONE" and len(llm.prompts) == 2
            assert all("HOLDOUT_PASSED" not in p and "holdout_result" not in p for p in llm.prompts)
            eid = ar["experiment_id"]
            assert ar["experiment_dev_verdict"] == "OOS_RESEARCH_CANDIDATE" and ar["experiment_holdout_state"] == "SEALED"
            assert v["decisions"][eid] == "AWAITING_REVEAL_APPROVAL"

            # report: layer contributions, baselines, statistics, reviews
            report = await ro.campaign_report(g.pool, uuid.UUID(ar["campaign_id"]))
            layers = {l["variant"]: l for l in report["contribution"]["layers"]}
            assert "replace:ts.ar_forecast->momentum" in layers
            assert layers["replace:ts.ar_forecast->momentum"]["risk_matched_contribution_annual_mean"] > 0
            assert layers["replace:ts.ar_forecast->momentum"]["kind"] == "simple_baseline_substitute"
            assert {b["baseline"] for b in report["contribution"]["baselines"]} >= {"buy_and_hold_vol"}
            assert report["statistics"]["dsr_median"] is not None and report["statistics"]["lineage_attempts"] >= 1
            assert report["verdict"] == "CANDIDATE_FOR_HOLDOUT" and report["holdout"].startswith("SEALED")
            assert "RELIES_ON_BOUNDED_SPREAD_ASSUMPTION" in report["reviews"]["execution"]["flags"]
            assert report["trading_authorized"] is False and report["hypothesis"]["source"] == "llm"

            # reveal: approval required, recorded once
            with pytest.raises(ro.OrchestratorRefused, match="NOT_HOLDOUT_PASSED"):
                await ro.record_approval(g.pool, oid, "forward", eid, "operator",
                                         {"spec_sha256": ar["spec_sha256"], "rules": {}})
            rec = await ro.record_approval(g.pool, oid, "reveal", eid, "operator", {"reason": "pilot"})
            again = await ro.record_approval(g.pool, oid, "reveal", eid, "operator", {"reason": "pilot"})
            assert rec["recorded"] and again["idempotent"]
            out = await advance(g, oid, llm)
            reveals = await g.pool.fetchval("SELECT count(*) FROM research_holdout_reveals WHERE experiment_id=$1", eid)
            assert reveals == 1
            exp = await g.pool.fetchrow("SELECT verdict,holdout_state FROM research_experiments WHERE experiment_id=$1",
                                        eid)
            assert exp["holdout_state"] == "REVEALED"
            assert exp["verdict"] == "HOLDOUT_PASSED"         # AR(1) persistence is real in this market
            # the exact proposal prompt built now (holdout revealed) carries no holdout numbers
            ctx = ro.Ctx(pool=g.pool, oid=oid, owner=uuid.uuid4(), plan=ro.normalize_plan(plan()), llm=llm)
            prompt = await ro.build_proposal_prompt(ctx)
            holdout = json.loads(await g.pool.fetchval(
                "SELECT holdout_result FROM research_experiments WHERE experiment_id=$1", eid))
            numbers = list(_floats(holdout))
            assert len(numbers) > 5 and "ar" in prompt
            leaked = [x for x in numbers if repr(x) in prompt or json.dumps(x) in prompt]
            assert leaked == [] and "HOLDOUT_PASSED" not in prompt
            assert out["waiting"] == "AWAITING_OPERATOR_DECISIONS"
            assert (await ro.view(g.pool, oid))["decisions"][eid] == "AWAITING_FORWARD_APPROVAL"
            assert await g.pool.fetchval("SELECT count(*) FROM strategy_forward_runs") == 0
            rules = {"max_days": 30, "max_drawdown_fraction": 0.5, "review_after_trades": 20}
            with pytest.raises(ro.OrchestratorRefused, match="SPEC_MISMATCH"):
                await ro.record_approval(g.pool, oid, "forward", eid, "operator", {"spec_sha256": "0" * 64,
                                                                                 "rules": rules})
            await ro.record_approval(g.pool, oid, "forward", eid, "operator",
                                     {"spec_sha256": ar["spec_sha256"], "rules": rules})
            out = await advance(g, oid, llm)
            assert out["state"] == "DONE"
            # a replay of the decisions step after DONE is a no-op; one run, one reveal
            await g.pool.execute("UPDATE research_orchestrations SET status='AWAITING_DECISIONS',cursor=12 "
                                 "WHERE orchestration_id=$1", oid)
            assert (await advance(g, oid, llm))["state"] == "DONE"
            runs = await g.pool.fetch("SELECT started_by FROM strategy_forward_runs WHERE experiment_id=$1", eid)
            assert len(runs) == 1 and runs[0]["started_by"].startswith("orchestrator:")
            assert await g.pool.fetchval("SELECT count(*) FROM research_holdout_reveals WHERE experiment_id=$1",
                                         eid) == 1
            # checkpoints are append-only evidence
            with pytest.raises(Exception, match="append-only"):
                await g.pool.execute("DELETE FROM research_orchestrator_checkpoints WHERE orchestration_id=$1", oid)
    _run(scenario())


CRASH_POINTS = ["resolve_window", "propose:time_series", "propose", "llm_propose", "review_pre", "estimate",
                "submit:one", "submit", "await_campaigns", "review_post", "explain", "experiments",
                "await_experiments"]


def test_crash_after_every_step_and_resume_has_no_duplicate_effects(tmp_path):
    async def scenario():
        from grid import research_orchestrator as ro
        clean_llm, crash_llm = FakeClaude(), FakeClaude()
        async with Grid(tmp_path / "a") as g:
            oid, _ = await ro.create_orchestration(g.pool, plan())
            out = await drive(g, tmp_path / "a", oid, clean_llm)
            clean = await fingerprint(g, oid)
            clean_ckpt = await g.pool.fetchval("SELECT state_sha256 FROM research_orchestrations WHERE orchestration_id=$1",
                                               oid)
        async with Grid(tmp_path / "b") as g:
            oid2, _ = await ro.create_orchestration(g.pool, plan())
            assert oid2 == oid                                   # stable ids across databases
            out2 = await drive(g, tmp_path / "b", oid2, crash_llm, crash_points=CRASH_POINTS)
            crashed = await fingerprint(g, oid2)
            ckpt = await g.pool.fetchval("SELECT state_sha256 FROM research_orchestrations WHERE orchestration_id=$1",
                                         oid2)
            n_ckpt = await g.pool.fetchval("SELECT count(*) FROM research_orchestrator_checkpoints")
        assert out == out2
        assert crashed == clean
        assert ckpt == clean_ckpt
        assert len(crash_llm.prompts) == len(clean_llm.prompts) == 2      # no repeated LLM call
        assert n_ckpt >= len(ro.STEPS) - 2
    _run(scenario())


def test_llm_call_in_flight_at_crash_is_abandoned_not_repeated(tmp_path):
    async def scenario():
        from grid import research_orchestrator as ro
        llm = FakeClaude(crash_on="Propose at most")
        async with Grid(tmp_path) as g:
            oid, _ = await ro.create_orchestration(g.pool, plan())
            with pytest.raises(ro.SimulatedCrash):
                await advance(g, oid, llm)
            row = await g.pool.fetchrow("SELECT status FROM research_llm_calls WHERE orchestration_id=$1", oid)
            assert row["status"] == "STARTED"
            # the lease still belongs to the dead process
            assert (await advance(g, oid, llm))["state"] == "BUSY"
            await expire_lease(g, oid)
            out = await advance(g, oid, llm)
            assert out["waiting"] == "AWAITING_SUBMIT_APPROVAL"
            rows = await g.pool.fetch("SELECT status FROM research_llm_calls WHERE orchestration_id=$1", oid)
            assert [r["status"] for r in rows] == ["ABANDONED"] and len(llm.prompts) == 1
            # deterministic nodes still produced hypotheses
            assert (await ro.view(g.pool, oid))["proposals"]
    _run(scenario())


def test_stale_owner_cannot_write(tmp_path):
    async def scenario():
        from grid import research_orchestrator as ro
        async with Grid(tmp_path) as g:
            oid, _ = await ro.create_orchestration(g.pool, plan(llm=False))
            owner = await ro.claim(g.pool, oid)
            ctx = ro.Ctx(pool=g.pool, oid=oid, owner=owner, plan=ro.normalize_plan(plan(llm=False)))
            await expire_lease(g, oid)
            other = await ro.claim(g.pool, oid)
            assert other and other != owner
            with pytest.raises(ro.StaleOwner):
                await ro.record_progress(ctx, 1, "resolve_window", {"x": 1})
            assert await g.pool.fetchval("SELECT count(*) FROM research_orchestrator_checkpoints") == 0
    _run(scenario())


def test_operator_routes_require_operator_token_and_are_idempotent(tmp_path, monkeypatch):
    async def scenario():
        from grid import runtime_gate
        monkeypatch.delenv("ANTHROPIC_API_KEY")                      # routes use the real (keyless) client

        async def active(pool):
            return True
        monkeypatch.setattr(runtime_gate, "market_work_allowed", active)
        async with Grid(tmp_path) as g:
            body = plan(llm=True)
            async with g.http() as c:
                r = await c.post("/research/v1/orchestrations", json=body, headers={"x-grid-token": READ})
                assert r.status_code == 401
                r = await c.post("/research/v1/orchestrations", json=dict(body, bogus=1),
                                 headers={"x-grid-token": OPERATOR})
                assert r.status_code == 409 and r.json()["detail"]["error"] == "UNKNOWN_FIELD"
                r = await c.post("/research/v1/orchestrations", json=body, headers={"x-grid-token": OPERATOR})
                assert r.status_code == 200, r.text
                v = r.json()
                oid = v["orchestration_id"]
                assert v["created"] and v["status"] == "AWAITING_SUBMIT" and v["estimate"]["evaluations"] >= 0
                assert [c_["status"] for c_ in v["llm_calls"]] == ["SKIPPED"]    # no key: skipped, cached
                r = await c.post("/research/v1/orchestrations", json=body, headers={"x-grid-token": OPERATOR})
                assert r.json()["created"] is False and r.json()["orchestration_id"] == oid
                r = await c.get(f"/research/v1/orchestrations/{oid}", headers={"x-grid-token": READ})
                assert r.status_code == 200 and "holdout_result" not in r.text
                for path in ("approve-submit", "pause", "resume", "cancel"):
                    r = await c.post(f"/research/v1/orchestrations/{oid}/{path}", headers={"x-grid-token": READ})
                    assert r.status_code == 401, path
                r = await c.post(f"/research/v1/orchestrations/{oid}/pause", headers={"x-grid-token": OPERATOR})
                assert r.json()["paused"] is True
                r = await c.post(f"/research/v1/orchestrations/{oid}/approve-submit",
                                 headers={"x-grid-token": OPERATOR})
                assert r.json()["progress"] == {"state": "PAUSED"}
                assert await g.pool.fetchval("SELECT count(*) FROM research_campaigns") == 0
                await c.post(f"/research/v1/orchestrations/{oid}/resume", headers={"x-grid-token": OPERATOR})
                r = await c.post(f"/research/v1/orchestrations/{oid}/approve-submit",
                                 headers={"x-grid-token": OPERATOR})
                assert r.json()["approval"]["idempotent"] is True
                n = await g.pool.fetchval("SELECT count(*) FROM research_campaigns")
                assert r.json()["status"] in ("RUNNING", "DONE") and n == r.json()["estimate"]["hypotheses"]
                r = await c.post(f"/research/v1/orchestrations/{oid}/approve-reveal",
                                 json={"experiment_id": "f" * 64}, headers={"x-grid-token": OPERATOR})
                assert r.status_code == 409 and r.json()["detail"]["error"] == "NOT_THIS_ORCHESTRATION"
                r = await c.post("/research/v1/orchestrations", json=dict(body, name="other"),
                                 headers={"x-grid-token": OPERATOR})
                other = r.json()["orchestration_id"]
                assert other != oid and r.json()["status"] == "AWAITING_SUBMIT"
                outs = []
                for _ in range(2):
                    r = await c.post(f"/research/v1/orchestrations/{other}/cancel", headers={"x-grid-token": OPERATOR})
                    assert r.json()["status"] == "CANCELLED"
                    outs.append(r.json()["cancel"]["idempotent"])
                assert outs == [False, True]
                r = await c.post(f"/research/v1/orchestrations/{other}/approve-submit",
                                 headers={"x-grid-token": OPERATOR})
                assert r.status_code == 409 and r.json()["detail"]["error"] == "ORCHESTRATION_CANCELLED"
                assert await g.pool.fetchval(
                    "SELECT count(*) FROM research_campaigns WHERE status IN ('PLANNED','RUNNING')") == 0
                r = await c.get(f"/research/v1/campaigns/{uuid.uuid4()}/report", headers={"x-grid-token": READ})
                assert r.status_code == 404
                r = await c.get("/research/v1/campaigns/x/report", headers={"x-grid-token": READ})
                assert r.status_code == 400
    _run(scenario())


def test_service_pass_advances_open_orchestrations_and_respects_background_guard(tmp_path, monkeypatch):
    async def scenario():
        from grid import background_guard, research_orchestrator as ro
        async with Grid(tmp_path) as g:
            oid, _ = await ro.create_orchestration(g.pool, plan(llm=False))

            async def denied(pool):
                return False, ["maintenance"]
            monkeypatch.setattr(background_guard, "background_work_allowed", denied)
            svc = ro.ResearchOrchestratorService(g.pool)
            assert (await svc.run_once())["state"] == "PAUSED"
            assert await g.pool.fetchval("SELECT cursor FROM research_orchestrations") == 0

            async def allowed(pool):
                return True, []
            monkeypatch.setattr(background_guard, "background_work_allowed", allowed)
            assert (await svc.run_once()) == {"state": "OK", "advanced": 1}
            row = await g.pool.fetchrow("SELECT status,waiting FROM research_orchestrations WHERE orchestration_id=$1",
                                        oid)
            assert (row["status"], row["waiting"]) == ("AWAITING_SUBMIT", "AWAITING_SUBMIT_APPROVAL")
    _run(scenario())


def test_langgraph_engine_matches_plain_engine(tmp_path):
    pytest.importorskip("langgraph")

    async def scenario():
        from grid import research_orchestrator as ro
        results = {}
        for engine in ("plain", "langgraph"):
            async with Grid(tmp_path / engine) as g:
                llm = FakeClaude()
                oid, _ = await ro.create_orchestration(g.pool, plan(), engine=engine)
                pts = CRASH_POINTS if engine == "langgraph" else ()
                out = await drive(g, tmp_path / engine, oid, llm, crash_points=pts)
                fp = await fingerprint(g, oid)
                for p in fp["proposals"]:
                    p.pop("experiment_id")
                results[engine] = (out, fp, len(llm.prompts))
                if engine == "langgraph":
                    assert await g.pool.fetchval("SELECT count(*) FROM research_graph_checkpoints") > 0
        assert results["plain"][0]["waiting"] == results["langgraph"][0]["waiting"]
        plain, graph = results["plain"][1], results["langgraph"][1]
        assert [(p["chain"], p["spec_sha256"], p["status"], p["verdict"]) for p in plain["proposals"]] == \
            [(p["chain"], p["spec_sha256"], p["status"], p["verdict"]) for p in graph["proposals"]]
        assert [a["n"] for a in plain["attempts"]] == [a["n"] for a in graph["attempts"]]
        assert [(c["purpose"], c["status"]) for c in plain["llm"]] == [(c["purpose"], c["status"]) for c in graph["llm"]]
        assert plain["campaigns"] == graph["campaigns"] and plain["fold_jobs"] == graph["fold_jobs"]
        assert results["plain"][2] == results["langgraph"][2] == 2
    _run(scenario())


def test_every_specialization_node_produces_valid_specs_and_records_attempts(tmp_path):
    async def scenario():
        from grid import research_orchestrator as ro
        import market_compute_api
        async with Grid(tmp_path) as g:
            body = plan(nodes=list(ro.NODES), llm=False, peer_symbol="ETHUSDT", chains_per_node=1)
            oid, _ = await ro.create_orchestration(g.pool, body)
            out = await advance(g, oid, None)
            assert out["waiting"] == "AWAITING_SUBMIT_APPROVAL", out
            v = await ro.view(g.pool, oid)
            nodes = {p["node"] for p in v["proposals"]}
            assert nodes == set(ro.NODES), nodes
            for p in v["proposals"]:
                row = await g.pool.fetchrow("SELECT spec,chain FROM research_orchestrator_proposals WHERE proposal_id=$1",
                                            p["proposal_id"])
                assert p["status"] != "REFUSED", p
                doc = json.loads(row["spec"])
                again = market_compute_api.strategy_spec({"schema": "math.strategy.spec.request.v1", "spec": doc})
                assert again["spec_sha256"] == p["spec_sha256"]            # valid, normalized StrategySpec
                assert doc["features"][0]["chain"] == json.loads(row["chain"])
                assert p["pre_review_reasons"] is not None                  # the statistical reviewer saw it
                if p["node"] == "cross_market":
                    assert doc["data"]["peer_symbol"] == "ETHUSDT"
            n = await g.pool.fetchval("SELECT count(*) FROM research_attempts WHERE source='orchestrator' "
                                      "AND kind='planner_proposal'")
            assert n == len(v["proposals"])
            # a replay of the planning steps records nothing new
            await g.pool.execute("UPDATE research_orchestrations SET cursor=0,status='PLANNING' WHERE orchestration_id=$1",
                                 oid)
            await advance(g, oid, None)
            assert await g.pool.fetchval("SELECT count(*) FROM research_attempts WHERE source='orchestrator'") == n
            assert await g.pool.fetchval("SELECT count(*) FROM research_orchestrator_proposals") == len(v["proposals"])
    _run(scenario())


def test_orderbook_node_is_refused_without_stored_books_never_tested(tmp_path):
    async def scenario():
        from grid import research_orchestrator as ro
        async with Grid(tmp_path) as g:
            body = plan(nodes=["orderbook"], llm=False, chains_per_node=2)
            oid, _ = await ro.create_orchestration(g.pool, body)
            await advance(g, oid, None)
            v = await ro.view(g.pool, oid)
            assert v["proposals"], v
            for p in v["proposals"]:
                row = await g.pool.fetchrow("SELECT spec FROM research_orchestrator_proposals WHERE proposal_id=$1",
                                            p["proposal_id"])
                assert json.loads(row["spec"])["data"]["requires"]["book"] is True
                # the synthetic market has no stored books (and no 1m trade aggregates)
                assert p["status"] == "REJECTED" and p["refusal"] in ("NO_BOOK_HISTORY", "NO_TRADE_HISTORY"), p
                assert any(r.startswith("BTCUSDT:NO_BOOK_HISTORY") for r in p["pre_review_reasons"]), p
            n = await g.pool.fetchval("SELECT count(*) FROM research_campaigns")
            assert n == 0
    _run(scenario())
