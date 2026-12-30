"""Thin research orchestrator over the existing chain (Grid).

    Grid data -> typed hypothesis (StrategySpec) -> Math computations ->
    out-of-sample checks (protocol, campaigns) -> order simulation ->
    paper-forward

The orchestrator owns hypothesis contracts (everything becomes a Math
``StrategySpec``), budgets, versions, admission rules and scoring. It owns no
scheduler and computes nothing itself: chains and screens are Math calls
(in-process ``market_compute_api``), campaigns are ``research_campaigns``
(ordinary compute jobs placed by the existing dispatcher), experiments,
reveals and paper-forward are ``research_experiments`` / ``strategy_forward``.

Steps (``STEPS``), identical in both engines:

    resolve_window -> propose (specialization nodes) -> llm_propose ->
    review_pre (statistical reviewer: leakage canary, link contribution vs the
    simple baseline, Lean hook) -> estimate (N x symbols x timeframes x folds,
    CPU from measured campaigns, budget truncation) -> await_submit (operator)
    -> submit (campaigns) -> await_campaigns -> review_post (statistical +
    execution reviewers on campaign ablations / DSR / SPA) -> explain (LLM,
    optional) -> experiments (dev run on the full window) ->
    await_experiments -> decisions (operator: reveal, then forward)

Idempotency and recovery
    Every proposal, LLM call and campaign has a stable id:
    ``sha256(canonical [orchestration_id, node, step, input digest])``. Effects
    are written through tables with that id as key (``ON CONFLICT DO NOTHING``)
    or through the existing idempotent routes (experiment ids, stable campaign
    ids, reveal, forward start). Before every write the owner is checked: a
    claim writes a fresh ``owner_attempt`` with a lease and every write
    re-reads the row ``FOR UPDATE`` with ``owner_attempt=<mine>``. An LLM call
    is at most once: its row is written STARTED before the HTTP request; a
    replay finding STARTED marks it ABANDONED instead of calling again.
    After each step the plain engine appends a checkpoint
    (``research_orchestrator_checkpoints``) and moves ``cursor``; the
    LangGraph engine (``research_orchestrator_graph``) keeps graph checkpoints
    in Postgres (``research_graph_*``). A replayed step re-runs its idempotent
    effects and finds them done.

No order or exchange path: every row carries ``trading_authorized=false``.
Holdout numbers never leave operator routes; the LLM sees planner views only.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import uuid
from dataclasses import dataclass, field

from .compute_history import canonical_json
from .research_experiments import (AUTHORITY, HEX64, SYMBOL, TIMEFRAME_MS, ExperimentRefused, _dumps, _json)

log = logging.getLogger("research_orchestrator")

VERSION = "grid.research.orchestrator.v1"
ENGINES = ("plain", "langgraph")
ENGINE_ENV = "GRID_RESEARCH_ORCHESTRATOR"
NODES = ("time_series", "volatility", "regimes", "spectral", "geometry", "cross_market", "microstructure",
         "composition", "orderbook", "levels", "derivatives", "market_adapter")
REVIEWERS = ("statistical_reviewer", "execution_reviewer")
NODE_FAMILIES = {"time_series": ["time_series"], "volatility": ["volatility"], "regimes": ["regime"],
                 "spectral": ["spectral"], "geometry": ["geometry", "dynamics", "algebraic_geometry"],
                 "cross_market": ["cross_market"], "microstructure": ["microstructure"], "composition": None,
                 "orderbook": ["orderbook"], "levels": ["levels"], "derivatives": ["derivatives"],
                 "market_adapter": ["spectral", "distribution", "time_series"]}
BAR_SOURCES = ["PriceSeries", "ReturnSeries", "OHLCSeries", "VolumeSeries"]
# Sources a node's chains may read. ``LevelSet`` is built from the bars (Math
# ``levels_source``); book, trade tape and derivatives make the spec require
# that data, and review_pre refuses the spec when the window has none.
NODE_SOURCES = {"cross_market": BAR_SOURCES + ["MultiSeries"],
                "microstructure": BAR_SOURCES + ["TradeTape", "BookSnapshotSeries"],
                "orderbook": BAR_SOURCES + ["LevelSet", "TradeTape", "BookFeatures", "BookSnapshotSeries"],
                "levels": BAR_SOURCES + ["LevelSet"],
                "derivatives": BAR_SOURCES + ["DerivativesSeries"]}
# requires flag -> refusal when the window has no such stored data
NO_DATA_CODES = {"trades": "NO_TRADE_HISTORY", "book": "NO_BOOK_HISTORY", "funding": "NO_DERIVATIVES_HISTORY",
                 "footprint": "NO_FOOTPRINT_HISTORY"}
# What a campaign fold job receives (the market-history document: candles,
# 1m trade aggregates, derivatives). Order books and footprints are not in it.
CAMPAIGN_DATA = frozenset(("trades", "funding"))
STEPS = ("resolve_window", "propose", "llm_propose", "review_pre", "estimate", "await_submit", "submit",
         "await_campaigns", "review_post", "explain", "experiments", "await_experiments", "decisions")
STATUSES = ("PLANNING", "AWAITING_SUBMIT", "RUNNING", "AWAITING_DECISIONS", "DONE", "FAILED", "CANCELLED")
WAIT_STATUS = {"AWAITING_SUBMIT_APPROVAL": "AWAITING_SUBMIT", "CAMPAIGNS_RUNNING": "RUNNING",
               "EXPERIMENTS_RUNNING": "RUNNING", "AWAITING_OPERATOR_DECISIONS": "AWAITING_DECISIONS"}
DEFAULT_BUDGET = {"max_hypotheses": 30, "cpu_seconds": 4 * 4 * 3600, "max_llm_calls": 2, "max_lean_checks": 4}
ASSUMED_CPU_PER_EVAL = (2.0, 30.0)        # seconds per fold job when nothing was measured yet
LEASE = "15 minutes"
SCREEN_MAX_BARS = 2048
SCREEN_MIN_BARS = 256
SCREEN_MAX_MINUTES = 20_160          # Math's bound on one screen history document
MIN_HOLDOUT_FRACTION = 0.1
DSR_THRESHOLD = 0.95
SPA_ALPHA = 0.05
MAX_DRAWDOWN_HARD = 0.3
MAX_LEVERAGE_HARD = 3.0
ASSUMED_SHARE_FLAG = 0.5
ORCHESTRATOR_KINDS = ("planner_proposal", "llm_proposal")

SCHEMA_64 = [
"""CREATE TABLE IF NOT EXISTS research_orchestrations(
orchestration_id text PRIMARY KEY CHECK(orchestration_id ~ '^[0-9a-f]{64}$'),
name text NOT NULL, version text NOT NULL, engine text NOT NULL CHECK(engine IN('plain','langgraph')),
plan jsonb NOT NULL, budget jsonb NOT NULL, estimate jsonb,
status text NOT NULL DEFAULT 'PLANNING' CHECK(status IN('PLANNING','AWAITING_SUBMIT','RUNNING','AWAITING_DECISIONS',
  'DONE','FAILED','CANCELLED')),
paused boolean NOT NULL DEFAULT false, cursor integer NOT NULL DEFAULT 0, waiting text, error text,
state jsonb NOT NULL DEFAULT '{}'::jsonb, state_sha256 text,
owner_attempt uuid, owner_until timestamptz,
created_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
trading_authorized boolean NOT NULL DEFAULT false CHECK(NOT trading_authorized),
execution_authority boolean NOT NULL DEFAULT false CHECK(NOT execution_authority))""",
"CREATE INDEX IF NOT EXISTS research_orchestrations_status_idx ON research_orchestrations(status,updated_at)",
"""CREATE TABLE IF NOT EXISTS research_orchestrator_checkpoints(
orchestration_id text NOT NULL REFERENCES research_orchestrations(orchestration_id),
seq integer NOT NULL CHECK(seq>0), step text NOT NULL, owner_attempt uuid NOT NULL,
state jsonb NOT NULL, state_sha256 text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
PRIMARY KEY(orchestration_id,seq))""",
"""CREATE TABLE IF NOT EXISTS research_orchestrator_proposals(
proposal_id text PRIMARY KEY CHECK(proposal_id ~ '^[0-9a-f]{64}$'),
orchestration_id text NOT NULL REFERENCES research_orchestrations(orchestration_id),
node text NOT NULL, source text NOT NULL CHECK(source IN('node','llm')), chain jsonb,
spec jsonb, spec_sha256 text, lineage_sha256 text, formal_property jsonb, rationale text,
status text NOT NULL CHECK(status IN('PROPOSED','REFUSED','REJECTED','ADMITTED','NOT_SELECTED','CAMPAIGN','REVIEWED')),
refusal text, pre_review jsonb, post_review jsonb, lean jsonb, score double precision,
campaign_id uuid, experiment_id text, verdict text,
created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now())""",
"CREATE INDEX IF NOT EXISTS research_orchestrator_proposals_orch_idx ON research_orchestrator_proposals(orchestration_id,status)",
"""CREATE UNIQUE INDEX IF NOT EXISTS research_orchestrator_proposals_campaign_idx
ON research_orchestrator_proposals(campaign_id) WHERE campaign_id IS NOT NULL""",
"""CREATE TABLE IF NOT EXISTS research_orchestrator_approvals(
orchestration_id text NOT NULL REFERENCES research_orchestrations(orchestration_id),
action text NOT NULL CHECK(action IN('submit','reveal','forward')), target text NOT NULL,
approved_by text NOT NULL, payload jsonb NOT NULL DEFAULT '{}'::jsonb, created_at timestamptz NOT NULL DEFAULT now(),
PRIMARY KEY(orchestration_id,action,target))""",
# Checkpoints and approvals are evidence: never rewritten.
"""CREATE TRIGGER research_orchestrator_checkpoints_append_only BEFORE UPDATE OR DELETE
ON research_orchestrator_checkpoints FOR EACH ROW EXECUTE FUNCTION research_append_only()""",
"""CREATE TRIGGER research_orchestrator_approvals_append_only BEFORE UPDATE OR DELETE
ON research_orchestrator_approvals FOR EACH ROW EXECUTE FUNCTION research_append_only()""",
]

SCHEMA_65 = [
"""CREATE TABLE IF NOT EXISTS research_llm_calls(
call_id text PRIMARY KEY CHECK(call_id ~ '^[0-9a-f]{64}$'),
orchestration_id text NOT NULL REFERENCES research_orchestrations(orchestration_id),
node text NOT NULL, purpose text NOT NULL CHECK(purpose IN('propose','explain')),
prompt text NOT NULL, prompt_sha256 text NOT NULL, model text,
status text NOT NULL CHECK(status IN('STARTED','DONE','FAILED','ABANDONED','SKIPPED')),
owner_attempt uuid NOT NULL, response jsonb, error text, usage jsonb,
created_at timestamptz NOT NULL DEFAULT now(), completed_at timestamptz)""",
"CREATE INDEX IF NOT EXISTS research_llm_calls_orch_idx ON research_llm_calls(orchestration_id,created_at)",
# LangGraph pilot checkpointer (research_orchestrator_graph.PgCheckpointSaver): serialized by
# LangGraph's own serde, keyed exactly as its in-memory saver keys them.
"""CREATE TABLE IF NOT EXISTS research_graph_checkpoints(
thread_id text NOT NULL, checkpoint_ns text NOT NULL, checkpoint_id text NOT NULL,
type text NOT NULL, checkpoint bytea NOT NULL, metadata_type text NOT NULL, metadata bytea NOT NULL,
parent_id text, created_at timestamptz NOT NULL DEFAULT now(),
PRIMARY KEY(thread_id,checkpoint_ns,checkpoint_id))""",
"""CREATE TABLE IF NOT EXISTS research_graph_blobs(
thread_id text NOT NULL, checkpoint_ns text NOT NULL, channel text NOT NULL, version text NOT NULL,
type text NOT NULL, blob bytea NOT NULL, PRIMARY KEY(thread_id,checkpoint_ns,channel,version))""",
"""CREATE TABLE IF NOT EXISTS research_graph_writes(
thread_id text NOT NULL, checkpoint_ns text NOT NULL, checkpoint_id text NOT NULL, task_id text NOT NULL,
idx integer NOT NULL, channel text NOT NULL, type text NOT NULL, value bytea NOT NULL, task_path text NOT NULL,
PRIMARY KEY(thread_id,checkpoint_ns,checkpoint_id,task_id,idx))""",
]


class OrchestratorRefused(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


class StaleOwner(Exception):
    """This process no longer owns the orchestration: stop without writing."""


class SimulatedCrash(Exception):
    """Test/pilot hook: the process dies after a step's effects, before its checkpoint."""


