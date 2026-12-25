"""OPTIONAL LangGraph engine of the research orchestrator (pilot).

Selected with ``GRID_RESEARCH_ORCHESTRATOR=langgraph`` when the orchestration
is created (optional extra ``grid/requirements-langgraph.txt``). The plain-Python engine in
``research_orchestrator`` is the production default; both engines run the
SAME step functions, so ids, effects and results are identical.

Graph: ``StateGraph`` over a small JSON state. ``propose`` fans out with
``Send`` to one generic ``specialist`` worker per specialization node; their
results are merged by a list reducer. A step that has to wait (operator
approval, campaigns, experiments) calls ``interrupt``; the driver resumes it
with ``Command(resume=...)`` on the next pass, and the node re-runs from its
start (its effects are idempotent, the decision is re-read from the DB).

Checkpoints are kept in Postgres (``research_graph_*``, migration 65) by
:class:`PgCheckpointSaver`: LangGraph's in-memory saver whose new entries are
written through after every ``put`` / ``put_writes`` and loaded per thread
(thread id = orchestration id). Values are LangGraph-serde serialized bytes.

Retry of a node can repeat its external effects: they are idempotent by
stable ids and fenced by the owner check, exactly as in the plain engine.
"""
from __future__ import annotations

import operator
from typing import Annotated, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, Send, interrupt

from . import research_orchestrator as ro


class PgCheckpointSaver(InMemorySaver):
    """In-memory saver with write-through to Postgres (asyncpg pool)."""

    def __init__(self, pool):
        super().__init__()
        self.pool = pool

    async def aload(self, thread_id):
        rows = await self.pool.fetch("""SELECT * FROM research_graph_checkpoints WHERE thread_id=$1
            ORDER BY checkpoint_id""", thread_id)
        for r in rows:
            self.storage[thread_id][r["checkpoint_ns"]][r["checkpoint_id"]] = (
                (r["type"], bytes(r["checkpoint"])), (r["metadata_type"], bytes(r["metadata"])), r["parent_id"])
        for r in await self.pool.fetch("SELECT * FROM research_graph_blobs WHERE thread_id=$1", thread_id):
            self.blobs[(thread_id, r["checkpoint_ns"], r["channel"], r["version"])] = (r["type"], bytes(r["blob"]))
        for r in await self.pool.fetch("SELECT * FROM research_graph_writes WHERE thread_id=$1", thread_id):
            self.writes[(thread_id, r["checkpoint_ns"], r["checkpoint_id"])][(r["task_id"], r["idx"])] = (
                r["task_id"], r["channel"], (r["type"], bytes(r["value"])), r["task_path"])
        return len(rows)

    async def aput(self, config, checkpoint, metadata, new_versions):
        out = self.put(config, checkpoint, metadata, new_versions)
        thread, ns = out["configurable"]["thread_id"], out["configurable"]["checkpoint_ns"]
        cid = out["configurable"]["checkpoint_id"]
        (ctype, cbytes), (mtype, mbytes), parent = self.storage[thread][ns][cid]
        async with self.pool.acquire() as con:
            async with con.transaction():
                await con.execute("""INSERT INTO research_graph_checkpoints(thread_id,checkpoint_ns,checkpoint_id,type,
                    checkpoint,metadata_type,metadata,parent_id) VALUES($1,$2,$3,$4,$5,$6,$7,$8)
                    ON CONFLICT DO NOTHING""", thread, ns, cid, ctype, cbytes, mtype, mbytes, parent)
                for channel, version in new_versions.items():
                    btype, blob = self.blobs[(thread, ns, channel, version)]
                    await con.execute("""INSERT INTO research_graph_blobs(thread_id,checkpoint_ns,channel,version,type,
                        blob) VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING""", thread, ns, channel, str(version),
                                      btype, blob)
        return out

    async def aput_writes(self, config, writes, task_id, task_path=""):
        self.put_writes(config, writes, task_id, task_path)
        c = config["configurable"]
        key = (c["thread_id"], c.get("checkpoint_ns", ""), c["checkpoint_id"])
        rows = [(k, v) for k, v in (self.writes.get(key) or {}).items() if k[0] == task_id]
        async with self.pool.acquire() as con:
            async with con.transaction():
                for (tid, idx), (_, channel, (vtype, value), path) in rows:
                    await con.execute("""INSERT INTO research_graph_writes(thread_id,checkpoint_ns,checkpoint_id,
                        task_id,idx,channel,type,value,task_path) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)
                        ON CONFLICT DO NOTHING""", key[0], key[1], key[2], tid, int(idx), channel, vtype, value, path)


APPROVAL_STEPS = ("await_submit", "decisions")
POLLING_PREVIOUS = {"await_campaigns": "submit", "await_experiments": "experiments"}


class GraphState(TypedDict, total=False):
    data: dict
    node_results: Annotated[list, operator.add]


