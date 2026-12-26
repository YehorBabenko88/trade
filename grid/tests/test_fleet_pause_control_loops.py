"""Fleet pause must stop control-side work, not only node/archive work.

Every long-running task the control leader starts in ``start_services`` either
checks the persistent runtime gate (``market_work_allowed``) at the top of each
iteration, or is explicitly control infrastructure.
"""
import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from grid import footprint_compaction, maintenance, paper_trading, retention, retention_v2
from grid.ml_orchestrator_service import MLOrchestratorService
from grid.scientific_service import ScientificResearchService

# Control infrastructure that must keep running while paused (rebalance/rollback
# bookkeeping and the operator's Telegram channel used to resume the fleet).
INFRA = {"loop()", "telegram_loop(db,nodes)"}
GATED = {
    "retention_scheduler(heavy,settings)",
    "compaction_scheduler(heavy,settings)",
    "pack_scheduler(heavy,settings)",  # market event blocks; gated per window
    "strategy_journal.StrategyJournal(heavy).run()",  # gated per symbol in run_once
    "research_rules.worker(heavy)",  # user rule replays; gated per pass
    "PatternJob(heavy).run()",  # background_work_allowed per symbol in run_once
    "maintenance_scheduler(heavy,settings)",
    "ml_orchestrator.run()",
    "scientific_service.run()",
    "PaperMatcher(db.pool).run()",  # simulated Terminan orders; gated per pass
    # research experiments + campaign submit/collect; gated per pass
    "ResearchExperimentService(db.pool,store_factory=lambda:LocalArtifactStore(settings.ml_artifact_root)).run()",
    "StrategyForwardRunner(db.pool).run()",  # paper-forward of frozen strategies; gated per pass
    "ResearchOrchestratorService(db.pool).run()",  # research orchestrator; gated per pass
}


class GatePool:
    """Answers only the runtime-gate read; records any other database use."""

    def __init__(self, state="PAUSED"):
        self.state = state
        self.gate_reads = 0
        self.work = []

    async def fetchrow(self, sql, *args):
        if "grid_runtime_state" in sql:
            self.gate_reads += 1
            return {"state": self.state, "requested_by": "test", "reason": None, "updated_at": None}
        self.work.append(sql)
        return None

    async def execute(self, sql, *args):
        self.work.append(sql)
        return "OK 0"

    async def fetch(self, sql, *args):
        self.work.append(sql)
        return []

    async def fetchval(self, sql, *args):
        self.work.append(sql)
        return None

    def acquire(self):
        self.work.append("acquire")
        raise AssertionError("database work while the fleet is paused")


