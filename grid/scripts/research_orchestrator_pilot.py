"""Pilot: the same small synthetic campaign under the plain and LangGraph engines.

    POSTGRES_DSN=... PYTHONPATH=<math/python> python scripts/research_orchestrator_pilot.py [plain|langgraph]

For one engine (a fresh process per engine, so peak RSS is comparable) it runs
in throwaway schemas of a real PostgreSQL:

* ``clean``  - the orchestration from plan to the operator decisions;
* ``repeat`` - the same again in a new schema (reproducibility);
* ``crash``  - a simulated crash after every step, lease expiry, resume.

and prints one JSON line: orchestrator time (advance calls only) and total
time, peak RSS, checkpoint rows/bytes, whether the crash run and the repeat
produced exactly the clean run's effects (proposals, attempts, LLM calls,
campaigns, fold jobs, experiments, report verdicts and contributions), and the
number of fake LLM calls. Synthetic AR(1) market; the LLM is a fake; no HTTP.
"""
import asyncio
import json
import os
import resource
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE), str(HERE / "tests")]

from test_research_orchestrator_postgres import (CRASH_POINTS, FakeClaude, Grid, drive_campaigns,  # noqa: E402
                                                 expire_lease, fingerprint, plan, run_experiments)

PILOT_PLAN = plan(name="pilot-compare", symbols=["BTCUSDT", "ETHUSDT"], nodes=["time_series", "volatility", "regimes"],
                  chains_per_node=2, budget={"max_llm_calls": 2, "max_hypotheses": 8})


async def run(engine, tmp, crash_points=()):
    from grid import research_orchestrator as ro
    llm = FakeClaude()
    async with Grid(tmp) as g:
        oid, _ = await ro.create_orchestration(g.pool, PILOT_PLAN, engine=engine)
        pending, orch_s, t0, passes = list(crash_points), 0.0, time.perf_counter(), 0
        while True:
            passes += 1
            crash = {pending[0]} if pending else set()
            a = time.perf_counter()
            try:
                out = await ro.advance(g.pool, oid, deps={"llm": llm}, crash_after=crash)
            except ro.SimulatedCrash:
                orch_s += time.perf_counter() - a
                pending.pop(0)
                await expire_lease(g, oid)
                continue
            orch_s += time.perf_counter() - a
            w = out.get("waiting")
            if out["state"] in ("DONE", "FAILED", "ERROR") or w == "AWAITING_OPERATOR_DECISIONS":
                break
            if w == "AWAITING_SUBMIT_APPROVAL":
                await ro.record_approval(g.pool, oid, "submit", "*", "pilot")
            elif w == "CAMPAIGNS_RUNNING":
                await drive_campaigns(g, tmp)
            elif w == "EXPERIMENTS_RUNNING":
                await run_experiments(g)
        total_s = time.perf_counter() - t0
        fp = await fingerprint(g, oid)
        reports = []
        for r in await g.pool.fetch("""SELECT campaign_id FROM research_orchestrator_proposals WHERE orchestration_id=$1
                AND campaign_id IS NOT NULL ORDER BY spec_sha256""", oid):
            rep = await ro.campaign_report(g.pool, r["campaign_id"])
            reports.append({"chain": rep["hypothesis"]["chain_label"], "verdict": rep["verdict"],
                            "layers": [(l["variant"], l["risk_matched_contribution_annual_mean"])
                                       for l in rep["contribution"]["layers"]]})
        storage = {}
        for t in ("research_orchestrator_checkpoints", "research_graph_checkpoints", "research_graph_blobs",
                  "research_graph_writes"):
            row = await g.pool.fetchrow(f"SELECT count(*) AS n, COALESCE(sum(pg_column_size(t.*)),0) AS b FROM {t} t")
            storage[t] = {"rows": row["n"], "bytes": int(row["b"])}
        for p in fp["proposals"]:
            p.pop("experiment_id", None)
        return {"outcome": out, "orchestrator_seconds": round(orch_s, 3), "total_seconds": round(total_s, 3),
                "advance_passes": passes, "fingerprint": fp, "reports": reports, "storage": storage,
                "llm_calls_made": len(llm.prompts), "crash_points_left": pending}


async def main(engine):
    from grid import research_llm
    os.environ["ANTHROPIC_API_KEY"] = "fake-pilot-key"          # the fake LLM is injected; no HTTP at all

    def no_network(request, timeout):
        raise AssertionError("the pilot makes no HTTP calls")
    research_llm._open = no_network
    base = Path(os.environ.get("PILOT_TMP", "/tmp")) / f"orc-pilot-{engine}-{uuid.uuid4().hex[:8]}"
    clean = await run(engine, base / "clean")
    repeat = await run(engine, base / "repeat")
    crash = await run(engine, base / "crash", CRASH_POINTS)
    same = lambda a, b: a["fingerprint"] == b["fingerprint"] and a["reports"] == b["reports"]  # noqa: E731
    out = {"engine": engine, "outcome": clean["outcome"],
           "hypotheses": len(clean["fingerprint"]["proposals"]), "campaigns": clean["fingerprint"]["campaigns"],
           "fold_jobs": clean["fingerprint"]["fold_jobs"],
           "verdicts": sorted(r["verdict"] for r in clean["reports"]),
           "orchestrator_seconds": [clean["orchestrator_seconds"], repeat["orchestrator_seconds"]],
           "total_seconds": [clean["total_seconds"], repeat["total_seconds"]],
           "crash_run": {"orchestrator_seconds": crash["orchestrator_seconds"], "crashes": len(CRASH_POINTS),
                         "points_not_reached": crash["crash_points_left"], "same_effects_as_clean": same(clean, crash),
                         "llm_calls": crash["llm_calls_made"]},
           "reproducible": same(clean, repeat), "llm_calls": clean["llm_calls_made"],
           "storage": clean["storage"], "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)}
    print(json.dumps(out, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "plain"))