def sha(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def stable_id(orchestration_id, node, step, digest):
    """Stable id of an experiment/attempt/LLM call/campaign of an orchestration."""
    return sha([orchestration_id, node, step, digest])


def plan_seed(plan):
    return sha([VERSION, "plan", plan])


def stable_uuid(*parts):
    return uuid.UUID(sha(list(parts))[:32])


# ------------------------------------------------------------------ plan and estimate

def normalize_plan(raw):
    """Validated, defaulted plan document (raises OrchestratorRefused)."""
    allowed = {"name", "symbols", "peer_symbol", "timeframes", "folds", "start_ms", "end_ms", "nodes",
               "chains_per_node", "max_depth", "llm", "budget", "protocol", "cores", "cost_model", "screen",
               "auto_submit", "adapter_version"}
    if type(raw) is not dict:
        raise OrchestratorRefused("BAD_PLAN", "object required")
    unknown = set(raw) - allowed
    if unknown:
        raise OrchestratorRefused("UNKNOWN_FIELD", ",".join(sorted(unknown)))
    name = raw.get("name", "orchestration")
    if type(name) is not str or not 1 <= len(name) <= 80:
        raise OrchestratorRefused("BAD_NAME")
    symbols = raw.get("symbols")
    if (type(symbols) is not list or not 1 <= len(symbols) <= 16 or len(set(symbols)) != len(symbols)
            or any(type(s) is not str or not SYMBOL.match(s) for s in symbols)):
        raise OrchestratorRefused("BAD_SYMBOLS", "1..16 unique symbols")
    peer = raw.get("peer_symbol")
    if peer is not None and (type(peer) is not str or not SYMBOL.match(peer) or peer in symbols):
        raise OrchestratorRefused("BAD_PEER")
    tfs = raw.get("timeframes", ["5m"])
    if (type(tfs) is not list or not 1 <= len(tfs) <= 4 or len(set(tfs)) != len(tfs)
            or any(tf not in TIMEFRAME_MS for tf in tfs)):
        raise OrchestratorRefused("BAD_TIMEFRAMES", f"1..4 of {sorted(TIMEFRAME_MS)}")
    folds = raw.get("folds", 4)
    if type(folds) is not int or not 2 <= folds <= 12:
        raise OrchestratorRefused("BAD_FOLDS", "2..12")
    nodes = raw.get("nodes", list(NODES))
    if type(nodes) is not list or not nodes or any(n not in NODES for n in nodes) or len(set(nodes)) != len(nodes):
        raise OrchestratorRefused("BAD_NODES", ",".join(NODES))
    per = raw.get("chains_per_node", 2)
    depth = raw.get("max_depth", 2)
    if type(per) is not int or not 1 <= per <= 8 or type(depth) is not int or not 1 <= depth <= 2:
        raise OrchestratorRefused("BAD_SEARCH", "chains_per_node 1..8, max_depth 1..2")
    llm = raw.get("llm", False)
    if type(llm) is not bool:
        raise OrchestratorRefused("BAD_LLM")
    auto_submit=raw.get('auto_submit',False)
    if type(auto_submit) is not bool or auto_submit and (nodes!=['market_adapter'] or llm):
        raise OrchestratorRefused('BAD_AUTOMATION','automatic research submission is confined to the market pilot')
    if 'market_adapter' in nodes:
        from .market_hypothesis_adapter import VERSION as adapter_version
        if raw.get('adapter_version',adapter_version)!=adapter_version:
            raise OrchestratorRefused('BAD_ADAPTER_VERSION')
    elif 'adapter_version' in raw:
        raise OrchestratorRefused('BAD_ADAPTER_VERSION')
    budget = dict(DEFAULT_BUDGET)
    braw = raw.get("budget", {})
    if type(braw) is not dict or set(braw) - set(DEFAULT_BUDGET):
        raise OrchestratorRefused("BAD_BUDGET", ",".join(DEFAULT_BUDGET))
    budget.update(braw)
    limits = {"max_hypotheses": (1, 64), "cpu_seconds": (1, 10 ** 8), "max_llm_calls": (0, 16),
              "max_lean_checks": (0, 16)}
    for k, (lo, hi) in limits.items():
        v = budget[k]
        if isinstance(v, bool) or type(v) not in (int, float) or not lo <= v <= hi or (k != "cpu_seconds" and type(v) is not int):
            raise OrchestratorRefused("BAD_BUDGET", f"{k} {lo}..{hi}")
    protocol = raw.get("protocol", {})
    if type(protocol) is not dict or "fold_index" in protocol or "reveal_holdout" in protocol or "folds" in protocol:
        raise OrchestratorRefused("BAD_PROTOCOL", "folds is a plan field; fold_index/reveal are never set here")
    cores = raw.get("cores")
    if cores is not None and (type(cores) is not int or not 1 <= cores <= 4096):
        raise OrchestratorRefused("BAD_CORES")
    for k in ("start_ms", "end_ms"):
        v = raw.get(k)
        if v is not None and (type(v) is not int or v < 0 or v % 60_000):
            raise OrchestratorRefused("BAD_WINDOW", f"{k}: 1m-aligned ms")
    cost = raw.get("cost_model")
    if cost is not None and type(cost) is not dict:
        raise OrchestratorRefused("BAD_COST_MODEL")
    screen = raw.get("screen", {})
    if type(screen) is not dict or set(screen) - {"leakage_ic", "max_bars"}:
        raise OrchestratorRefused("BAD_SCREEN", "leakage_ic, max_bars")
    out={"name": name, "symbols": list(symbols), "peer_symbol": peer, "timeframes": list(tfs), "folds": folds,
            "start_ms": raw.get("start_ms"), "end_ms": raw.get("end_ms"), "nodes": list(nodes),
            "chains_per_node": per, "max_depth": depth, "llm": llm, "budget": budget, "protocol": dict(protocol),
            "cores": cores, "cost_model": cost, "screen": dict(screen)}
    if 'market_adapter' in nodes:
        out['adapter_version']=adapter_version
    if auto_submit:
        out['auto_submit']=True
    return out


def plan_estimate(hypotheses, symbols, timeframes, folds, cpu_per_eval, cores):
    """Evaluations (one fold job each) and CPU / wall estimate of a campaign plan.

    ``cpu_per_eval``: (low, high, basis) seconds per fold job."""
    evaluations = int(hypotheses) * int(symbols) * int(timeframes) * int(folds)
    low, high, basis = cpu_per_eval
    core_low, core_high = evaluations * low / 3600.0, evaluations * high / 3600.0
    return {"formula": "hypotheses x symbols x timeframes x folds", "hypotheses": int(hypotheses),
            "symbols": int(symbols), "timeframes": int(timeframes), "folds": int(folds),
            "evaluations": evaluations,
            "cpu_seconds_per_evaluation": {"low": low, "high": high, "basis": basis},
            "cpu_seconds": {"low": round(evaluations * low, 3), "high": round(evaluations * high, 3)},
            "core_hours": {"low": round(core_low, 4), "high": round(core_high, 4)}, "cores": int(cores),
            "wall_hours": {"low": round(core_low / cores, 4), "high": round(core_high / cores, 4)},
            "excludes": "data loading, queueing and coordinator overhead"}


async def measured_cpu_per_eval(pool):
    """(p25, p90, basis) of process CPU seconds per campaign fold job (last 500)."""
    rows = await pool.fetch("""SELECT cpu_seconds FROM research_campaign_evaluations WHERE status='DONE'
        AND cpu_seconds>0 ORDER BY collected_at DESC NULLS LAST LIMIT 500""")
    xs = sorted(float(r["cpu_seconds"]) for r in rows)
    if len(xs) < 4:
        return ASSUMED_CPU_PER_EVAL + ("ASSUMED_NO_MEASUREMENT",)

    def q(p):
        return xs[min(len(xs) - 1, int(p * (len(xs) - 1) + 0.5))]
    return (round(q(0.25), 6), round(q(0.9), 6), f"MEASURED:{len(xs)}_fold_jobs")


def default_cores():
    from .config import settings
    from .research_campaigns import MAX_ACTIVE_JOBS
    return max(1, min(int(settings.compute_max_concurrent_jobs), MAX_ACTIVE_JOBS))


# ------------------------------------------------------------------ context

def _market():
    import market_compute_api
    return market_compute_api


async def default_history(pool, symbol, start_ms, end_ms):
    from .compute_history import build_market_history
    async with pool.acquire() as con:
        async with con.transaction(isolation="repeatable_read", readonly=True):
            return await build_market_history(con, symbol, start_ms, end_ms)


def default_lean(name, source):
    try:
        from math_formal.lean_check import check_lemma
    except ImportError:
        return {"status": "UNAVAILABLE", "name": name, "reason": "MATH_FORMAL_NOT_INSTALLED"}
    out = check_lemma(name, source, timeout=120)
    return {k: out.get(k) for k in ("status", "name", "reason")}


@dataclass
class Ctx:
    pool: object
    oid: str
    owner: uuid.UUID
    plan: dict
    engine: str = "plain"
    llm: object = None
    lean: object = default_lean
    math: object = None
    history: object = default_history
    crash_after: set = field(default_factory=set)
    cache: dict = field(default_factory=dict)

    def __post_init__(self):
        # Hypotheses depend on the plan only (not on the engine or the row id):
        # the same plan yields the same specs, lineages and experiment ids.
        self.seed = plan_seed(self.plan)
        if self.math is None:
            self.math = _market()
        if self.llm is None:
            from .research_llm import call_claude
            self.llm = call_claude

    def crash(self, point):
        if point in self.crash_after:
            self.crash_after.discard(point)
            raise SimulatedCrash(point)

    async def fence(self, con):
        ok = await con.fetchval("""SELECT 1 FROM research_orchestrations WHERE orchestration_id=$1
            AND owner_attempt=$2 AND owner_until>now() FOR UPDATE""", self.oid, self.owner)
        if not ok:
            raise StaleOwner(self.oid)

    async def check_owner(self):
        async with self.pool.acquire() as con:
            async with con.transaction():
                await self.fence(con)

    async def write(self, fn):
        async with self.pool.acquire() as con:
            async with con.transaction():
                await self.fence(con)
                return await fn(con)


# ------------------------------------------------------------------ hypothesis contracts

def chain_requires(methods):
    """``data.requires`` and the peer need of a chain, derived from the input
    types of its methods in the Math registry (every source type, not a hand
    list): TradeTape -> trades, BookFeatures/BookSnapshotSeries -> book,
    DerivativesSeries -> funding, FootprintSeries -> footprint, MultiSeries -> peer."""
    from math_research_methods import default_registry
    from math_backtest.research.strategy_spec import requires_for_types
    reg = default_registry()
    # An unknown method (e.g. an LLM proposal) adds nothing here: Math's spec
    # normalization refuses it with UNKNOWN_METHOD.
    types = {t for m in methods if m in reg._specs for p in reg._specs[m].inputs for t in p.types}
    requires, peer = requires_for_types(types)
    return {k: v for k, v in requires.items() if v or k in ("trades", "book")}, peer


def data_refusals(requires, available):
    """Refusal codes for a spec's required data: none stored in the window
    (``NO_<KIND>_HISTORY``), or stored but never served to campaign jobs."""
    out = []
    for key, code in NO_DATA_CODES.items():
        if not requires.get(key):
            continue
        if not available.get(key):
            out.append(f"{code}: the window has no stored {key} data")
        elif key not in CAMPAIGN_DATA:
            out.append(f"{key.upper()}_NOT_SERVED_TO_CAMPAIGNS: campaign jobs carry no {key} data")
    return out


async def window_data(pool, symbol, start_ms, end_ms):
    """Which kinds of stored data exist for ``symbol`` in the window."""
    from .compute_history import dt_of
    lo, hi = dt_of(start_ms), dt_of(end_ms + 60_000)
    out = {}
    async with pool.acquire() as con:
        async def exists(table, sql):
            if await con.fetchval("SELECT to_regclass($1)", table) is None:
                return False
            return bool(await con.fetchval(sql, symbol, lo, hi))
        out["trades"] = await exists("candles_1m", """SELECT EXISTS(SELECT 1 FROM candles_1m WHERE symbol=$1
            AND ts>=$2 AND ts<$3 AND buy_volume IS NOT NULL)""")
        out["funding"] = await exists("derivatives_metrics", """SELECT EXISTS(SELECT 1 FROM derivatives_metrics
            WHERE symbol=$1 AND ts>=$2 AND ts<$3)""")
        out["book"] = (await exists("orderbook_snapshots", """SELECT EXISTS(SELECT 1 FROM orderbook_snapshots
            WHERE symbol=$1 AND ts>=$2 AND ts<$3)""") or await exists("market_events", """SELECT EXISTS(SELECT 1
            FROM market_events WHERE symbol=$1 AND event_type='orderbook_snapshot' AND event_ts>=$2 AND event_ts<$3)""")
                       or await exists("orderbook_minute_1m", """SELECT EXISTS(SELECT 1 FROM orderbook_minute_1m
            WHERE symbol=$1 AND ts>=$2 AND ts<$3)"""))
        out["footprint"] = await exists("footprint_1m", """SELECT EXISTS(SELECT 1 FROM footprint_1m
            WHERE symbol=$1 AND ts>=$2 AND ts<$3)""")
    return out


def spec_template(seed, node, chain, plan, timeframe=None, entry=None, extra_features=None, name=None,
                  max_holding_bars=1):
    """Registry chain -> StrategySpec document (validated later by Math)."""
    methods = [s["method"] for s in chain]
    features = extra_features or [{"id": "f0", "chain": chain}]
    for f in features:
        methods += [s["method"] for s in f.get("chain") or [] if s["method"] not in methods]
    requires, peer_input = chain_requires(methods)
    needs_peer = node == "cross_market" or peer_input or any(m.startswith("cross.") for m in methods)
    raw = {"name": name or f"orc.{node}.{sha([seed, node, chain])[:10]}",
           "source": {"kind": "strategy-spec-v1",
                      "ref": f"orchestrator:{seed[:12]}:{node}:{'>'.join(methods)}"[:200]},
           "data": {"timeframe": timeframe or plan["timeframes"][0], "symbols": list(plan["symbols"]),
                    "peer_symbol": plan["peer_symbol"] if needs_peer else None,
                    "requires": requires},
           "features": features,
           "entry": entry or {"mode": "linear_forecast", "side": "both",
                              "forecast": {"feature": features[0]["id"], "min_edge_bps": 0}},
           "exit": {"max_holding_bars": max_holding_bars}, "horizon_bars": max_holding_bars,
           "search": ([{"path": "entry.forecast.min_edge_bps", "values": [0, 2, 5]}]
                      if (entry or {}).get("mode", "linear_forecast") == "linear_forecast" else [])}
    if plan.get("cost_model"):
        raw["cost_model"] = plan["cost_model"]
    return raw


def math_spec(ctx, raw):
    """Normalize through Math's StrategySpec route; (result, None) or (None, refusal code)."""
    try:
        return ctx.math.strategy_spec({"schema": "math.strategy.spec.request.v1", "spec": raw}), None
    except ValueError as exc:
        return None, str(exc)[:200]


def chain_lookbacks(ctx, chain):
    """(bounded?, total lookback) of a chain from the Math registry."""
    from math_research_methods import default_registry
    reg = default_registry()
    total, bounded = 0, True
    for s in chain:
        spec = reg.get(s["method"])
        lb = spec.lookback_bars(spec.resolve(s.get("params") or {}))
        if lb is None:
            bounded = False
        else:
            total += lb + spec.lag_bars
    return bounded, total


def formal_property(chain, lookbacks):
    """A Lean lemma for a short chain of bounded rolling transforms: the chain's
    value at bar i reads only bars <= i (composition of window-local maps).
    None when a step reads the whole prefix or the chain is longer than 2."""
    if not lookbacks or len(chain) > 2 or any(w is None or w < 1 for w in lookbacks):
        return None
    tag = sha(chain)[:10]
    name = f"OrcChainCausal_{tag}"
    if len(lookbacks) == 1:
        w = lookbacks[0]
        body = (f"theorem {name} (f : List Int → Int) (x y : Nat → Int) (i : Nat) (hi : {w} ≤ i + 1)\n"
                f"    (h : ∀ j, j ≤ i → x j = y j) : rolling f x {w} i = rolling f y {w} i :=\n"
                f"  rolling_prefix_only f x y {w} i hi h\n")
    else:
        w1, w2 = lookbacks
        body = (f"theorem {name} (f g : List Int → Int) (x y : Nat → Int) (i : Nat) (hi : {w1} + {w2} ≤ i + 2)\n"
                f"    (h : ∀ j, j ≤ i → x j = y j) :\n"
                f"    rolling g (fun k => rolling f x {w1} k) {w2} i = rolling g (fun k => rolling f y {w1} k) {w2} i := by\n"
                f"  apply rolling_window_only g _ _ {w2} i (by omega)\n"
                f"  intro j hj1 hj2\n"
                f"  exact rolling_prefix_only f x y {w1} j (by omega) (fun m hm => h m (by omega))\n")
    source = ("import TradeLean.Transforms\nopen TradeLean.Transforms\n\n"
              f"/-- Causality of the orchestrator chain {' > '.join(s['method'] for s in chain)}. -/\n" + body)
    return {"name": name, "claim": "causality: the chain value at bar i depends only on bars <= i",
            "lookbacks": list(lookbacks), "source": source}


async def _insert_proposal(ctx, pid, node, source, chain, spec, refusal, rationale=None, formal=None):
    status = "REFUSED" if spec is None else "PROPOSED"

    async def fn(con):
        await con.execute("""INSERT INTO research_orchestrator_proposals(proposal_id,orchestration_id,node,source,
            chain,spec,spec_sha256,lineage_sha256,formal_property,rationale,status,refusal)
            VALUES($1,$2,$3,$4,$5::jsonb,$6::jsonb,$7,$8,$9::jsonb,$10,$11,$12) ON CONFLICT DO NOTHING""",
            pid, ctx.oid, node, source, _dumps(chain), _dumps(spec["spec"]) if spec else None,
            spec["spec_sha256"] if spec else None, spec["lineage_sha256"] if spec else None,
            _dumps(formal) if formal else None, (rationale or None) and str(rationale)[:2000], status, refusal)
    await ctx.write(fn)
    if spec is not None:
        # Every proposal counts as a trial of its lineage (DSR of later experiments).
        from .research_experiments import record_external_attempts
        await ctx.check_owner()
        await record_external_attempts(
            ctx.pool, spec["lineage_sha256"],
            [{"kind": "llm_proposal" if source == "llm" else "planner_proposal",
              "params": {"orchestration": ctx.oid[:16], "node": node, "spec_sha256": spec["spec_sha256"]},
              "status": "PROPOSED"}],
            source="orchestrator", idempotency_key=stable_uuid(pid, "attempt"))


def rank_key(seed, node, chain):
    return sha([seed, node, "rank", chain])


async def propose_node(ctx, state, node):
    """One specialization node: typed chains of its family -> StrategySpecs."""
    if node=='market_adapter':
        from .market_hypothesis_adapter import propose
        return await propose(ctx,state)
    plan = ctx.plan
    sources = NODE_SOURCES.get(node, BAR_SOURCES)
    if node == "cross_market" and not plan["peer_symbol"]:
        return {"node": node, "proposed": [], "skipped": "NO_PEER_SYMBOL"}
    fams = NODE_FAMILIES[node]
    req = {"schema": "math.methods.chains.v1", "sources": sources, "max_depth": plan["max_depth"],
           "budget": 2000 if fams is None else 500}
    if fams is not None:
        req["families"] = fams
    out = await asyncio.to_thread(ctx.math.research_method_chains, req)
    chains = [c for c in out["chains"]]
    if node == "composition":
        from math_research_methods import default_registry
        reg = default_registry()

        def roots(c):
            return {reg._specs[m].family.split(":")[0] for m in c}
        chains = [c for c in chains if len(c) > 1 and len(roots(c)) > 1 and
                  not any(m.startswith(("cross.", "micro.")) for m in c)]
    chains = sorted(chains, key=lambda c: rank_key(ctx.seed, node, c))[:plan["chains_per_node"]]
    ids = []
    for names in chains:
        chain = [{"method": m, "params": {}} for m in names]
        raw = spec_template(ctx.seed, node, chain, plan)
        spec, refusal = math_spec(ctx, raw)
        if spec is not None:
            chain = spec["spec"]["features"][0]["chain"]
        pid = stable_id(ctx.oid, node, "propose", sha(names))
        formal = None
        if spec is not None:
            from math_research_methods import default_registry
            reg = default_registry()
            lbs = []
            for s in chain:
                m = reg.get(s["method"])
                lb = m.lookback_bars(m.resolve(s["params"]))
                lbs.append(None if lb is None else lb + m.lag_bars)
            formal = formal_property(chain, lbs)
        await _insert_proposal(ctx, pid, node, "node", chain, spec, refusal, formal=formal)
        ids.append(pid)
    ctx.crash(f"propose:{node}")
    return {"node": node, "proposed": ids, "chains_available": out["count"]}


# ------------------------------------------------------------------ steps

async def step_resolve_window(ctx, state):
    plan = ctx.plan
    start, end = plan["start_ms"], plan["end_ms"]
    if start is None or end is None:
        from .research_campaigns import history_bounds
        bounds = await history_bounds(ctx.pool, plan["symbols"] + ([plan["peer_symbol"]] if plan["peer_symbol"] else []))
        if bounds is None:
            return "fail", "NO_HISTORY: no common stored 1m history", state
        start = start if start is not None else bounds[0]
        end = end if end is not None else bounds[1]
    big = max(TIMEFRAME_MS[tf] for tf in plan["timeframes"])
    start = -(-start // big) * big
    end = (end + 60_000) // big * big - 60_000
    if end <= start:
        return "fail", "BAD_WINDOW: empty window", state
    from .research_campaigns import MAX_BARS, MAX_FOLD_BARS
    hf = float(plan["protocol"].get("holdout_fraction", 0.2))
    for tf in plan["timeframes"]:
        bars = (end + 60_000 - start) // TIMEFRAME_MS[tf]
        if bars > MAX_BARS or bars * (1 - hf) / (plan["folds"] + 1) > MAX_FOLD_BARS:
            return "fail", f"BAD_WINDOW: {tf} {bars} bars exceeds campaign bounds", state
    # The screen sees only chunk 0 of the development window: the training-only
    # part of every walk-forward fold, never tested out of sample.
    tf0 = TIMEFRAME_MS[plan["timeframes"][0]]
    span = end + 60_000 - start
    dev_end = start + int(span * (1 - hf))
    first_test = start + (dev_end - start) // (plan["folds"] + 1)
    screen_end = first_test // tf0 * tf0 - tf0 - 60_000     # one bar of slack before the first test chunk
    max_bars = int(plan["screen"].get("max_bars", SCREEN_MAX_BARS))
    screen_minutes = min(max_bars * tf0 // 60_000, SCREEN_MAX_MINUTES)
    screen_start = max(start, screen_end + 60_000 - screen_minutes * 60_000)
    state = dict(state, window={"start_ms": start, "end_ms": end, "holdout_fraction": hf,
                                "screen": {"start_ms": screen_start, "end_ms": screen_end,
                                           "first_test_ms": first_test}})
    return "done", None, state


async def step_propose(ctx, state):
    outs = []
    for node in ctx.plan["nodes"]:
        outs.append(await propose_node(ctx, state, node))
    return "done", None, merge_proposals(state, outs)


def merge_proposals(state, outs):
    by_node = {o["node"]: {k: v for k, v in o.items() if k != "node"} for o in outs}
    return dict(state, nodes={n: by_node[n] for n in sorted(by_node)},
                proposed=sorted({p for o in outs for p in o["proposed"]}))


async def registry_brief():
    from math_research_methods import default_registry
    reg = default_registry()
    out = []
    for name in reg.names():
        if reg.status(name) != "QUALIFIED":
            continue
        s = reg._specs[name]
        out.append({"name": name, "family": s.family,
                    "inputs": "+".join("/".join(p.types) for p in s.inputs),
                    "output": f"{s.output.type}/{s.output.unit}"})
    return out


async def prior_planner_views(pool, limit=10):
    """Development-only summaries of recent experiments (no holdout numbers)."""
    from .research_experiments import list_experiments
    out = []
    for e in await list_experiments(pool, limit):
        out.append({"name": e["name"], "verdict": e["verdict"], "holdout_state": e["holdout_state"],
                    "oos_net_pnl": e["oos"].get("net_pnl"), "oos_sharpe_annual": e["oos"].get("sharpe_annual"),
                    "deflated_sharpe_ratio": e["deflated_sharpe_ratio"], "spa_p_value": e["spa_p_value"]})
    return out


async def build_proposal_prompt(ctx):
    from .research_llm import proposal_prompt
    return proposal_prompt(ctx.plan, await registry_brief(), await prior_planner_views(ctx.pool))


async def llm_call(ctx, node, purpose, prompt, schema):
    """At-most-once, cached Claude call keyed by ``stable_id(oid, node, purpose, sha(prompt))``."""
    from .research_llm import assert_no_holdout, configured, model
    assert_no_holdout(prompt)
    call_id = stable_id(ctx.oid, node, purpose, hashlib.sha256(prompt.encode()).hexdigest())
    row = await ctx.pool.fetchrow("SELECT * FROM research_llm_calls WHERE call_id=$1", call_id)
    if row is not None:
        if row["status"] == "DONE":
            return {"call_id": call_id, "cached": True, **(_json(row["response"]) or {})}
        if row["status"] == "STARTED" and row["owner_attempt"] != ctx.owner:
            async def abandon(con):
                await con.execute("""UPDATE research_llm_calls SET status='ABANDONED',error='owner crashed during the call',
                    completed_at=now() WHERE call_id=$1 AND status='STARTED'""", call_id)
            await ctx.write(abandon)
            return {"call_id": call_id, "error": "LLM_CALL_ABANDONED"}
        return {"call_id": call_id, "error": row["error"] or row["status"]}
    used = await ctx.pool.fetchval("""SELECT count(*) FROM research_llm_calls WHERE orchestration_id=$1
        AND status<>'SKIPPED'""", ctx.oid)
    skip = None
    if used >= ctx.plan["budget"]["max_llm_calls"]:
        skip = "LLM_BUDGET_EXHAUSTED"
    elif not configured():
        skip = "NO_API_KEY"
    psha = hashlib.sha256(prompt.encode()).hexdigest()

    async def insert(con, status, error=None):
        await con.execute("""INSERT INTO research_llm_calls(call_id,orchestration_id,node,purpose,prompt,prompt_sha256,
            model,status,owner_attempt,error,completed_at) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,
            CASE WHEN $8='STARTED' THEN NULL ELSE now() END) ON CONFLICT DO NOTHING""",
            call_id, ctx.oid, node, purpose, prompt, psha, model(), status, ctx.owner, error)
    if skip:
        await ctx.write(lambda con: insert(con, "SKIPPED", skip))
        return {"call_id": call_id, "error": skip}
    await ctx.write(lambda con: insert(con, "STARTED"))
    out = await asyncio.to_thread(ctx.llm, prompt, schema)
    ok = "error" not in out
    response = {k: out[k] for k in ("reply", "text", "model") if k in out}

    async def finish(con):
        await con.execute("""UPDATE research_llm_calls SET status=$2,response=$3::jsonb,error=$4,usage=$5::jsonb,
            model=COALESCE($6,model),completed_at=now() WHERE call_id=$1 AND status='STARTED'""",
            call_id, "DONE" if ok else "FAILED", _dumps(response), None if ok else str(out.get("error"))[:200],
            _dumps(out.get("usage") or {}), out.get("model"))
    await ctx.write(finish)
    return {"call_id": call_id, "cached": False, **(response if ok else {"error": out.get("error")})}


def _llm_spec(ctx, item):
    """LLM hypothesis -> (node, chain of first feature, raw spec) or refusal."""
    s = item.get("spec") or {}
    feats = []
    for f in s.get("features") or []:
        chain = [{"method": st.get("method"), "params": {p["name"]: p["value"] for p in st.get("params") or []
                                                         if type(p) is dict and "name" in p}}
                 for st in f.get("chain") or [] if type(st) is dict]
        feats.append({"id": str(f.get("id")), "chain": chain})
    if not feats or not 1 <= len(feats) <= 4:
        return None, "BAD_FEATURES"
    entry = s.get("entry") or {}
    mode = entry.get("mode")
    if mode == "threshold":
        e = {"mode": "threshold", "side": entry.get("side"), "conditions": entry.get("conditions")}
    else:
        e = {"mode": "linear_forecast", "side": entry.get("side", "both"),
             "forecast": {"feature": feats[0]["id"], "min_edge_bps": 0}}
    hold = (s.get("exit") or {}).get("max_holding_bars", 1)
    node = item.get("node") if item.get("node") in NODES else "composition"
    raw = spec_template(ctx.seed, node, feats[0]["chain"], ctx.plan, entry=e, extra_features=feats,
                        name=f"orc.llm.{sha([ctx.seed, s])[:10]}", max_holding_bars=hold if type(hold) is int else 1)
    return (node, feats[0]["chain"], raw), None


async def step_llm_propose(ctx, state):
    if not ctx.plan["llm"] or ctx.plan["budget"]["max_llm_calls"] < 1:
        return "done", None, dict(state, llm={"status": "DISABLED"})
    from .research_llm import proposal_schema
    prompt = await build_proposal_prompt(ctx)
    out = await llm_call(ctx, "llm", "propose", prompt, proposal_schema(NODES))
    if "error" in out:
        return "done", None, dict(state, llm={"status": out["error"], "call_id": out["call_id"]})
    items = (out.get("reply") or {}).get("hypotheses")
    ids = []
    for k, item in enumerate(items[:4] if type(items) is list else []):
        if type(item) is not dict:
            continue
        parsed, refusal = _llm_spec(ctx, item)
        node = item.get("node") if item.get("node") in NODES else "composition"
        digest = sha(item.get("spec"))
        pid = stable_id(ctx.oid, "llm:" + node, "llm_propose", digest)
        spec, chain = None, None
        if parsed is not None:
            node, chain, raw = parsed
            spec, refusal = math_spec(ctx, raw)
            if spec is not None:
                chain = spec["spec"]["features"][0].get("chain", chain)
        await _insert_proposal(ctx, pid, node, "llm", chain, spec, refusal, rationale=item.get("rationale"))
        ids.append(pid)
    return "done", None, dict(state, llm={"status": "DONE", "call_id": out["call_id"], "proposed": ids})


def static_leakage(plan, spec_doc, lookback):
    reasons = []
    p = plan["protocol"]
    if p.get("embargo_bars") is not None and p["embargo_bars"] < lookback:
        reasons.append(f"LEAKAGE_EMBARGO: embargo {p['embargo_bars']} < feature lookback {lookback} bars")
    if float(p.get("holdout_fraction", 0.2)) < MIN_HOLDOUT_FRACTION:
        reasons.append("LEAKAGE_HOLDOUT: holdout_fraction below %.2f" % MIN_HOLDOUT_FRACTION)
    if spec_doc["horizon_bars"] > spec_doc["exit"]["max_holding_bars"] + 64:
        reasons.append("LEAKAGE_LABEL_HORIZON: labels much longer than holding")
    return reasons


async def screen_history(ctx, state, symbol):
    key = ("history", symbol)
    if key not in ctx.cache:
        w = state["window"]["screen"]
        ctx.cache[key] = await ctx.history(ctx.pool, symbol, w["start_ms"], w["end_ms"])
    return ctx.cache[key]


def pre_review(plan, spec_doc, screen, lookback, window, missing_data=(), *, defer_multifeature=False):
    """Statistical reviewer, before any campaign. Returns (passed, reasons, score, checks).

    ``missing_data``: refusals from :func:`data_refusals` (no stored data of a
    required kind in the window): such a spec is rejected, never tested without
    its data."""
    reasons = list(missing_data) + static_leakage(plan, spec_doc, lookback)
    if window["screen"]["end_ms"] >= window["screen"]["first_test_ms"]:
        reasons.append("LEAKAGE_SCREEN_WINDOW: the screen overlaps an out-of-sample fold")
    checks = {"lookback_bars": lookback, "screen_window": window["screen"]}
    score = None
    if defer_multifeature and len(spec_doc['features'])>1:
        # A univariate screen of momentum cannot score the interaction with a
        # distribution filter. Admit for bounded evaluation only; the existing
        # FULL StrategySpec campaign performs OOS statistics and drop-condition
        # ablations before any candidate/holdout decision.
        checks['screen']='DEFERRED_FULL_STRATEGY_TO_CAMPAIGN'
        checks['evaluation_only']=True
        return not reasons,reasons,None,checks
    if spec_doc["data"]["requires"].get("trades"):
        # The screen has no trade tape (Math's contribution screen reads candles,
        # a peer and books). Admitted unscreened, ranked after screened chains;
        # the campaign ablations decide its contribution.
        checks["screen"] = "SKIPPED_TRADE_TAPE_NOT_IN_SCREEN"
        return not reasons, reasons, None, checks
    if any(spec_doc["data"]["requires"].get(k) for k in ("book", "funding", "footprint")):
        checks["screen"] = "SKIPPED_DATA_NOT_IN_SCREEN"
        return not reasons, reasons, None, checks
    if screen is None:
        reasons.append("SCREEN_UNAVAILABLE")
        return False, reasons, None, checks
    checks["screen"] = {k: screen.get(k) for k in ("status", "bars", "leakage_ic_next", "leakage_suspect", "links",
                                                   "full", "simple_baseline", "leakage_ic_threshold")}
    if screen.get("status") != "OK":
        reasons.append(f"SCREEN_{screen.get('status')}")
        return False, reasons, None, checks
    if screen.get("leakage_suspect"):
        reasons.append(f"LEAKAGE_CANARY: |corr(feature, next return)| = {abs(screen['leakage_ic_next']):.3f}")
    for name, gain in sorted((screen.get("links") or {}).items()):
        if name.startswith("without:") and gain is not None and not gain["return_gain_by_link_bps"] > 0:
            reasons.append(f"NO_INCREMENTAL_CONTRIBUTION:{name}")
    full = (screen.get("full") or {}).get("mean_signed_return_after_cost_bps")
    base = (screen.get("simple_baseline") or {}).get("mean_signed_return_after_cost_bps")
    if full is None:
        reasons.append("SCREEN_NOT_SCORED")
    else:
        score = full - (base or 0.0)
        if base is not None and not full > base:
            reasons.append("NOT_BETTER_THAN_SIMPLE_BASELINE: momentum scores at least as well on the screen")
    return not reasons, reasons, score, checks


async def step_review_pre(ctx, state):
    plan = ctx.plan
    rows = await ctx.pool.fetch("""SELECT * FROM research_orchestrator_proposals WHERE orchestration_id=$1
        ORDER BY spec_sha256 NULLS LAST,proposal_id""", ctx.oid)
    lean_used = sum(1 for r in rows if r["lean"] is not None)
    symbol = plan["symbols"][0]
    for r in rows:
        if r["status"] != "PROPOSED":
            continue
        doc = _json(r["spec"])
        feats = doc["features"]
        chain = feats[0].get("chain")
        feature_bounds=[chain_lookbacks(ctx,f['chain']) for f in feats if f.get('chain')]
        bounded=all(b for b,_ in feature_bounds)
        lookback=max((lb for _,lb in feature_bounds),default=0)
        screen = None
        missing = []
        for sym in doc["data"]["symbols"] or plan["symbols"]:
            key = ("data", sym)
            if key not in ctx.cache:
                w = state["window"]
                ctx.cache[key] = await window_data(ctx.pool, sym, w["start_ms"], w["end_ms"])
            missing += [f"{sym}:{m}" for m in data_refusals(doc["data"]["requires"], ctx.cache[key])]
        extra_data = any(doc["data"]["requires"].get(k) for k in ("trades", "book", "funding", "footprint"))
        adapter=r['node']=='market_adapter' and r['source']=='node'
        if chain and not extra_data and not missing and not adapter:
            req = {"schema": "math.methods.contribution.v1", "history": await screen_history(ctx, state, symbol),
                   "chain": chain, "timeframe": doc["data"]["timeframe"], "folds": 4,
                   "max_bars": max(SCREEN_MIN_BARS, min(4096, int(plan["screen"].get("max_bars", SCREEN_MAX_BARS))))}
            if doc["data"]["peer_symbol"]:
                req["peer_history"] = await screen_history(ctx, state, doc["data"]["peer_symbol"])
            if "leakage_ic" in plan["screen"]:
                req["leakage_ic"] = plan["screen"]["leakage_ic"]
            try:
                screen = await asyncio.to_thread(ctx.math.research_chain_contribution, req)
            except ValueError as exc:
                screen = {"status": "REFUSED:" + str(exc)[:80]}
        passed, reasons, score, checks = pre_review(plan, doc, screen, lookback, state["window"], missing,
                                                  defer_multifeature=adapter)
        lean = None
        formal = _json(r["formal_property"])
        if formal and lean_used < plan["budget"]["max_lean_checks"]:
            lean_used += 1
            lean = await asyncio.to_thread(ctx.lean, formal["name"], formal["source"])
            lean = {"status": lean.get("status"), "name": formal["name"], "reason": lean.get("reason"),
                    "claim": formal["claim"]}
        elif formal:
            lean = {"status": "NOT_CHECKED", "name": formal["name"], "reason": "LEAN_BUDGET", "claim": formal["claim"]}
        review = {"reviewer": "statistical_reviewer", "stage": "pre", "passed": passed, "reasons": reasons,
                  "checks": checks, "score": score}

        refusal = missing[0].split(":")[1] if missing else None   # e.g. NO_BOOK_HISTORY

        async def fn(con, r=r, review=review, lean=lean, passed=passed, score=score, refusal=refusal):
            await con.execute("""UPDATE research_orchestrator_proposals SET status=$2,pre_review=$3::jsonb,
                lean=COALESCE($4::jsonb,lean),score=$5,refusal=COALESCE($6,refusal),updated_at=now()
                WHERE proposal_id=$1 AND status='PROPOSED'""",
                r["proposal_id"], "ADMITTED" if passed else "REJECTED", _dumps(review),
                _dumps(lean) if lean else None, score, refusal)
        await ctx.write(fn)
    # Admission by score within the hypothesis budget (deterministic tie-break).
    admitted = await ctx.pool.fetch("""SELECT proposal_id,score FROM research_orchestrator_proposals
        WHERE orchestration_id=$1 AND status='ADMITTED' ORDER BY score DESC NULLS LAST,spec_sha256""", ctx.oid)
    extra = [r["proposal_id"] for r in admitted[plan["budget"]["max_hypotheses"]:]]
    if extra:
        async def demote(con):
            await con.execute("""UPDATE research_orchestrator_proposals SET status='NOT_SELECTED',
                refusal='BUDGET_MAX_HYPOTHESES',updated_at=now() WHERE proposal_id=ANY($1::text[])""", extra)
        await ctx.write(demote)
    ctx.crash("review_pre")
    counts = await proposal_counts(ctx.pool, ctx.oid)
    return "done", None, dict(state, review_pre=counts)


async def proposal_counts(pool, oid):
    return {r["status"]: r["n"] for r in await pool.fetch("""SELECT status,count(*) AS n FROM
        research_orchestrator_proposals WHERE orchestration_id=$1 GROUP BY status ORDER BY status""", oid)}


async def step_estimate(ctx, state):
    plan = ctx.plan
    cpu = await measured_cpu_per_eval(ctx.pool)
    cores = plan["cores"] or default_cores()
    admitted = await ctx.pool.fetch("""SELECT proposal_id FROM research_orchestrator_proposals
        WHERE orchestration_id=$1 AND status='ADMITTED' ORDER BY score DESC NULLS LAST,spec_sha256""", ctx.oid)
    n = len(admitted)
    per_hyp_high = len(plan["symbols"]) * len(plan["timeframes"]) * plan["folds"] * cpu[1]
    fit = int(plan["budget"]["cpu_seconds"] // per_hyp_high) if per_hyp_high > 0 else n
    truncated = []
    if fit < n:
        truncated = [r["proposal_id"] for r in admitted[fit:]]

        async def demote(con):
            await con.execute("""UPDATE research_orchestrator_proposals SET status='NOT_SELECTED',
                refusal='BUDGET_CPU_SECONDS',updated_at=now() WHERE proposal_id=ANY($1::text[])""", truncated)
        await ctx.write(demote)
        n = fit
    est = plan_estimate(n, len(plan["symbols"]), len(plan["timeframes"]), plan["folds"], cpu, cores)
    est["budget"] = plan["budget"]
    est["truncated_by_cpu_budget"] = len(truncated)
    est["proposals"] = await proposal_counts(ctx.pool, ctx.oid)
    est["window"] = state["window"]

    async def fn(con):
        await con.execute("UPDATE research_orchestrations SET estimate=$2::jsonb,updated_at=now() WHERE orchestration_id=$1",
                          ctx.oid, _dumps(est))
    await ctx.write(fn)
    if n == 0:
        return "done", None, dict(state, estimate=est, nothing_admitted=True)
    return "done", None, dict(state, estimate=est)


async def approval(pool, oid, action, target="*"):
    row = await pool.fetchrow("""SELECT * FROM research_orchestrator_approvals WHERE orchestration_id=$1
        AND action=$2 AND target=$3""", oid, action, target)
    return dict(row) if row else None


async def step_await_submit(ctx, state):
    # The operator sees the estimate (even an empty one) before anything is submitted.
    if await approval(ctx.pool, ctx.oid, "submit") is None:
        if not ctx.plan.get('auto_submit'):
            return "wait", "AWAITING_SUBMIT_APPROVAL", state
        async def authorize(con):
            row=await con.fetchrow('SELECT estimate,created_by FROM research_orchestrations WHERE orchestration_id=$1',ctx.oid)
            if row['estimate'] is None:
                raise OrchestratorRefused('NO_ESTIMATE')
            payload={'authorization':'operator_requested_market_pilot','adapter_version':ctx.plan['adapter_version'],
                     'budget':ctx.plan['budget'],'estimate_sha256':sha(_json(row['estimate']))}
            await con.execute("""INSERT INTO research_orchestrator_approvals(orchestration_id,action,target,
                approved_by,payload) VALUES($1,'submit','*',$2,$3::jsonb) ON CONFLICT DO NOTHING""",
                ctx.oid,(row['created_by']+':adapter-policy')[:64],_dumps(payload))
        await ctx.write(authorize)
    return "done", None, state


async def step_submit(ctx, state):
    from .research_campaigns import create_campaign
    plan = ctx.plan
    rows = await ctx.pool.fetch("""SELECT * FROM research_orchestrator_proposals WHERE orchestration_id=$1
        AND status IN ('ADMITTED','CAMPAIGN') ORDER BY proposal_id""", ctx.oid)
    w = state["window"]
    for r in rows:
        if r["status"] == "CAMPAIGN":
            continue
        cid = stable_uuid(ctx.oid, r["proposal_id"], "campaign")
        payload = {"name": f"orc {r['node']} {r['proposal_id'][:8]}", "spec": _json(r["spec"]),
                   "symbols": plan["symbols"], "timeframes": plan["timeframes"], "start_ms": w["start_ms"],
                   "end_ms": w["end_ms"], "protocol": dict(plan["protocol"], folds=plan["folds"])}
        await ctx.check_owner()
        try:
            await create_campaign(ctx.pool, payload, f"orchestrator:{ctx.oid[:12]}", campaign_id=cid)
            status, refusal, cid_set = "CAMPAIGN", None, cid
        except ExperimentRefused as exc:
            status, refusal, cid_set = "REJECTED", f"CAMPAIGN_REFUSED:{exc.code}", None

        async def fn(con, r=r, status=status, refusal=refusal, cid_set=cid_set):
            await con.execute("""UPDATE research_orchestrator_proposals SET status=$2,refusal=COALESCE($3,refusal),
                campaign_id=$4,updated_at=now() WHERE proposal_id=$1 AND status='ADMITTED'""",
                r["proposal_id"], status, refusal, cid_set)
        await ctx.write(fn)
        ctx.crash("submit:one")
    return "done", None, dict(state, submitted=True)


async def step_await_campaigns(ctx, state):
    rows = await ctx.pool.fetch("""SELECT c.status FROM research_orchestrator_proposals p
        JOIN research_campaigns c USING(campaign_id) WHERE p.orchestration_id=$1""", ctx.oid)
    pending = sum(1 for r in rows if r["status"] in ("PLANNED", "RUNNING"))
    if pending:
        return "wait", "CAMPAIGNS_RUNNING", dict(state, campaigns={"total": len(rows), "pending": pending})
    return "done", None, dict(state, campaigns={"total": len(rows), "pending": 0})


async def step_review_post(ctx, state):
    rows = await ctx.pool.fetch("""SELECT * FROM research_orchestrator_proposals WHERE orchestration_id=$1
        AND status='CAMPAIGN' ORDER BY proposal_id""", ctx.oid)
    for r in rows:
        report = await campaign_report(ctx.pool, r["campaign_id"])
        post = {"statistical": report["reviews"]["statistical"], "execution": report["reviews"]["execution"],
                "contribution": report["contribution"]}

        async def fn(con, r=r, post=post, verdict=report["verdict"]):
            await con.execute("""UPDATE research_orchestrator_proposals SET status='REVIEWED',post_review=$2::jsonb,
                verdict=$3,updated_at=now() WHERE proposal_id=$1 AND status='CAMPAIGN'""",
                r["proposal_id"], _dumps(post), verdict)
        await ctx.write(fn)
    ctx.crash("review_post")
    verdicts = {r["verdict"]: r["n"] for r in await ctx.pool.fetch("""SELECT verdict,count(*) AS n FROM
        research_orchestrator_proposals WHERE orchestration_id=$1 AND status='REVIEWED' GROUP BY verdict
        ORDER BY verdict""", ctx.oid)}
    return "done", None, dict(state, verdicts=verdicts)


async def step_explain(ctx, state):
    if not ctx.plan["llm"]:
        return "done", None, dict(state, explanation={"status": "DISABLED"})
    rows = await ctx.pool.fetch("""SELECT proposal_id,campaign_id FROM research_orchestrator_proposals
        WHERE orchestration_id=$1 AND status='REVIEWED' ORDER BY proposal_id""", ctx.oid)
    if not rows:
        return "done", None, dict(state, explanation={"status": "NOTHING_TO_EXPLAIN"})
    from .research_llm import explanation_prompt
    reports = []
    for r in rows:
        rep = await campaign_report(ctx.pool, r["campaign_id"])
        reports.append({"hypothesis": rep["hypothesis"].get("chain_label"), "verdict": rep["verdict"],
                        "full": rep["contribution"]["full"], "layers": rep["contribution"]["layers"],
                        "baselines": rep["contribution"]["baselines"],
                        "reasons": rep["reviews"]["statistical"]["reasons"] + rep["reviews"]["execution"]["reasons"]})
    out = await llm_call(ctx, "explain", "explain", explanation_prompt(reports), None)
    return "done", None, dict(state, explanation={"status": out.get("error", "DONE"), "call_id": out["call_id"],
                                                  "text": out.get("text")})


async def step_experiments(ctx, state):
    from .research_experiments import MAX_WINDOW_MINUTES, create_experiment
    plan = ctx.plan
    rows = await ctx.pool.fetch("""SELECT * FROM research_orchestrator_proposals WHERE orchestration_id=$1
        AND status='REVIEWED' AND verdict='CANDIDATE_FOR_HOLDOUT' ORDER BY proposal_id""", ctx.oid)
    w = state["window"]
    for r in rows:
        if r["experiment_id"]:
            continue
        doc = _json(r["spec"])
        spec, refusal = math_spec(ctx, doc)
        tf = doc["data"]["timeframe"]
        step = TIMEFRAME_MS[tf]
        end = (w["end_ms"] + 60_000) // step * step - step
        start = max(w["start_ms"], end - (MAX_WINDOW_MINUTES - 1) * 60_000 + step)
        start = -(-start // step) * step
        await ctx.check_owner()
        try:
            row, _ = await create_experiment(ctx.pool, spec, symbols=plan["symbols"],
                                             peer=doc["data"]["peer_symbol"], start_ms=start, end_ms=end,
                                             protocol=dict(plan["protocol"], folds=plan["folds"]), source="campaign")
            eid, verdict = row["experiment_id"], None
        except ExperimentRefused as exc:
            eid, verdict = None, f"EXPERIMENT_REFUSED:{exc.code}"

        async def fn(con, r=r, eid=eid, verdict=verdict):
            await con.execute("""UPDATE research_orchestrator_proposals SET experiment_id=$2,
                verdict=COALESCE($3,verdict),updated_at=now() WHERE proposal_id=$1 AND experiment_id IS NULL""",
                r["proposal_id"], eid, verdict)
        await ctx.write(fn)
    return "done", None, state


async def step_await_experiments(ctx, state):
    rows = await ctx.pool.fetch("""SELECT e.status FROM research_orchestrator_proposals p
        JOIN research_experiments e USING(experiment_id) WHERE p.orchestration_id=$1""", ctx.oid)
    pending = sum(1 for r in rows if r["status"] in ("QUEUED", "RUNNING"))
    if pending:
        return "wait", "EXPERIMENTS_RUNNING", dict(state, experiments={"total": len(rows), "pending": pending})
    return "done", None, dict(state, experiments={"total": len(rows), "pending": 0})


async def step_decisions(ctx, state):
    """Operator decisions: reveal (recorded, idempotent), then forward start (idempotent)."""
    from . import strategy_forward as sf
    from .research_experiments import reveal_holdout
    rows = await ctx.pool.fetch("""SELECT p.proposal_id,p.experiment_id,e.status,e.dev_verdict,e.verdict,
        e.holdout_state,e.contaminated,e.spec_sha256 FROM research_orchestrator_proposals p
        JOIN research_experiments e USING(experiment_id) WHERE p.orchestration_id=$1 ORDER BY p.proposal_id""", ctx.oid)
    pending, outcome = 0, {}
    actor = f"orchestrator:{ctx.oid[:12]}"
    for r in rows:
        eid = r["experiment_id"]
        if r["status"] != "DONE" or r["dev_verdict"] != "OOS_RESEARCH_CANDIDATE":
            outcome[eid] = "DEV_NOT_CANDIDATE"
            continue
        verdict = r["verdict"]
        if r["holdout_state"] == "SEALED":
            appr = await approval(ctx.pool, ctx.oid, "reveal", eid)
            if appr is None:
                pending += 1
                outcome[eid] = "AWAITING_REVEAL_APPROVAL"
                continue
            await ctx.check_owner()
            revealed = await reveal_holdout(ctx.pool, eid, appr["approved_by"],
                                            (_json(appr["payload"]) or {}).get("reason") or "orchestrator approval")
            verdict = revealed["final_verdict"]
            ctx.crash("decisions:reveal")
        if verdict != "HOLDOUT_PASSED":
            outcome[eid] = "HOLDOUT_NOT_PASSED"
            continue
        existing = await ctx.pool.fetchval("""SELECT run_id FROM strategy_forward_runs WHERE experiment_id=$1
            AND started_by=$2 LIMIT 1""", eid, actor)
        if existing is not None:
            outcome[eid] = "FORWARD_STARTED"
            continue
        appr = await approval(ctx.pool, ctx.oid, "forward", eid)
        if appr is None:
            pending += 1
            outcome[eid] = "AWAITING_FORWARD_APPROVAL"
            continue
        p = _json(appr["payload"]) or {}
        await ctx.check_owner()
        try:
            await sf.start_run(ctx.pool, eid, p.get("spec_sha256"), p.get("rules"), actor=actor)
            outcome[eid] = "FORWARD_STARTED"
        except sf.ForwardRefused as exc:
            outcome[eid] = f"FORWARD_REFUSED:{exc.code}"
    state = dict(state, decisions=outcome)
    if pending:
        return "wait", "AWAITING_OPERATOR_DECISIONS", state
    return "done", None, state


STEP_FUNCS = {"resolve_window": step_resolve_window, "propose": step_propose, "llm_propose": step_llm_propose,
              "review_pre": step_review_pre, "estimate": step_estimate, "await_submit": step_await_submit,
              "submit": step_submit, "await_campaigns": step_await_campaigns, "review_post": step_review_post,
              "explain": step_explain, "experiments": step_experiments, "await_experiments": step_await_experiments,
              "decisions": step_decisions}


# ------------------------------------------------------------------ reviewers and report

def _median(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def layer_kind(variant):
    if variant.startswith("drop_link:"):
        return "math_link"
    if variant.startswith("replace:") and variant.endswith("->momentum"):
        return "simple_baseline_substitute"
    if variant.startswith(("drop_condition", "drop_token")):
        return "condition"
    return "parent_substitute"


def contribution_table(groups):
    """Per math layer: contribution of the layer to after-cost PnL at matched
    risk (full minus ablation), across (symbol, timeframe) groups."""
    ok = [g for g in groups if not g["summary"].get("error")]
    layers = {}
    for g in ok:
        for a in g["summary"].get("ablations") or []:
            row = layers.setdefault(a["variant"], {"variant": a["variant"], "kind": layer_kind(a["variant"]),
                                                   "groups": 0, "positive_groups": 0, "_rm": [], "_sh": [],
                                                   "_pnl": [], "_reg": {}})
            row["groups"] += 1
            rm = a.get("risk_matched_contribution_annual")
            row["_rm"].append(rm)
            row["_sh"].append(a.get("marginal_sharpe_of_removed_link"))
            row["_pnl"].append(a.get("marginal_net_pnl_of_removed_link"))
            if rm is not None and rm > 0:
                row["positive_groups"] += 1
            for label, v in (a.get("risk_matched_contribution_by_regime") or {}).items():
                row["_reg"].setdefault(label, []).append(v.get("annual"))
    out = []
    for name in sorted(layers):
        r = layers[name]
        rms = [x for x in r.pop("_rm") if x is not None]
        out.append(dict(r | {"risk_matched_contribution_annual_mean": (sum(rms) / len(rms)) if rms else None,
                             "marginal_sharpe_mean": _mean(r.pop("_sh")),
                             "marginal_net_pnl_sum": _sum(r.pop("_pnl")),
                             "by_regime": {k: _mean(v) for k, v in sorted(r.pop("_reg").items())}}))
    base = {}
    for g in ok:
        for name, b in (g["summary"].get("baselines") or {}).items():
            base.setdefault(name, []).append(b.get("risk_matched_excess_annual"))
    baselines = [{"baseline": n, "risk_matched_excess_annual_mean": _mean(v),
                  "positive_groups": sum(1 for x in v if x is not None and x > 0), "groups": len(v)}
                 for n, v in sorted(base.items())]
    full = {"net_pnl": _sum([g["summary"].get("oos", {}).get("net_pnl") for g in ok]),
            "trades": sum(int(g["summary"].get("oos", {}).get("trades") or 0) for g in ok),
            "sharpe_annual_mean": _mean([g["summary"].get("oos", {}).get("sharpe_annual") for g in ok]),
            "groups": len(ok)}
    return {"full": full, "layers": out, "baselines": baselines,
            "definition": "contribution of a layer = full strategy minus the strategy without it (or with the "
                          "simple momentum substitute), both scaled ex post to the spec's target volatility; "
                          "mean per-bar difference, annualized; after costs; same folds"}


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _sum(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) if xs else None


def statistical_review(groups, spec_doc, protocol, lineage_attempts, pre=None, lookback=None):
    """Leakage, dependence, multiple testing, ablation contribution."""
    reasons, checks = [], {}
    ok = [g for g in groups if not g["summary"].get("error")]
    if not ok:
        return {"reviewer": "statistical_reviewer", "passed": False, "reasons": ["NO_EVALUATED_GROUPS"],
                "checks": {}}
    # Leakage: protocol overrides and the pre-campaign canary.
    if protocol.get("embargo_bars") is not None and lookback is not None and protocol["embargo_bars"] < lookback:
        reasons.append("LEAKAGE_EMBARGO")
    if float(protocol.get("holdout_fraction", 0.2)) < MIN_HOLDOUT_FRACTION:
        reasons.append("LEAKAGE_HOLDOUT")
    if pre and any(str(x).startswith("LEAKAGE") for x in pre.get("reasons") or []):
        reasons.append("LEAKAGE_PRE_REVIEW")
    # Protocol verdicts and dependence: timeframes of one symbol are not independent evidence.
    cands = [g for g in ok if g["verdict"] == "OOS_RESEARCH_CANDIDATE"]
    symbols = {g["symbol"] for g in ok}
    cand_symbols = {g["symbol"] for g in cands}
    checks["groups"] = len(ok)
    checks["candidate_groups"] = len(cands)
    checks["independent_symbols"] = len(symbols)
    checks["candidate_symbols"] = len(cand_symbols)
    if len(cands) * 2 < len(ok):
        reasons.append("PROTOCOL_MAJORITY_NOT_CANDIDATE")
    if len(cand_symbols) * 2 < len(symbols):
        reasons.append("DEPENDENCE_FEW_INDEPENDENT_SYMBOLS")
    # Multiple testing: DSR (trials include every recorded attempt of the lineage) and SPA.
    dsr = _median([(g["summary"].get("dsr") or {}).get("deflated_sharpe_ratio") for g in ok])
    spa = _median([(g["summary"].get("spa") or {}).get("spa_p_value") for g in ok])
    checks.update(dsr_median=dsr, spa_p_median=spa, lineage_attempts=lineage_attempts,
                  trials_for_dsr=_median([(g["summary"].get("attempts") or {}).get("trials_for_dsr") for g in ok]))
    if dsr is None or dsr < DSR_THRESHOLD:
        reasons.append("DSR_BELOW_THRESHOLD")
    if spa is None or spa > SPA_ALPHA:
        reasons.append("SPA_NOT_SIGNIFICANT")
    # Ablations: every added layer must improve the simpler strategy.
    table = contribution_table(groups)
    if not table["layers"]:
        reasons.append("ABLATIONS_MISSING")
    for layer in table["layers"]:
        mean_c = layer["risk_matched_contribution_annual_mean"]
        weak = mean_c is None or mean_c <= 0 or layer["positive_groups"] * 2 < layer["groups"]
        if not weak:
            continue
        if layer["kind"] == "simple_baseline_substitute":
            reasons.append(f"NOT_BETTER_THAN_SIMPLE:{layer['variant']}")
        else:
            reasons.append(f"NO_CONTRIBUTION:{layer['variant']}")
    return {"reviewer": "statistical_reviewer", "passed": not reasons, "reasons": reasons, "checks": checks}


def execution_review(groups, spec_doc):
    """Costs, risk, liquidity, capital; flags results resting on bounded assumptions."""
    reasons, flags, per = [], [], []
    ok = [g for g in groups if not g["summary"].get("error")]
    cost = spec_doc["cost_model"]
    sizing = spec_doc["sizing"]
    if sizing["max_leverage"] > MAX_LEVERAGE_HARD:
        reasons.append(f"LEVERAGE_ABOVE_{MAX_LEVERAGE_HARD:g}")
    for g in ok:
        s = g["summary"]
        oos = s.get("oos") or {}
        ex = s.get("execution_assumptions") or {}
        fills = int(ex.get("fills") or 0)
        costs = sum(float(oos.get(k) or 0.0) for k in ("fees", "spread_cost", "slippage_cost")) + \
            abs(float(oos.get("funding") or 0.0))
        net = float(oos.get("net_pnl") or 0.0)
        row = {"symbol": g["symbol"], "timeframe": g["timeframe"], "fills": fills, "costs": costs, "net_pnl": net,
               "spread_assumed_share": (ex.get("spread_assumed", 0) / fills) if fills else None,
               "slippage_assumed_share": (ex.get("slippage_assumed", 0) / fills) if fills else None,
               "max_drawdown": oos.get("max_drawdown"), "trades": oos.get("trades")}
        per.append(row)
    if ok:
        spread = _median([r["spread_assumed_share"] for r in per])
        slip = _median([r["slippage_assumed_share"] for r in per])
        if spread is not None and spread >= ASSUMED_SHARE_FLAG:
            flags.append("RELIES_ON_BOUNDED_SPREAD_ASSUMPTION")
        if slip is not None and slip >= ASSUMED_SHARE_FLAG:
            flags.append("RELIES_ON_BOUNDED_SLIPPAGE_ASSUMPTION")
        if cost.get("max_book_participation") is None and (spread or 0) >= ASSUMED_SHARE_FLAG:
            flags.append("LIQUIDITY_UNMODELLED")
        if cost.get("funding") != "data" and cost.get("perpetual"):
            flags.append("FUNDING_NOT_FROM_DATA")
        total_net = sum(r["net_pnl"] for r in per)
        total_cost = sum(r["costs"] for r in per)
        if total_net > 0 and total_net <= total_cost:
            reasons.append("THIN_EDGE: doubling costs removes the after-cost profit")
        dd = max((r["max_drawdown"] or 0.0) for r in per)
        if dd > MAX_DRAWDOWN_HARD:
            reasons.append(f"DRAWDOWN_ABOVE_{MAX_DRAWDOWN_HARD:g}")
    return {"reviewer": "execution_reviewer", "passed": not reasons, "reasons": reasons, "flags": flags,
            "groups": per, "cost_model": cost.get("id"), "capital": sizing["capital"],
            "max_leverage": sizing["max_leverage"]}


def hypothesis_verdict(campaign_status, stat, exe):
    if campaign_status != "DONE":
        return f"CAMPAIGN_{campaign_status}"
    if not stat["passed"]:
        rs = stat["reasons"]
        if any(r.startswith("LEAKAGE") for r in rs):
            return "REJECTED_LEAKAGE"
        if any(r.startswith("NO_CONTRIBUTION") for r in rs):
            return "REJECTED_NO_CONTRIBUTION"
        if any(r.startswith("NOT_BETTER_THAN_SIMPLE") for r in rs):
            return "REJECTED_NOT_BETTER_THAN_SIMPLE"
        return "REJECTED_STATISTICS"
    if not exe["passed"]:
        return "REJECTED_EXECUTION"
    return "CANDIDATE_FOR_HOLDOUT"


async def campaign_report(pool, campaign_id):
    """Read-only per-hypothesis report: measured contribution of each math
    layer to after-cost PnL at matched risk, baselines, regimes, DSR/SPA,
    reviews and the verdict. Campaign folds never reveal the holdout."""
    from .research_campaigns import get_campaign
    from .research_experiments import prior_attempts
    camp = await get_campaign(pool, campaign_id)
    if camp is None:
        return None
    crow = await pool.fetchrow("SELECT spec,lineage_sha256 FROM research_campaigns WHERE campaign_id=$1", campaign_id)
    spec_doc = _json(crow["spec"])
    groups = [{"symbol": g["symbol"], "timeframe": g["timeframe"], "verdict": g["verdict"],
               "summary": _json(g["summary"]) or {}}
              for g in await pool.fetch("""SELECT symbol,timeframe,verdict,summary FROM research_campaign_groups
                  WHERE campaign_id=$1 ORDER BY symbol,timeframe""", campaign_id)]
    async with pool.acquire() as con:
        attempts = await prior_attempts(con, crow["lineage_sha256"])
    prop = None
    if await pool.fetchval("SELECT to_regclass('research_orchestrator_proposals')") is not None:
        prop = await pool.fetchrow("SELECT * FROM research_orchestrator_proposals WHERE campaign_id=$1", campaign_id)
    pre = _json(prop["pre_review"]) if prop else None
    lookback = ((pre or {}).get("checks") or {}).get("lookback_bars")
    stat = statistical_review(groups, spec_doc, camp["protocol"] or {}, attempts, pre, lookback)
    exe = execution_review(groups, spec_doc)
    feats = spec_doc["features"]
    label = " | ".join(">".join(s["method"] for s in f["chain"]) if "chain" in f else f["method"] for f in feats)
    regimes = (camp.get("summary") or {}).get("regimes") or {}
    group_rows = [{"symbol": g["symbol"], "timeframe": g["timeframe"], "verdict": g["verdict"],
                   "oos": {k: (g["summary"].get("oos") or {}).get(k) for k in
                           ("net_pnl", "gross_pnl", "fees", "spread_cost", "slippage_cost", "funding", "trades",
                            "sharpe_annual", "max_drawdown", "profitable_folds", "folds")},
                   "deflated_sharpe_ratio": (g["summary"].get("dsr") or {}).get("deflated_sharpe_ratio"),
                   "spa_p_value": (g["summary"].get("spa") or {}).get("spa_p_value"),
                   "trials_for_dsr": (g["summary"].get("attempts") or {}).get("trials_for_dsr"),
                   "regimes": g["summary"].get("regimes"), "error": g["summary"].get("error")} for g in groups]
    post = _json(prop["post_review"]) if prop else None
    out = {"schema": "grid.research.campaign.report.v1", "campaign_id": str(campaign_id), "status": camp["status"],
           "hypothesis": {"name": spec_doc["name"], "chain_label": label, "spec_sha256": None,
                          "lineage_sha256": crow["lineage_sha256"],
                          "proposal_id": prop["proposal_id"] if prop else None,
                          "orchestration_id": prop["orchestration_id"] if prop else None,
                          "node": prop["node"] if prop else None, "source": prop["source"] if prop else None,
                          "lean": _json(prop["lean"]) if prop else None},
           "groups": group_rows, "contribution": contribution_table(groups), "per_regime": regimes,
           "statistics": {"lineage_attempts": attempts,
                          "dsr_median": stat["checks"].get("dsr_median"),
                          "spa_p_median": stat["checks"].get("spa_p_median")},
           "pre_review": pre, "reviews": {"statistical": stat, "execution": exe},
           "verdict": hypothesis_verdict(camp["status"], stat, exe),
           "explanation": (post or {}).get("explanation"), "compute": (camp.get("summary") or {}).get("compute"),
           "holdout": "SEALED (campaign folds never reveal the final holdout)", **AUTHORITY}
    out["hypothesis"]["spec_sha256"] = prop["spec_sha256"] if prop else None
    return out


# ------------------------------------------------------------------ ownership and plain engine

async def claim(pool, oid):
    owner = uuid.uuid4()
    got = await pool.fetchval(f"""UPDATE research_orchestrations SET owner_attempt=$2,owner_until=now()+interval '{LEASE}',
        updated_at=now() WHERE orchestration_id=$1 AND (owner_attempt IS NULL OR owner_until<now())
        RETURNING orchestration_id""", oid, owner)
    return owner if got else None


async def release(pool, oid, owner):
    await pool.execute("""UPDATE research_orchestrations SET owner_attempt=NULL,owner_until=NULL
        WHERE orchestration_id=$1 AND owner_attempt=$2""", oid, owner)


async def record_progress(ctx, step_index, step, state, status=None, waiting=None, error=None):
    """Fenced: append a checkpoint and move the cursor (plain engine), or only
    mirror progress on the row (LangGraph keeps its own checkpoints)."""
    digest = sha(state)

    async def fn(con):
        if step_index is not None:
            seq = int(await con.fetchval("""SELECT COALESCE(max(seq),0)+1 FROM research_orchestrator_checkpoints
                WHERE orchestration_id=$1""", ctx.oid))
            await con.execute("""INSERT INTO research_orchestrator_checkpoints(orchestration_id,seq,step,owner_attempt,
                state,state_sha256) VALUES($1,$2,$3,$4,$5::jsonb,$6)""", ctx.oid, seq, step, ctx.owner,
                _dumps(state), digest)
        await con.execute(f"""UPDATE research_orchestrations SET state=$2::jsonb,state_sha256=$3,
            cursor=COALESCE($4,cursor),status=COALESCE($5,status),waiting=$6,error=COALESCE($7,error),
            owner_until=now()+interval '{LEASE}',updated_at=now() WHERE orchestration_id=$1""",
            ctx.oid, _dumps(state), digest, step_index, status, waiting, error)
    await ctx.write(fn)


async def run_step(ctx, name, state):
    """One step with its outcome mapped to row status. Returns (kind, reason, state)."""
    kind, reason, state = await STEP_FUNCS[name](ctx, state)
    ctx.crash(name)
    return kind, reason, state


async def run_plain(ctx):
    row = await ctx.pool.fetchrow("SELECT cursor,state FROM research_orchestrations WHERE orchestration_id=$1", ctx.oid)
    cursor, state = int(row["cursor"]), _json(row["state"]) or {}
    while cursor < len(STEPS):
        name = STEPS[cursor]
        kind, reason, state = await run_step(ctx, name, state)
        if kind == "wait":
            await record_progress(ctx, None, name, state, status=WAIT_STATUS.get(reason, "RUNNING"), waiting=reason)
            return {"state": "WAITING", "waiting": reason, "step": name}
        if kind == "fail":
            await record_progress(ctx, None, name, state, status="FAILED", waiting=None, error=reason)
            return {"state": "FAILED", "error": reason, "step": name}
        cursor += 1
        await record_progress(ctx, cursor, name, state, status="RUNNING" if cursor > STEPS.index("submit")
                              else "PLANNING", waiting=None)
    await record_progress(ctx, None, "done", state, status="DONE", waiting=None)
    return {"state": "DONE"}


async def advance(pool, oid, *, deps=None, crash_after=()):
    """Run the orchestration as far as it can go now (until a wait or the end)."""
    row = await pool.fetchrow("SELECT * FROM research_orchestrations WHERE orchestration_id=$1", oid)
    if row is None:
        raise OrchestratorRefused("UNKNOWN_ORCHESTRATION")
    if row["status"] in ("DONE", "FAILED", "CANCELLED") or row["paused"]:
        return {"state": row["status"] if not row["paused"] else "PAUSED"}
    owner = await claim(pool, oid)
    if owner is None:
        return {"state": "BUSY"}
    ctx = Ctx(pool=pool, oid=oid, owner=owner, plan=_json(row["plan"]), engine=row["engine"],
              crash_after=set(crash_after), **(deps or {}))
    try:
        if row["engine"] == "langgraph":
            from .research_orchestrator_graph import run_graph
            out = await run_graph(ctx)
        else:
            out = await run_plain(ctx)
    except SimulatedCrash:
        raise                     # a dead process keeps its lease until it expires
    except StaleOwner:
        return {"state": "STALE_OWNER"}
    except Exception as exc:
        log.exception("research orchestration failed", extra={"event": "research_orchestrator_failed"})
        try:
            await record_progress(ctx, None, "error", _json(row["state"]) or {}, error=str(exc)[:500])
        except StaleOwner:
            pass
        await release(pool, oid, owner)
        return {"state": "ERROR", "error": str(exc)[:200]}
    await release(pool, oid, owner)
    return out


def engine_from_env():
    raw = os.environ.get(ENGINE_ENV, "plain").strip().lower() or "plain"
    if raw not in ENGINES:
        raise OrchestratorRefused("BAD_ENGINE", f"{ENGINE_ENV} must be one of {ENGINES}")
    return raw


def langgraph_available():
    try:
        import langgraph  # noqa: F401
        return True
    except ImportError:
        return False


async def create_orchestration(pool, raw, actor="operator", engine=None):
    """Idempotent: the same plan (and engine) is the same orchestration."""
    plan = normalize_plan(raw)
    engine = engine or engine_from_env()
    if engine not in ENGINES:
        raise OrchestratorRefused("BAD_ENGINE")
    if engine == "langgraph" and not langgraph_available():
        raise OrchestratorRefused("LANGGRAPH_NOT_INSTALLED", "pip install -r grid/requirements-langgraph.txt")
    oid = sha([VERSION, engine, plan])
    row = await pool.fetchrow("""INSERT INTO research_orchestrations(orchestration_id,name,version,engine,plan,budget,
        created_by) VALUES($1,$2,$3,$4,$5::jsonb,$6::jsonb,$7) ON CONFLICT DO NOTHING RETURNING orchestration_id""",
        oid, plan["name"], VERSION, engine, _dumps(plan), _dumps(plan["budget"]), str(actor)[:64])
    return oid, row is not None


async def record_approval(pool, oid, action, target, actor, payload=None):
    """Idempotent, append-only operator approval."""
    row = await pool.fetchrow("SELECT * FROM research_orchestrations WHERE orchestration_id=$1", oid)
    if row is None:
        raise OrchestratorRefused("UNKNOWN_ORCHESTRATION")
    if row["status"] in ("CANCELLED", "FAILED"):
        raise OrchestratorRefused("ORCHESTRATION_" + row["status"])
    payload = dict(payload or {})
    if action == "submit":
        if row["estimate"] is None:
            raise OrchestratorRefused("NO_ESTIMATE", "plan first: the estimate must exist before submit")
        target = "*"
    elif action in ("reveal", "forward"):
        if type(target) is not str or not HEX64.match(target):
            raise OrchestratorRefused("BAD_EXPERIMENT")
        owned = await pool.fetchrow("""SELECT p.proposal_id,e.dev_verdict,e.verdict,e.holdout_state,e.spec_sha256
            FROM research_orchestrator_proposals p JOIN research_experiments e USING(experiment_id)
            WHERE p.orchestration_id=$1 AND p.experiment_id=$2""", oid, target)
        if owned is None:
            raise OrchestratorRefused("NOT_THIS_ORCHESTRATION", "experiment was not produced by this orchestration")
        if owned["dev_verdict"] != "OOS_RESEARCH_CANDIDATE":
            raise OrchestratorRefused("NOT_A_CANDIDATE")
        if action == "forward":
            if owned["holdout_state"] != "REVEALED" or owned["verdict"] != "HOLDOUT_PASSED":
                raise OrchestratorRefused("NOT_HOLDOUT_PASSED", "approve the reveal first; forward needs a pass")
            from .strategy_forward import ForwardRefused, _rules
            if payload.get("spec_sha256") != owned["spec_sha256"]:
                raise OrchestratorRefused("SPEC_MISMATCH", "restate the experiment's spec_sha256")
            try:
                payload["rules"] = _rules(payload.get("rules"))
            except ForwardRefused as exc:
                raise OrchestratorRefused(exc.code, exc.detail) from None
            payload = {"spec_sha256": payload["spec_sha256"], "rules": payload["rules"]}
        else:
            payload = {"reason": str(payload.get("reason") or "")[:500]}
    else:
        raise OrchestratorRefused("BAD_ACTION")
    ins = await pool.fetchrow("""INSERT INTO research_orchestrator_approvals(orchestration_id,action,target,approved_by,
        payload) VALUES($1,$2,$3,$4,$5::jsonb) ON CONFLICT DO NOTHING RETURNING created_at""",
        oid, action, target, str(actor)[:64], _dumps(payload))
    return {"orchestration_id": oid, "action": action, "target": target, "recorded": ins is not None,
            "idempotent": ins is None}


async def set_paused(pool, oid, paused):
    row = await pool.fetchrow("""UPDATE research_orchestrations SET paused=$2,updated_at=now() WHERE orchestration_id=$1
        RETURNING orchestration_id""", oid, bool(paused))
    if row is None:
        raise OrchestratorRefused("UNKNOWN_ORCHESTRATION")


async def cancel(pool, oid):
    """Cancel the orchestration and its running campaigns (idempotent)."""
    from .research_campaigns import cancel_campaign
    row = await pool.fetchrow("SELECT status FROM research_orchestrations WHERE orchestration_id=$1", oid)
    if row is None:
        raise OrchestratorRefused("UNKNOWN_ORCHESTRATION")
    if row["status"] in ("DONE", "FAILED", "CANCELLED"):
        return {"orchestration_id": oid, "status": row["status"], "idempotent": True}
    await pool.execute("""UPDATE research_orchestrations SET status='CANCELLED',waiting=NULL,updated_at=now()
        WHERE orchestration_id=$1 AND status NOT IN ('DONE','FAILED','CANCELLED')""", oid)
    for r in await pool.fetch("""SELECT campaign_id FROM research_orchestrator_proposals WHERE orchestration_id=$1
            AND campaign_id IS NOT NULL""", oid):
        await cancel_campaign(pool, r["campaign_id"])
    return {"orchestration_id": oid, "status": "CANCELLED", "idempotent": False}


async def view(pool, oid):
    """Planner view: no holdout numbers or holdout verdicts."""
    row = await pool.fetchrow("SELECT * FROM research_orchestrations WHERE orchestration_id=$1", oid)
    if row is None:
        return None
    props = await pool.fetch("""SELECT p.*,e.dev_verdict AS exp_dev_verdict,e.holdout_state AS exp_holdout_state,
        e.status AS exp_status FROM research_orchestrator_proposals p LEFT JOIN research_experiments e
        USING(experiment_id) WHERE p.orchestration_id=$1 ORDER BY p.proposal_id""", oid)
    llm = await pool.fetch("""SELECT call_id,node,purpose,status,model,error,usage FROM research_llm_calls
        WHERE orchestration_id=$1 ORDER BY created_at""", oid)
    approvals = await pool.fetch("""SELECT action,target,approved_by,created_at FROM research_orchestrator_approvals
        WHERE orchestration_id=$1 ORDER BY created_at""", oid)
    state = _json(row["state"]) or {}
    return {"orchestration_id": oid, "name": row["name"], "version": row["version"], "engine": row["engine"],
            "status": row["status"], "paused": row["paused"], "waiting": row["waiting"], "error": row["error"],
            "step": STEPS[row["cursor"]] if row["cursor"] < len(STEPS) else "done",
            "plan": _json(row["plan"]), "estimate": _json(row["estimate"]),
            "proposals": [{"proposal_id": p["proposal_id"], "node": p["node"], "source": p["source"],
                           "chain": " > ".join(s["method"] for s in (_json(p["chain"]) or [])),
                           "spec_sha256": p["spec_sha256"], "status": p["status"], "refusal": p["refusal"],
                           "score": p["score"], "verdict": p["verdict"],
                           "pre_review_reasons": (_json(p["pre_review"]) or {}).get("reasons"),
                           "pre_review_checks": (_json(p["pre_review"]) or {}).get("checks"),
                           "lean": (_json(p["lean"]) or {}).get("status"),
                           "campaign_id": str(p["campaign_id"]) if p["campaign_id"] else None,
                           "experiment_id": p["experiment_id"], "experiment_status": p["exp_status"],
                           "experiment_dev_verdict": p["exp_dev_verdict"],
                           "experiment_holdout_state": p["exp_holdout_state"]} for p in props],
            "llm_calls": [dict(r, usage=_json(r["usage"])) for r in llm],
            "approvals": [{"action": a["action"], "target": a["target"], "approved_by": a["approved_by"],
                           "created_ms": int(a["created_at"].timestamp() * 1000)} for a in approvals],
            "decisions": state.get("decisions"), "explanation": state.get("explanation"),
            "nodes": list(NODES), "reviewers": list(REVIEWERS), **AUTHORITY}


# ------------------------------------------------------------------ service loop

class ResearchOrchestratorService:
    """Control-side loop: advances open orchestrations. Pause-gated: while the
    fleet runtime gate is not ACTIVE it reads only the gate; each pass also
    needs ``background_work_allowed``."""

    PAUSED_POLL_SECONDS = 10

    def __init__(self, pool, interval=30.0, deps=None):
        self.pool, self.interval, self.deps = pool, float(interval), deps
        self._stop = asyncio.Event()
        self.state = {"state": "NOT_RUN"}

    def stop(self):
        self._stop.set()

    async def run_once(self):
        from .background_guard import background_work_allowed
        allowed, reasons = await background_work_allowed(self.pool)
        if not allowed:
            return {"state": "PAUSED", "reasons": reasons}
        rows = await self.pool.fetch("""SELECT orchestration_id FROM research_orchestrations
            WHERE status IN ('PLANNING','AWAITING_SUBMIT','RUNNING','AWAITING_DECISIONS') AND NOT paused
            ORDER BY updated_at LIMIT 8""")
        out = []
        for r in rows:
            out.append(await advance(self.pool, r["orchestration_id"], deps=self.deps))
        return {"state": "OK", "advanced": len(out)}

    async def run(self):
        from .runtime_gate import market_work_allowed
        while not self._stop.is_set():
            wait = self.interval
            try:
                if not await market_work_allowed(self.pool):
                    wait = max(self.interval, self.PAUSED_POLL_SECONDS)
                else:
                    self.state = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("research orchestrator service failed", extra={"event": "research_orchestrator_failed"})
            try:
                await asyncio.wait_for(self._stop.wait(), wait)
            except asyncio.TimeoutError:
                pass


# ------------------------------------------------------------------ routes

def build_router(get_pool, read_auth, operator_auth):
    """``/research/v1/orchestrations`` and ``/research/v1/campaigns/{id}/report``."""
    from fastapi import APIRouter, Body, Header, HTTPException

    router = APIRouter()

    def refused(exc):
        return HTTPException(409, {"error": exc.code, "detail": exc.detail})

    def oid_of(value):
        if type(value) is not str or not HEX64.match(value):
            raise HTTPException(400, "invalid orchestration id")
        return value

    async def maybe_advance(oid):
        from .runtime_gate import market_work_allowed
        if not await market_work_allowed(get_pool()):
            return {"state": "FLEET_PAUSED", "note": "recorded; the orchestrator continues after resume"}
        return await advance(get_pool(), oid)

    async def respond(oid, extra):
        out = await view(get_pool(), oid)
        return dict(out, **extra)

    @router.get("/orchestrations")
    async def orchestrations(limit: int = 50, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        rows = await get_pool().fetch("""SELECT orchestration_id FROM research_orchestrations ORDER BY created_at DESC
            LIMIT $1""", max(1, min(200, int(limit))))
        return {"orchestrations": [await view(get_pool(), r["orchestration_id"]) for r in rows], **AUTHORITY}

    @router.get("/orchestrations/{oid}")
    async def orchestration(oid: str, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        out = await view(get_pool(), oid_of(oid))
        if out is None:
            raise HTTPException(404, "UNKNOWN_ORCHESTRATION")
        return out

    @router.post("/orchestrations")
    async def plan(payload: dict | None = Body(default=None), x_grid_token: str = Header(default="")):
        """Create a campaign plan (idempotent) and run it to the estimate."""
        operator_auth(x_grid_token)
        try:
            oid, created = await create_orchestration(get_pool(), payload, "operator")
        except OrchestratorRefused as exc:
            raise refused(exc) from None
        progress = await maybe_advance(oid)
        return await respond(oid, {"created": created, "progress": progress})

    @router.get('/adapters/market')
    async def adapter_catalog(x_grid_token: str=Header(default='')):
        read_auth(x_grid_token)
        from .market_hypothesis_adapter import VERSION,FAMILIES,learning_policy
        return {'adapter_version':VERSION,'families':[{'name':f,'method':m} for f,m in FAMILIES],
                'sources':['ReturnSeries'],'max_hypotheses':8,'automatic_holdout_reveal':False,
                'learning_policy':await learning_policy(get_pool()),**AUTHORITY}

    @router.post('/adapters/market')
    async def adapter_launch(payload: dict | None=Body(default=None),x_grid_token: str=Header(default='')):
        operator_auth(x_grid_token)
        from .market_hypothesis_adapter import prepare_plan,learning_policy
        try:
            oid,created=await create_orchestration(get_pool(),await prepare_plan(get_pool(),payload),'operator')
        except OrchestratorRefused as exc:
            raise refused(exc) from None
        return await respond(oid,{'created':created,'progress':await maybe_advance(oid),
                                  'learning_policy':await learning_policy(get_pool())})

    @router.post("/orchestrations/{oid}/approve-submit")
    async def approve_submit(oid: str, x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        try:
            rec = await record_approval(get_pool(), oid_of(oid), "submit", "*", "operator")
        except OrchestratorRefused as exc:
            raise refused(exc) from None
        return await respond(oid, {"approval": rec, "progress": await maybe_advance(oid)})

    @router.post("/orchestrations/{oid}/approve-reveal")
    async def approve_reveal(oid: str, payload: dict | None = Body(default=None),
                             x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        p = payload or {}
        try:
            rec = await record_approval(get_pool(), oid_of(oid), "reveal", p.get("experiment_id"), "operator",
                                        {"reason": p.get("reason")})
        except OrchestratorRefused as exc:
            raise refused(exc) from None
        return await respond(oid, {"approval": rec, "progress": await maybe_advance(oid)})

    @router.post("/orchestrations/{oid}/approve-forward")
    async def approve_forward(oid: str, payload: dict | None = Body(default=None),
                              x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        p = payload or {}
        try:
            rec = await record_approval(get_pool(), oid_of(oid), "forward", p.get("experiment_id"), "operator",
                                        {"spec_sha256": p.get("spec_sha256"), "rules": p.get("rules")})
        except OrchestratorRefused as exc:
            raise refused(exc) from None
        return await respond(oid, {"approval": rec, "progress": await maybe_advance(oid)})

    @router.post("/orchestrations/{oid}/pause")
    async def pause(oid: str, x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        try:
            await set_paused(get_pool(), oid_of(oid), True)
        except OrchestratorRefused as exc:
            raise refused(exc) from None
        return await respond(oid, {})

    @router.post("/orchestrations/{oid}/resume")
    async def resume(oid: str, x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        try:
            await set_paused(get_pool(), oid_of(oid), False)
        except OrchestratorRefused as exc:
            raise refused(exc) from None
        return await respond(oid, {})

    @router.post("/orchestrations/{oid}/cancel")
    async def cancel_route(oid: str, x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        try:
            out = await cancel(get_pool(), oid_of(oid))
        except OrchestratorRefused as exc:
            raise refused(exc) from None
        return await respond(oid, {"cancel": out})

    @router.get("/campaigns/{campaign_id}/report")
    async def report(campaign_id: str, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        try:
            cid = uuid.UUID(str(campaign_id))
        except ValueError:
            raise HTTPException(400, "invalid campaign id") from None
        out = await campaign_report(get_pool(), cid)
        if out is None:
            raise HTTPException(404, "UNKNOWN_CAMPAIGN")
        return out

    return router