def build_graph(ctx):
    """Compile the orchestration graph for ``ctx`` (closures over the context)."""

    async def mirror(name, data, kind, reason):
        status = None
        if kind == "wait":
            status = ro.WAIT_STATUS.get(reason, "RUNNING")
        elif kind == "fail":
            status = "FAILED"
        else:
            status = "RUNNING" if ro.STEPS.index(name) >= ro.STEPS.index("submit") else "PLANNING"
        await ro.record_progress(ctx, ro.STEPS.index(name) + (1 if kind == "done" else 0), name, data,
                                 status=status, waiting=reason if kind == "wait" else None,
                                 error=reason if kind == "fail" else None)

    async def approvals_count():
        return int(await ctx.pool.fetchval("""SELECT count(*) FROM research_orchestrator_approvals
            WHERE orchestration_id=$1""", ctx.oid))

    def step_node(name):
        async def run(state):
            data = {k: v for k, v in (state.get("data") or {}).items() if k not in ("polling", "waiting")}
            kind, reason, data = await ro.STEP_FUNCS[name](ctx, data)
            if kind == "wait" and name in APPROVAL_STEPS:
                # Human-in-the-loop: pause the graph; the driver resumes it only
                # after a new operator approval. A resumed node re-runs from its
                # start, so the step is re-evaluated after every interrupt.
                while kind == "wait":
                    await mirror(name, data, kind, reason)
                    interrupt({"waiting": reason, "step": name, "approvals": await approvals_count()})
                    kind, reason, data = await ro.STEP_FUNCS[name](ctx, data)
            if kind == "wait":
                # Polling wait (campaigns, experiments): end this run; the driver
                # re-enters this node on its next pass.
                await mirror(name, data, kind, reason)
                return {"data": dict(data, polling=name, waiting=reason)}
            ctx.crash(name)
            await mirror(name, data, kind, reason)
            if kind == "fail":
                return {"data": dict(data, failed=reason)}
            return {"data": data}
        return run

    async def specialist(arg):
        out = await ro.propose_node(ctx, arg["data"], arg["node"])
        return {"node_results": [out]}

    async def merge(state):
        data = ro.merge_proposals(dict(state.get("data") or {}), state.get("node_results") or [])
        ctx.crash("propose")
        await mirror("propose", data, "done", None)
        return {"data": data}

    def fan_out(state):
        if (state.get("data") or {}).get("failed"):
            return END
        return [Send("specialist", {"node": n, "data": state.get("data") or {}}) for n in ctx.plan["nodes"]]

    def after(name):
        def route(state):
            data = state.get("data") or {}
            return END if data.get("failed") or data.get("polling") else name
        return route

    g = StateGraph(GraphState)
    g.add_node("resolve_window", step_node("resolve_window"))
    g.add_node("specialist", specialist)
    g.add_node("merge_proposals", merge)
    rest = [s for s in ro.STEPS if s not in ("resolve_window", "propose")]
    for s in rest:
        g.add_node(s, step_node(s))
    g.add_edge(START, "resolve_window")
    g.add_conditional_edges("resolve_window", fan_out, ["specialist", END])
    g.add_edge("specialist", "merge_proposals")
    g.add_edge("merge_proposals", rest[0])
    for a, b in zip(rest, rest[1:]):
        g.add_conditional_edges(a, after(b), [b, END])
    g.add_edge(rest[-1], END)
    return g


async def run_graph(ctx):
    saver = PgCheckpointSaver(ctx.pool)
    await saver.aload(ctx.oid)
    graph = build_graph(ctx).compile(checkpointer=saver)
    config = {"configurable": {"thread_id": ctx.oid}, "recursion_limit": 64}
    snap = await graph.aget_state(config)
    pending = [i.value for t in snap.tasks for i in t.interrupts]
    data = snap.values.get("data") or {}
    if not snap.values and not snap.next:
        await graph.ainvoke({"data": {}, "node_results": []}, config)
    elif pending:
        n = int(await ctx.pool.fetchval("""SELECT count(*) FROM research_orchestrator_approvals
            WHERE orchestration_id=$1""", ctx.oid))
        if n <= pending[0]["approvals"]:
            return {"state": "WAITING", "waiting": pending[0]["waiting"], "step": pending[0]["step"]}
        await graph.ainvoke(Command(resume=n), config)
    elif snap.next:
        await graph.ainvoke(None, config)          # crashed mid-run: continue from the last checkpoint
    elif data.get("polling"):
        clean = {k: v for k, v in data.items() if k not in ("polling", "waiting")}
        await graph.aupdate_state(config, {"data": clean}, as_node=POLLING_PREVIOUS[data["polling"]])
        await graph.ainvoke(None, config)
    snap = await graph.aget_state(config)
    waiting = [i.value for t in snap.tasks for i in t.interrupts]
    data = snap.values.get("data") or {}
    if waiting:
        return {"state": "WAITING", "waiting": waiting[0]["waiting"], "step": waiting[0]["step"]}
    if data.get("polling"):
        return {"state": "WAITING", "waiting": data["waiting"], "step": data["polling"]}
    if data.get("failed"):
        return {"state": "FAILED", "error": data["failed"]}
    if not snap.next:
        await ro.record_progress(ctx, None, "done", data, status="DONE", waiting=None)
        return {"state": "DONE"}
    return {"state": "RUNNING"}