def _start_services_tasks():
    tree = ast.parse(Path("grid/coordinator.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "start_services")
    return {ast.unparse(c.args[0]).replace(" ", "") for c in ast.walk(fn)
            if isinstance(c, ast.Call) and ast.unparse(c.func) == "asyncio.create_task"}


def test_every_start_services_task_is_gated_or_infrastructure():
    tasks = _start_services_tasks()
    assert tasks == INFRA | GATED, f"classify new task(s): {tasks - INFRA - GATED}"


def test_gated_task_modules_consult_runtime_gate():
    for path in ("retention.py", "footprint_compaction.py", "market_event_blocks.py", "maintenance.py",
                 "ml_orchestrator_service.py", "scientific_service.py", "history_analysis.py",
                 "strategy_journal.py", "research_rules.py",
                 "paper_trading.py", "research_experiments.py", "strategy_forward.py",
                 "research_orchestrator.py"):
        assert "market_work_allowed" in Path("grid", path).read_text(encoding="utf-8"), path


async def _run_for(coro, seconds=.3):
    task = asyncio.create_task(coro)
    await asyncio.sleep(seconds)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _settings(**kw):
    base = dict(retention_enabled=True, retention_market_events_days=7,
                retention_orderbook_snapshots_days=14, retention_footprint_days=30,
                retention_derivatives_days=365, retention_batch_size=100,
                retention_interval_minutes=5, footprint_compaction_enabled=True,
                disk_soft_free_gb=1, disk_hard_free_gb=1, disk_emergency_free_gb=1,
                ml_artifact_root="x", strategy_cache_dir="x", archive_root="x")
    base.update(kw)
    return SimpleNamespace(**base)


def _forbid(monkeypatch, module, *names):
    calls = []
    for name in names:
        async def boom(*a, _n=name, **k):
            calls.append(_n)
        monkeypatch.setattr(module, name, boom)
    return calls


def test_retention_scheduler_does_no_db_work_while_paused(monkeypatch):
    monkeypatch.setattr(retention, "PAUSED_POLL_SECONDS", .02)
    calls = _forbid(monkeypatch, retention, "cleanup_all", "retention_backlog")
    pool = GatePool()
    asyncio.run(_run_for(retention.retention_scheduler(pool, _settings())))
    assert calls == [] and pool.work == [] and pool.gate_reads > 1


def test_retention_scheduler_passes_gate_into_cleanup_when_active(monkeypatch):
    seen = []

    async def cleanup_all(pool, overrides, *, batch_size, gate):
        seen.append(gate)
        return {}

    async def backlog(*a):
        return 0
    monkeypatch.setattr(retention, "cleanup_all", cleanup_all)
    monkeypatch.setattr(retention, "retention_backlog", backlog)
    asyncio.run(_run_for(retention.retention_scheduler(GatePool("ACTIVE"), _settings()), .1))
    assert seen and seen[0] is retention.market_work_allowed


def test_cleanup_all_stops_between_datasets_and_batches(monkeypatch):
    done = []

    async def safe(pool, dataset, days, batch_size, *, gate):
        done.append(dataset)
        return 1
    monkeypatch.setattr(retention, "cleanup_dataset_safe", safe)
    answers = iter([True, True])

    async def gate(_executor):
        return next(answers, False)
    out = asyncio.run(retention.cleanup_all(object(), gate=gate))
    assert done == list(retention.RETENTION_DEFAULTS)[:2] and len(out) == 2


def test_cleanup_dataset_safe_closed_gate_runs_no_delete_batch():
    class Con:
        def __init__(self):
            self.sql = []

        async def execute(self, sql, *a):
            self.sql.append(sql)
            return "DELETE 0"

    class Pool:
        def __init__(self):
            self.con = Con()

        def acquire(self):
            con = self.con

            class Ctx:
                async def __aenter__(self):
                    return con

                async def __aexit__(self, *a):
                    return False
            return Ctx()

    async def closed(_executor):
        return False
    pool = Pool()
    assert asyncio.run(retention_v2.cleanup_dataset_safe(pool, "market_events", 7, gate=closed)) == 0
    assert pool.con.sql == []


def test_compaction_scheduler_does_no_db_work_while_paused(monkeypatch):
    monkeypatch.setattr(footprint_compaction, "PAUSED_POLL_SECONDS", .02)
    calls = _forbid(monkeypatch, footprint_compaction, "ensure_schema", "compact_once",
                    "cleanup_dataset_safe")
    pool = GatePool()
    asyncio.run(_run_for(footprint_compaction.compaction_scheduler(pool, _settings(), interval=.02)))
    assert calls == [] and pool.work == [] and pool.gate_reads > 1


def test_pack_scheduler_does_no_db_work_while_paused(monkeypatch):
    from grid import market_event_blocks
    monkeypatch.setattr(market_event_blocks, "PAUSED_POLL_SECONDS", .02)
    calls = _forbid(monkeypatch, market_event_blocks, "ensure_schema", "pack_once", "prune_blocks",
                    "prune_aggregates")
    pool = GatePool()
    asyncio.run(_run_for(market_event_blocks.pack_scheduler(pool, _settings(), interval=.02)))
    assert calls == [] and pool.work == [] and pool.gate_reads > 1


def test_pack_once_closed_gate_packs_nothing():
    from grid import market_event_blocks

    async def closed(_):
        return False
    pool = GatePool()
    out = asyncio.run(market_event_blocks.pack_once(pool, gate=closed))
    assert out["paused"] and pool.work == []


def test_maintenance_scheduler_does_no_work_while_paused(monkeypatch):
    monkeypatch.setattr(maintenance, "PAUSED_POLL_SECONDS", .02)
    calls = _forbid(monkeypatch, maintenance, "cleanup_control_metadata", "drain_owned_artifacts",
                    "maintain_postgres_statistics", "schema_type_audit")
    monkeypatch.setattr(maintenance, "disk_state", lambda *a: calls.append("disk_state"))
    pool = GatePool()
    asyncio.run(_run_for(maintenance.maintenance_scheduler(pool, _settings())))
    assert calls == [] and pool.work == [] and pool.gate_reads > 1


def test_ml_orchestrator_skips_ticks_while_paused(monkeypatch):
    pool = GatePool()
    svc = MLOrchestratorService(pool, None, None, interval=.02)
    ticks = []

    async def tick():
        ticks.append(1)
    svc.tick = tick

    async def go():
        task = asyncio.create_task(svc.run())
        await asyncio.sleep(.2)
        assert ticks == []
        pool.state = "ACTIVE"
        await asyncio.sleep(.1)
        svc.stop()
        await task
    asyncio.run(go())
    assert ticks and pool.work == [] and pool.gate_reads > 2


def test_scientific_service_consumes_nothing_while_paused():
    pool = GatePool()
    svc = ScientificResearchService(pool, poll_seconds=.01)
    work = []

    async def run_once():
        work.append("run_once")
        return 0

    async def mined():
        work.append("mining")
        return {"runs": [], "dataset_cutoff": None}
    svc.run_once = run_once
    svc.mining.run_closed_split_once = mined

    async def go():
        task = asyncio.create_task(svc.run())
        await asyncio.sleep(.3)
        svc.stop()
        await asyncio.wait_for(task, 5)
    asyncio.run(go())
    assert work == [] and pool.work == [] and pool.gate_reads >= 1


def test_scientific_service_rechecks_gate_before_mining():
    pool = GatePool("ACTIVE")
    svc = ScientificResearchService(pool, poll_seconds=.01)
    work = []

    async def run_once():
        work.append("run_once")
        pool.state = "PAUSED"  # pause arrives during the batch
        return 0

    async def mined():
        work.append("mining")
        return {"runs": [], "dataset_cutoff": None}
    svc.run_once = run_once
    svc.mining.run_closed_split_once = mined

    async def go():
        task = asyncio.create_task(svc.run())
        await asyncio.sleep(.2)
        svc.stop()
        await asyncio.wait_for(task, 5)
    asyncio.run(go())
    assert work == ["run_once"]


@pytest.mark.parametrize("state", ["PAUSED", "STOPPED", "INFRA_ONLY", "STOPPING"])
def test_non_active_states_all_block(state, monkeypatch):
    monkeypatch.setattr(retention, "PAUSED_POLL_SECONDS", .02)
    calls = _forbid(monkeypatch, retention, "cleanup_all")
    asyncio.run(_run_for(retention.retention_scheduler(GatePool(state), _settings()), .1))
    assert calls == []


def test_paper_matcher_matches_nothing_while_paused(monkeypatch):
    """Simulated orders are not matched while the fleet is paused; on resume
    matching continues (the paused window is then judged by capture continuity)."""
    pool = GatePool()
    passes = []

    async def run_once(p, at_ms=None, coverage=None):
        passes.append(p)
        return []
    monkeypatch.setattr(paper_trading, "run_once", run_once)
    matcher = paper_trading.PaperMatcher(pool, interval=.01)

    async def go():
        task = asyncio.create_task(matcher.run())
        await asyncio.sleep(.2)
        assert passes == []
        pool.state = "ACTIVE"
        await asyncio.sleep(.2)
        matcher.stop()
        await asyncio.wait_for(task, 5)
    asyncio.run(go())
    assert passes and pool.work == [] and pool.gate_reads > 2


def test_research_experiment_service_does_nothing_while_paused(monkeypatch):
    """No experiment, campaign submission or collection while paused; on
    resume the loop runs its pass (which then checks background_work_allowed)."""
    from grid import research_experiments
    monkeypatch.setattr(research_experiments.ResearchExperimentService, "PAUSED_POLL_SECONDS", .01)
    pool = GatePool()
    passes = []
    svc = research_experiments.ResearchExperimentService(pool, interval=.01)

    async def run_once():
        passes.append(1)
        return {"state": "OK"}
    svc.run_once = run_once

    async def go():
        task = asyncio.create_task(svc.run())
        await asyncio.sleep(.2)
        assert passes == []
        pool.state = "ACTIVE"
        await asyncio.sleep(.1)
        svc.stop()
        await asyncio.wait_for(task, 5)
    asyncio.run(go())
    assert passes and pool.work == [] and pool.gate_reads > 2


def test_strategy_forward_runner_places_nothing_while_paused(monkeypatch):
    from grid import strategy_forward
    monkeypatch.setattr(strategy_forward, "PAUSED_POLL_SECONDS", .01)
    pool = GatePool()
    passes = []

    async def run_once(p, now_ms=None, bars_for=None):
        passes.append(p)
        return []
    monkeypatch.setattr(strategy_forward, "run_once", run_once)
    runner = strategy_forward.StrategyForwardRunner(pool, interval=.01)

    async def go():
        task = asyncio.create_task(runner.run())
        await asyncio.sleep(.2)
        assert passes == []
        pool.state = "ACTIVE"
        await asyncio.sleep(.1)
        runner.stop()
        await asyncio.wait_for(task, 5)
    asyncio.run(go())
    assert passes and pool.work == [] and pool.gate_reads > 2


def test_research_orchestrator_service_does_nothing_while_paused(monkeypatch):
    """No orchestration advances (no Math, LLM, campaign or approval effect)
    while the fleet is paused; on resume the pass runs."""
    from grid import research_orchestrator
    monkeypatch.setattr(research_orchestrator.ResearchOrchestratorService, "PAUSED_POLL_SECONDS", .01)
    pool = GatePool()
    passes = []
    svc = research_orchestrator.ResearchOrchestratorService(pool, interval=.01)

    async def run_once():
        passes.append(1)
        return {"state": "OK"}
    svc.run_once = run_once

    async def go():
        task = asyncio.create_task(svc.run())
        await asyncio.sleep(.2)
        assert passes == []
        pool.state = "ACTIVE"
        await asyncio.sleep(.1)
        svc.stop()
        await asyncio.wait_for(task, 5)
    asyncio.run(go())
    assert passes and pool.work == [] and pool.gate_reads > 2


def test_research_orchestrator_pass_respects_background_work_allowed(monkeypatch):
    from grid import background_guard, research_orchestrator
    calls = []

    async def denied(pool):
        return False, ["paused"]

    async def advance(*a, **k):
        calls.append(a)
    monkeypatch.setattr(background_guard, "background_work_allowed", denied)
    monkeypatch.setattr(research_orchestrator, "advance", advance)
    pool = GatePool("ACTIVE")
    out = asyncio.run(research_orchestrator.ResearchOrchestratorService(pool).run_once())
    assert out == {"state": "PAUSED", "reasons": ["paused"]} and calls == [] and pool.work == []
