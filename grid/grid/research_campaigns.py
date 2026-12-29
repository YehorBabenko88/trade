"""Long historical campaigns: (spec x symbols x timeframes x folds) on the fleet.

A campaign evaluates one StrategySpec over the full stored history of several
symbols and timeframes, one walk-forward fold per ``math.experiment.v1``
compute job. There is no new scheduler: jobs are ordinary ``ml_jobs`` rows of
``grid.compute_jobs``, placed by the existing dispatcher on nodes whose
heartbeat advertises the experiment job type, leased, fenced and finalized like
``math.backtest.v1`` jobs. Grid serves each job the stored 1m history of its
window; Math computes the fold.

Flow (all in the pause-gated ``ResearchExperimentService`` loop):

* ``create_campaign`` (operator) stores the campaign and its evaluation rows
  (one per symbol x timeframe x fold), status PLANNED. Nothing is queued yet.
* ``submit_pending`` queues PLANNED evaluations as compute jobs while the
  number of active experiment jobs stays below
  ``min(settings.compute_max_concurrent_jobs, MAX_ACTIVE_JOBS)`` (fleet cap).
* ``collect`` reads finalized results (``compute_jobs.result_document``),
  stores each fold, and once every fold of a (symbol, timeframe) group is in,
  asks Math (``summarize_experiment_folds``) for the group summary; when all
  groups are done the campaign gets its aggregate: verdict per group, OOS
  metrics per causal regime across groups, measured CPU-seconds per evaluation.

Regime labels: each fold labels its bars causally (thresholds fitted on that
fold's training window only) unless the campaign supplies labels
(``regimes``: {SYMBOL: [{t, label}]}, label valid from ``t``), which are used
as given. The final holdout of every group stays sealed (compute jobs refuse
``reveal_holdout``); a campaign is evidence of stability across regimes, not
a holdout result.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid

from . import compute_jobs
from .compute_history import canonical_json, dt_of
from .config import settings
from .research_experiments import (AUTHORITY, HEX64, SYMBOL, TIMEFRAME_MS, ExperimentRefused, _dumps, _json,
                                   normalize_spec, prior_attempts, sha256_hex)

log = logging.getLogger("research_campaigns")

MAX_SYMBOLS = 16
MAX_TIMEFRAMES = 4
MAX_FOLDS = 12
MAX_EVALUATIONS = 512
MAX_ACTIVE_JOBS = 64
MAX_REGIME_ROWS = 20_000
MAX_BARS = 100_000           # Math's per-symbol bar bound (experiment_protocol.MAX_BARS)
MAX_FOLD_BARS = 6_000        # keeps one fold result well under compute_jobs.MAX_RESULT_BYTES
SUBMIT_PER_PASS = 32
COLLECT_PER_PASS = 64

SCHEMA = [
"""CREATE TABLE IF NOT EXISTS research_campaigns(
campaign_id uuid PRIMARY KEY,
name text NOT NULL, spec jsonb NOT NULL, lineage_sha256 text NOT NULL CHECK(lineage_sha256 ~ '^[0-9a-f]{64}$'),
symbols jsonb NOT NULL, peer_symbol text, timeframes jsonb NOT NULL,
start_ms bigint NOT NULL, end_ms bigint NOT NULL CHECK(end_ms>start_ms),
protocol jsonb NOT NULL, regimes_sha256 text, regimes jsonb,
status text NOT NULL DEFAULT 'PLANNED' CHECK(status IN('PLANNED','RUNNING','DONE','FAILED','CANCELLED')),
created_by text NOT NULL, summary jsonb, error text,
cpu_seconds double precision, evaluations integer, cpu_seconds_per_evaluation double precision,
trading_authorized boolean NOT NULL DEFAULT false CHECK(NOT trading_authorized),
execution_authority boolean NOT NULL DEFAULT false CHECK(NOT execution_authority),
qualified boolean NOT NULL DEFAULT false CHECK(NOT qualified),
created_at timestamptz NOT NULL DEFAULT now(), completed_at timestamptz)""",
"CREATE INDEX IF NOT EXISTS research_campaigns_status_idx ON research_campaigns(status,created_at)",
"""CREATE TABLE IF NOT EXISTS research_campaign_evaluations(
campaign_id uuid NOT NULL REFERENCES research_campaigns(campaign_id) ON DELETE CASCADE,
symbol text NOT NULL, timeframe text NOT NULL, fold_index integer NOT NULL CHECK(fold_index>0),
spec_sha256 text NOT NULL, request jsonb NOT NULL,
status text NOT NULL DEFAULT 'PLANNED' CHECK(status IN('PLANNED','QUEUED','DONE','FAILED','CANCELLED')),
job_id uuid UNIQUE, result jsonb, error text, cpu_seconds double precision, evaluations integer,
submitted_at timestamptz, collected_at timestamptz,
PRIMARY KEY(campaign_id,symbol,timeframe,fold_index))""",
"CREATE INDEX IF NOT EXISTS research_campaign_evaluations_status_idx ON research_campaign_evaluations(status,campaign_id)",
"""CREATE TABLE IF NOT EXISTS research_campaign_groups(
campaign_id uuid NOT NULL REFERENCES research_campaigns(campaign_id) ON DELETE CASCADE,
symbol text NOT NULL, timeframe text NOT NULL, spec_sha256 text NOT NULL,
verdict text, summary jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
PRIMARY KEY(campaign_id,symbol,timeframe))""",
]


def _regimes(raw, symbols):
    if raw is None:
        return None
    if type(raw) is not dict or set(raw) - set(symbols):
        raise ExperimentRefused("BAD_REGIMES", "regimes must be {SYMBOL: [{t, label}]} for campaign symbols")
    total = 0
    out = {}
    for s, rows in raw.items():
        if type(rows) is not list:
            raise ExperimentRefused("BAD_REGIMES", s)
        total += len(rows)
        clean = []
        for r in rows:
            if (type(r) is not dict or set(r) != {"t", "label"} or type(r["t"]) is not int
                    or type(r["label"]) is not str or not 1 <= len(r["label"]) <= 32):
                raise ExperimentRefused("BAD_REGIMES", s)
            clean.append({"t": r["t"], "label": r["label"]})
        if [r["t"] for r in clean] != sorted({r["t"] for r in clean}):
            raise ExperimentRefused("BAD_REGIMES", f"{s}: times must be strictly increasing")
        out[s] = clean
    if total > MAX_REGIME_ROWS:
        raise ExperimentRefused("BAD_REGIMES", f"at most {MAX_REGIME_ROWS} labels")
    return out


async def history_bounds(pool, symbols):
    """Common stored 1m window of ``symbols`` (None if any has no candles)."""
    lo, hi = None, None
    for s in symbols:
        row = await pool.fetchrow("""SELECT min(a) AS a,max(b) AS b FROM (
            SELECT min(ts) AS a,max(ts) AS b FROM ohlcv_1m WHERE symbol=$1
            UNION ALL SELECT min(ts),max(ts) FROM candles_1m WHERE symbol=$1) q""", s)
        if row is None or row["a"] is None:
            return None
        a, b = int(row["a"].timestamp() * 1000), int(row["b"].timestamp() * 1000)
        lo, hi = (a if lo is None else max(lo, a)), (b if hi is None else min(hi, b))
    return (lo, hi) if lo is not None and hi > lo else None


async def create_campaign(pool, payload, actor="operator", campaign_id=None):
    """Plan a campaign; returns its public view. Jobs are queued by the loop.

    ``campaign_id`` (a caller-derived stable UUID, e.g. the research
    orchestrator's) makes creation idempotent: an existing campaign with that
    id is returned unchanged (``idempotent: true``)."""
    if campaign_id is not None:
        existing = await get_campaign(pool, campaign_id)
        if existing is not None:
            return dict(existing, idempotent=True)
    p = dict(payload or {})
    unknown = set(p) - {"name", "spec", "symbols", "timeframes", "start_ms", "end_ms", "protocol", "regimes"}
    if unknown:
        raise ExperimentRefused("UNKNOWN_FIELD", ",".join(sorted(unknown)))
    base = normalize_spec(p.get("spec"))
    doc = base["spec"]
    symbols = list(p.get("symbols") or doc["data"]["symbols"])
    if not 1 <= len(symbols) <= MAX_SYMBOLS or len(set(symbols)) != len(symbols) or \
            any(type(s) is not str or not SYMBOL.match(s) for s in symbols):
        raise ExperimentRefused("BAD_SYMBOLS", f"1..{MAX_SYMBOLS} unique symbols")
    timeframes = list(p.get("timeframes") or [doc["data"]["timeframe"]])
    if not 1 <= len(timeframes) <= MAX_TIMEFRAMES or any(tf not in TIMEFRAME_MS for tf in timeframes) \
            or len(set(timeframes)) != len(timeframes):
        raise ExperimentRefused("BAD_TIMEFRAMES", f"1..{MAX_TIMEFRAMES} of {sorted(TIMEFRAME_MS)}")
    protocol = dict(p.get("protocol") or {})
    if "fold_index" in protocol or "reveal_holdout" in protocol:
        raise ExperimentRefused("BAD_PROTOCOL", "fold_index/reveal are set by the campaign")
    folds = protocol.setdefault("folds", 6)
    if type(folds) is not int or not 2 <= folds <= MAX_FOLDS:
        raise ExperimentRefused("BAD_PROTOCOL", f"folds 2..{MAX_FOLDS}")
    peer = doc["data"]["peer_symbol"]
    if len(symbols) * len(timeframes) * folds > MAX_EVALUATIONS:
        raise ExperimentRefused("CAMPAIGN_TOO_LARGE", f"at most {MAX_EVALUATIONS} evaluations")
    regimes = _regimes(p.get("regimes"), symbols)
    start_ms, end_ms = p.get("start_ms"), p.get("end_ms")
    if start_ms is None or end_ms is None:
        bounds = await history_bounds(pool, symbols + ([peer] if peer else []))
        if bounds is None:
            raise ExperimentRefused("NO_HISTORY", "no common stored 1m history")
        start_ms = start_ms if start_ms is not None else bounds[0]
        end_ms = end_ms if end_ms is not None else bounds[1]
    if type(start_ms) is not int or type(end_ms) is not int or start_ms % 60_000 or end_ms % 60_000 \
            or end_ms <= start_ms or (end_ms - start_ms) // 60_000 + 1 > compute_jobs.MAX_ROWS:
        raise ExperimentRefused("BAD_WINDOW", "1m-aligned window within the history row limit")
    holdout_fraction = float(protocol.get("holdout_fraction", 0.2))
    for tf in timeframes:
        bars = (end_ms + 60_000 - start_ms) // TIMEFRAME_MS[tf]
        fold_bars = bars * (1.0 - holdout_fraction) / (folds + 1)
        if bars > MAX_BARS or fold_bars > MAX_FOLD_BARS:
            raise ExperimentRefused("BAD_WINDOW", f"{tf}: {bars} bars ({int(fold_bars)} per fold); at most "
                                    f"{MAX_BARS} bars and {MAX_FOLD_BARS} per fold - use more folds, a larger "
                                    f"timeframe or a shorter window")
    specs = {}
    for tf in timeframes:
        raw = json.loads(json.dumps(doc))
        raw["data"]["timeframe"] = tf
        specs[tf] = normalize_spec(raw)
    stable = campaign_id is not None
    campaign_id = campaign_id if stable else uuid.uuid4()
    lineage = base["lineage_sha256"]
    async with pool.acquire() as con:
        async with con.transaction():
            if stable:
                await con.execute("SELECT pg_advisory_xact_lock(hashtext('grid.research.campaign:' || $1))",
                                  str(campaign_id))
                if await con.fetchval("SELECT 1 FROM research_campaigns WHERE campaign_id=$1", campaign_id):
                    return dict(await get_campaign(pool, campaign_id), idempotent=True)
            prior = await prior_attempts(con, lineage)
            await con.execute("""INSERT INTO research_campaigns(campaign_id,name,spec,lineage_sha256,symbols,
                peer_symbol,timeframes,start_ms,end_ms,protocol,regimes_sha256,regimes,created_by)
                VALUES($1,$2,$3::jsonb,$4,$5::jsonb,$6,$7::jsonb,$8,$9,$10::jsonb,$11,$12::jsonb,$13)""",
                campaign_id, str(p.get("name") or doc["name"])[:80], _dumps(doc), lineage, _dumps(symbols), peer,
                _dumps(timeframes), start_ms, end_ms, _dumps(protocol),
                sha256_hex(regimes) if regimes else None, _dumps(regimes) if regimes else None, str(actor)[:64])
            for symbol in symbols:
                for tf in timeframes:
                    for k in range(1, folds + 1):
                        body = {"schema": compute_jobs.EXPERIMENT_REQUEST_SCHEMA, "spec": specs[tf]["spec"],
                                "symbols": [symbol] + ([peer] if peer and peer != symbol else []),
                                "evaluate": [symbol], "start_ms": start_ms, "end_ms": end_ms, "timeframe": tf,
                                "protocol": dict(protocol, fold_index=k), "prior_attempts": prior}
                        if regimes and symbol in regimes:
                            body["regimes"] = {symbol: regimes[symbol]}
                        compute_jobs.validate_experiment_submission(body)
                        await con.execute("""INSERT INTO research_campaign_evaluations(campaign_id,symbol,timeframe,
                            fold_index,spec_sha256,request) VALUES($1,$2,$3,$4,$5,$6::jsonb)""", campaign_id, symbol,
                                          tf, k, specs[tf]["spec_sha256"], _dumps(body))
    return await get_campaign(pool, campaign_id)


async def active_experiment_jobs(con):
    return int(await con.fetchval("""SELECT count(*) FROM ml_jobs WHERE job_type=$1
        AND status IN ('queued','assigned','running')""", compute_jobs.EXPERIMENT_JOB_TYPE) or 0)


def job_capacity(active):
    cap = min(max(1, int(settings.compute_max_concurrent_jobs)), MAX_ACTIVE_JOBS)
    return max(0, min(SUBMIT_PER_PASS, cap - int(active)))


async def submit_pending(pool):
    """Queue PLANNED evaluations as compute jobs within the fleet job cap."""
    async with pool.acquire() as con:
        async with con.transaction():
            await con.execute("SELECT pg_advisory_xact_lock(hashtext('grid.research.campaign.submit'))")
            room = job_capacity(await active_experiment_jobs(con))
            if room <= 0:
                return 0
            rows = await con.fetch("""SELECT e.campaign_id,e.symbol,e.timeframe,e.fold_index,e.request
                FROM research_campaign_evaluations e JOIN research_campaigns c USING(campaign_id)
                WHERE e.status='PLANNED' AND c.status IN ('PLANNED','RUNNING')
                ORDER BY c.created_at,e.campaign_id,e.fold_index,e.symbol,e.timeframe LIMIT $1
                FOR UPDATE OF e SKIP LOCKED""", room)
            for r in rows:
                ids = await compute_jobs.insert_experiment_jobs(
                    con, [_json(r["request"])], group={"id": str(r["campaign_id"]), "kind": "research-campaign"})
                await con.execute("""UPDATE research_campaign_evaluations SET status='QUEUED',job_id=$5,
                    submitted_at=now() WHERE campaign_id=$1 AND symbol=$2 AND timeframe=$3 AND fold_index=$4
                    AND status='PLANNED'""", r["campaign_id"], r["symbol"], r["timeframe"], r["fold_index"], ids[0])
                await con.execute("""UPDATE research_campaigns SET status='RUNNING' WHERE campaign_id=$1
                    AND status='PLANNED'""", r["campaign_id"])
            return len(rows)


def _summarize(folds, prior):
    import market_compute_api
    return market_compute_api.summarize_experiment_folds(
        {"schema": "math.experiment.summarize.v1", "folds": folds, "prior_attempts": prior})


async def collect(pool, store):
    """Store finished fold results; summarize complete groups and campaigns."""
    rows = await pool.fetch("""SELECT e.campaign_id,e.symbol,e.timeframe,e.fold_index,e.job_id,j.status AS job_status,
        j.error AS job_error FROM research_campaign_evaluations e JOIN ml_jobs j ON j.id=e.job_id
        WHERE e.status='QUEUED' AND j.status IN ('done','failed') ORDER BY e.submitted_at LIMIT $1""",
                            COLLECT_PER_PASS)
    touched = set()
    for r in rows:
        key = (r["campaign_id"], r["symbol"], r["timeframe"], r["fold_index"])
        status, result, error, cpu, evals = "FAILED", None, r["job_error"] or "job failed", None, None
        if r["job_status"] == "done":
            try:
                data = await compute_jobs.result_document(pool, store, r["job_id"])
                envelope = json.loads(data) if data is not None else None
                metrics = envelope.get("metrics") if isinstance(envelope, dict) else None
                if envelope and envelope.get("status") == "COMPLETED" and isinstance(metrics, dict):
                    status, result, error = "DONE", metrics, None
                    cpu = (metrics.get("compute") or {}).get("cpu_seconds")
                    evals = (metrics.get("compute") or {}).get("evaluations")
                else:
                    error = "result missing or not COMPLETED"
            except (OSError, ValueError, compute_jobs.ComputeJobError) as exc:
                error = f"result unreadable: {exc}"[:300]
        await pool.execute("""UPDATE research_campaign_evaluations SET status=$5,result=$6::jsonb,error=$7,
            cpu_seconds=$8,evaluations=$9,collected_at=now() WHERE campaign_id=$1 AND symbol=$2 AND timeframe=$3
            AND fold_index=$4 AND status='QUEUED'""", *key, status, _dumps(result) if result is not None else None,
                           error, cpu, evals)
        touched.add(r["campaign_id"])
    done = []
    for cid in touched:
        done.append(await finish_groups(pool, cid))
    return done


async def finish_groups(pool, campaign_id):
    camp = await pool.fetchrow("SELECT * FROM research_campaigns WHERE campaign_id=$1", campaign_id)
    groups = await pool.fetch("""SELECT symbol,timeframe,min(spec_sha256) AS spec_sha256,count(*) AS n,
        count(*) FILTER (WHERE status='DONE') AS ok,count(*) FILTER (WHERE status IN ('FAILED','CANCELLED')) AS bad
        FROM research_campaign_evaluations WHERE campaign_id=$1 GROUP BY symbol,timeframe""", campaign_id)
    prior = 0
    async with pool.acquire() as con:
        prior = await prior_attempts(con, camp["lineage_sha256"])
    for g in groups:
        if g["ok"] + g["bad"] != g["n"]:
            continue
        exists = await pool.fetchval("""SELECT 1 FROM research_campaign_groups WHERE campaign_id=$1 AND symbol=$2
            AND timeframe=$3""", campaign_id, g["symbol"], g["timeframe"])
        if exists:
            continue
        if g["bad"]:
            summary, verdict = {"error": f"{g['bad']} of {g['n']} folds failed"}, None
        else:
            folds = [_json(r["result"]) for r in await pool.fetch("""SELECT result FROM research_campaign_evaluations
                WHERE campaign_id=$1 AND symbol=$2 AND timeframe=$3 ORDER BY fold_index""", campaign_id, g["symbol"],
                                                                     g["timeframe"])]
            try:
                summary = await asyncio.to_thread(_summarize, folds, prior)
                verdict = summary.get("verdict")
            except ValueError as exc:
                summary, verdict = {"error": str(exc)[:300]}, None
        stored_summary={k:v for k,v in summary.items() if k!='learning_samples'}
        async with pool.acquire() as con:
            async with con.transaction():
                inserted=await con.fetchval("""INSERT INTO research_campaign_groups(campaign_id,symbol,timeframe,spec_sha256,verdict,
                    summary) VALUES($1,$2,$3,$4,$5,$6::jsonb) ON CONFLICT DO NOTHING RETURNING 1""",
                    campaign_id,g['symbol'],g['timeframe'],g['spec_sha256'],verdict,_dumps(stored_summary))
                if inserted and summary.get('learning_samples'):
                    from .simulation_learning import enqueue_research
                    version={'start_ms':camp['start_ms'],
                        'holdout_start_ms':min(summary['window']['holdout_start_ms'],camp['end_ms'])}
                    await enqueue_research(con,f"campaign:{campaign_id}:{g['symbol']}:{g['timeframe']}",summary,
                                           version=version,spec_sha=g['spec_sha256'])
        # Bounded storage: per-bar fold series are only needed to build the
        # group summary. The exact fold results stay in the compute job's
        # result artifact (ml_artifacts, sha256-verified) under its retention.
        await pool.execute("""UPDATE research_campaign_evaluations SET result=NULL WHERE campaign_id=$1
            AND symbol=$2 AND timeframe=$3""", campaign_id, g["symbol"], g["timeframe"])
    stored = await pool.fetch("SELECT * FROM research_campaign_groups WHERE campaign_id=$1", campaign_id)
    if len(stored) < len(groups):
        return {"campaign_id": str(campaign_id), "state": "RUNNING", "groups_done": len(stored)}
    agg = aggregate([dict(r) for r in stored])
    cpu = await pool.fetchrow("""SELECT sum(cpu_seconds) AS cpu,sum(evaluations) AS ev FROM
        research_campaign_evaluations WHERE campaign_id=$1 AND status='DONE'""", campaign_id)
    cpu_s, ev = float(cpu["cpu"] or 0.0), int(cpu["ev"] or 0)
    agg["compute"] = {"cpu_seconds": round(cpu_s, 3), "evaluations": ev,
                      "cpu_seconds_per_evaluation": round(cpu_s / ev, 6) if ev else None,
                      "measured": "process CPU time reported by each Math fold job"}
    await pool.execute("""UPDATE research_campaigns SET status=$2,summary=$3::jsonb,cpu_seconds=$4,evaluations=$5,
        cpu_seconds_per_evaluation=$6,completed_at=now() WHERE campaign_id=$1 AND status IN ('PLANNED','RUNNING')""",
                       campaign_id, "DONE" if agg["groups_ok"] else "FAILED", _dumps(agg), cpu_s, ev,
                       agg["compute"]["cpu_seconds_per_evaluation"])
    return {"campaign_id": str(campaign_id), "state": "DONE"}


def aggregate(groups):
    """Campaign aggregate over (symbol, timeframe) group summaries."""
    by_verdict, regimes, rows = {}, {}, []
    for g in groups:
        s = _json(g["summary"]) or {}
        v = g.get("verdict") or "FAILED"
        by_verdict[v] = by_verdict.get(v, 0) + 1
        oos = s.get("oos") or {}
        rows.append({"symbol": g["symbol"], "timeframe": g["timeframe"], "verdict": v,
                     "net_pnl": oos.get("net_pnl"), "sharpe_annual": oos.get("sharpe_annual"),
                     "trades": oos.get("trades"), "profitable_folds": oos.get("profitable_folds"),
                     "folds": oos.get("folds"), "deflated_sharpe_ratio": (s.get("dsr") or {}).get("deflated_sharpe_ratio"),
                     "error": s.get("error")})
        for label, m in (s.get("regimes") or {}).items():
            r = regimes.setdefault(label, {"bars": 0, "net_pnl": 0.0, "trades": 0, "groups": 0,
                                           "profitable_groups": 0})
            r["bars"] += int(m.get("bars") or 0)
            r["net_pnl"] += float(m.get("net_pnl") or 0.0)
            r["trades"] += int(m.get("trades") or 0)
            r["groups"] += 1
            r["profitable_groups"] += 1 if float(m.get("net_pnl") or 0.0) > 0 else 0
    for r in regimes.values():
        r["net_pnl"] = round(r["net_pnl"], 6)
    ok = sum(1 for r in rows if r["error"] is None)
    candidates = by_verdict.get("OOS_RESEARCH_CANDIDATE", 0)
    return {"groups": rows, "groups_ok": ok, "verdicts": by_verdict, "regimes": regimes,
            "candidate_share": round(candidates / ok, 4) if ok else None,
            "holdout": "SEALED (campaign folds never reveal the final holdout)", **AUTHORITY}


async def get_campaign(pool, campaign_id):
    row = await pool.fetchrow("SELECT * FROM research_campaigns WHERE campaign_id=$1", campaign_id)
    if row is None:
        return None
    counts = {r["status"]: r["n"] for r in await pool.fetch("""SELECT status,count(*) AS n FROM
        research_campaign_evaluations WHERE campaign_id=$1 GROUP BY status""", campaign_id)}
    return {"campaign_id": str(row["campaign_id"]), "name": row["name"], "status": row["status"],
            "lineage_sha256": row["lineage_sha256"], "symbols": _json(row["symbols"]),
            "timeframes": _json(row["timeframes"]), "start_ms": row["start_ms"], "end_ms": row["end_ms"],
            "protocol": _json(row["protocol"]), "regimes_supplied": row["regimes_sha256"] is not None,
            "evaluations": counts, "summary": _json(row["summary"]), "error": row["error"],
            "cpu_seconds": row["cpu_seconds"], "cpu_seconds_per_evaluation": row["cpu_seconds_per_evaluation"],
            "created_ms": int(row["created_at"].timestamp() * 1000), **AUTHORITY}


async def cancel_campaign(pool, campaign_id):
    async with pool.acquire() as con:
        async with con.transaction():
            row = await con.fetchrow("SELECT status FROM research_campaigns WHERE campaign_id=$1 FOR UPDATE",
                                     campaign_id)
            if row is None:
                return None
            if row["status"] not in ("PLANNED", "RUNNING"):
                return False
            jobs = await con.fetch("""SELECT job_id FROM research_campaign_evaluations WHERE campaign_id=$1
                AND status='QUEUED'""", campaign_id)
            await con.execute("""UPDATE research_campaign_evaluations SET status='CANCELLED' WHERE campaign_id=$1
                AND status IN ('PLANNED','QUEUED')""", campaign_id)
            await con.execute("""UPDATE research_campaigns SET status='CANCELLED',completed_at=now()
                WHERE campaign_id=$1""", campaign_id)
    for r in jobs:
        await compute_jobs.cancel_job(pool, r["job_id"])
    return await get_campaign(pool, campaign_id)


def build_router(get_pool, read_auth, operator_auth):
    from fastapi import APIRouter, Body, Header, HTTPException

    router = APIRouter()

    def cid(value):
        try:
            return uuid.UUID(str(value))
        except ValueError:
            raise HTTPException(400, "invalid campaign id") from None

    @router.get("/campaigns")
    async def campaigns(limit: int = 50, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        rows = await get_pool().fetch("""SELECT campaign_id FROM research_campaigns ORDER BY created_at DESC
            LIMIT $1""", max(1, min(200, int(limit))))
        return {"campaigns": [await get_campaign(get_pool(), r["campaign_id"]) for r in rows]}

    @router.get("/campaigns/{campaign_id}")
    async def campaign(campaign_id: str, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        out = await get_campaign(get_pool(), cid(campaign_id))
        if out is None:
            raise HTTPException(404, "UNKNOWN_CAMPAIGN")
        return out

    @router.post("/campaigns")
    async def create(payload: dict | None = Body(default=None), x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        try:
            return await create_campaign(get_pool(), payload, "operator")
        except ExperimentRefused as exc:
            raise HTTPException(409, {"error": exc.code, "detail": exc.detail}) from None

    @router.post("/campaigns/{campaign_id}/cancel")
    async def cancel(campaign_id: str, x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        out = await cancel_campaign(get_pool(), cid(campaign_id))
        if out is None:
            raise HTTPException(404, "UNKNOWN_CAMPAIGN")
        if out is False:
            raise HTTPException(409, "campaign already finished")
        return out

    return router
