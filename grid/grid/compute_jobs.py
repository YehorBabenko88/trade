"""Math compute jobs on Grid's existing ML job queue (job type ``math.backtest.v1``).

Grid distributes the work, Math computes. A ``math.backtest.v1`` job is an
ordinary ``ml_jobs`` row: the existing ``MLDispatcher`` places it by measured
node capacity (only on nodes whose heartbeat advertises a ready
``math_runtime``), ``accept_assigned_job``/``renew_ml_job`` lease it with
generation fencing, and ``MLOrchestratorService.recover`` requeues it when its
holder stops renewing (node lost). No second queue exists.

On the node, the job runs Math strictly across a process boundary (contract
r73)::

    <python> -m math_backtest run-job --request <dir>/request.json \\
        --history-dir <dir>/history --result <dir>/result.json

in a fresh private directory, with an argv list (no shell), a time/RAM limit
and lease renewal while it runs. ``request.json`` is the canonical
``math.backtest.job.v1`` request; ``history/<SYMBOL>.json`` are Grid's
``math.backtest.market-history.v1`` documents (``grid.compute_history``).
Exit 0 (``COMPLETED``) or 2 (``FAILED``, input refused) produce
``result.json``, which is uploaded through the existing ML artifact path and
finalized; any other exit is a crash and is retried by lease expiry. Nothing
here imports Math code.

Batches: ``POST /compute/batches`` takes the same request and creates one job
per symbol, so the dispatcher places the parts of one large backtest on
different PCs by capacity; ``GET /compute/batches/{batch_id}`` reports every
part, the PC that ran it, and the batch state.

Terminan-facing HTTP (shared ``x-grid-token``): ``GET/POST /compute/jobs``,
``GET /compute/jobs/{job_id}``, ``POST /compute/jobs/{job_id}/cancel``,
``GET /compute/jobs/{job_id}/result``. Job status values are the existing
``ml_jobs`` states: ``queued``, ``assigned``, ``running``, ``done``,
``failed`` (a cancelled job is ``failed`` with error ``CANCELLED``).
"""

import asyncio
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from decimal import Decimal, InvalidOperation

from .compute_history import (MARKET_HISTORY_SCHEMAS, MAX_ROWS, MAX_SAFE_INT, SYMBOL_RE,
                              HistoryError, canonical_json, market_history_bytes, sha256_hex)
from .config import settings

JOB_TYPE = "math.backtest.v1"
# One experiment-protocol evaluation (``math_backtest run-experiment``): a
# walk-forward fold of a StrategySpec on one symbol/timeframe, scheduled by the
# long historical campaigns of ``grid.research_campaigns``.
EXPERIMENT_JOB_TYPE = "math.experiment.v1"
COMPUTE_JOB_TYPES = (JOB_TYPE, EXPERIMENT_JOB_TYPE)
CAPABILITY = "math_runtime"
REQUEST_SCHEMA = "math.backtest.job.v1"
RESULT_SCHEMA = "math.backtest.result.v1"
EXPERIMENT_REQUEST_SCHEMA = "math.experiment.job.v1"
EXPERIMENT_RESULT_SCHEMA = "math.experiment.job.result.v1"
_EXPERIMENT_KEYS = frozenset(("schema", "spec", "symbols", "evaluate", "start_ms", "end_ms", "timeframe",
                              "protocol", "prior_attempts"))
MAX_EXPERIMENT_SYMBOLS = 17
RESULT_ARTIFACT_TYPE = "MATH_BACKTEST_RESULT"
UPLOAD_ARTIFACT_TYPE = "MATH_BACKTEST_RESULT_UPLOAD"  # until finalize verifies it
MATH_ENTRY = "math_backtest"
EXIT_COMPLETED = 0
EXIT_REFUSED = 2
MAX_SYMBOLS = 256
MAX_ATTEMPTS = 3
WORKLOAD = {"cpu": 2.0, "ram_gb": 2.0, "scratch_gb": 1.0}
TIMEFRAME_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
                "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "6h": 21_600_000,
                "12h": 43_200_000, "1d": 86_400_000}
ACTIVE_STATES = ("queued", "assigned", "running")
_REQUIRED = frozenset(("schema", "strategy", "symbols", "start_ms", "end_ms", "timeframe"))
_OPTIONAL = frozenset(("initial_capital", "options"))
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_RESULT_KEYS = frozenset(("schema", "job_id", "status", "error", "request_sha256", "history_sha256",
                          "metrics", "trades", "math_version", "execution_authority",
                          "trading_authorized"))
_HEX64 = re.compile(r"[0-9a-f]{64}")


class ComputeJobError(ValueError):
    """Refused compute-job input or output; ``code`` is a stable reason."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------- request


def validate_submission(body):
    """Minimal Grid-side check of a request without ``job_id``; returns a copy.

    Grid checks the shape it needs to schedule and to build history (schema,
    strategy, symbols, window, timeframe). Strategy semantics stay Math's: a
    request Math refuses finishes as ``failed`` with Math's error code.
    """
    if type(body) is not dict:
        raise ComputeJobError("INVALID_REQUEST", "body must be a JSON object")
    if "job_id" in body:
        raise ComputeJobError("JOB_ID_ASSIGNED_BY_GRID", "omit job_id")
    unknown = set(body) - _REQUIRED - _OPTIONAL
    if unknown:
        raise ComputeJobError("UNKNOWN_FIELD", ",".join(sorted(map(str, unknown))))
    missing = _REQUIRED - set(body)
    if missing:
        raise ComputeJobError("MISSING_FIELD", ",".join(sorted(missing)))
    if body["schema"] != REQUEST_SCHEMA:
        raise ComputeJobError("UNSUPPORTED_SCHEMA", repr(body["schema"]))
    strategy = body["strategy"]
    if (type(strategy) is not dict or set(strategy) != {"id", "version", "parameters"}
            or type(strategy["id"]) is not str or not _TOKEN.fullmatch(strategy["id"])
            or type(strategy["version"]) is not str or not _TOKEN.fullmatch(strategy["version"])
            or type(strategy["parameters"]) is not dict):
        raise ComputeJobError("INVALID_STRATEGY", "strategy needs id, version, parameters{}")
    symbols = body["symbols"]
    if (type(symbols) is not list or not 1 <= len(symbols) <= MAX_SYMBOLS
            or any(type(s) is not str or not SYMBOL_RE.fullmatch(s) for s in symbols)
            or len(set(symbols)) != len(symbols)):
        raise ComputeJobError("INVALID_SYMBOLS", f"1..{MAX_SYMBOLS} unique alphanumeric symbols")
    timeframe = body["timeframe"]
    if type(timeframe) is not str or timeframe not in TIMEFRAME_MS:
        raise ComputeJobError("INVALID_TIMEFRAME", repr(timeframe))
    start_ms, end_ms = body["start_ms"], body["end_ms"]
    for v in (start_ms, end_ms):
        if type(v) is not int or not 0 <= v <= MAX_SAFE_INT:
            raise ComputeJobError("INVALID_WINDOW", "start_ms/end_ms must be integer milliseconds")
    if end_ms < start_ms:
        raise ComputeJobError("INVALID_WINDOW", "end_ms precedes start_ms")
    step = TIMEFRAME_MS[timeframe]
    if start_ms % step or end_ms % step:
        raise ComputeJobError("INVALID_WINDOW", f"window not aligned to {timeframe}")
    if (end_ms - start_ms) // 60_000 + 1 > MAX_ROWS:
        raise ComputeJobError("INVALID_WINDOW", "window exceeds the history row limit")
    if "initial_capital" in body:
        capital = body["initial_capital"]
        try:
            ok = type(capital) is str and Decimal(capital).is_finite() and Decimal(capital) > 0
        except InvalidOperation:
            ok = False
        if not ok:
            raise ComputeJobError("INVALID_DECIMAL", "initial_capital must be a positive decimal string")
    if "options" in body and type(body["options"]) is not dict:
        raise ComputeJobError("INVALID_OPTIONS", "options must be an object")
    try:
        canonical_json(body)
    except (TypeError, ValueError) as exc:
        raise ComputeJobError("INVALID_REQUEST", "request is not canonical JSON") from exc
    return json.loads(json.dumps(body))


def validate_experiment_submission(body):
    """Grid-side shape check of a ``math.experiment.job.v1`` request (no job_id).

    Strategy and protocol semantics stay Math's (a refused spec finishes the
    job ``failed`` with Math's code). Grid checks what it needs to schedule and
    serve history: symbols, the 1m window, the timeframe, and that the holdout
    is never revealed inside a compute job.
    """
    if type(body) is not dict:
        raise ComputeJobError("INVALID_REQUEST", "body must be a JSON object")
    if "job_id" in body:
        raise ComputeJobError("JOB_ID_ASSIGNED_BY_GRID", "omit job_id")
    keys = set(body) - {"regimes"}
    if keys != _EXPERIMENT_KEYS:
        raise ComputeJobError("UNKNOWN_FIELD" if keys - _EXPERIMENT_KEYS else "MISSING_FIELD",
                              ",".join(sorted(map(str, keys ^ _EXPERIMENT_KEYS))))
    if "regimes" in body and (type(body["regimes"]) is not dict
                              or any(s not in body["evaluate"] or type(v) is not list
                                     for s, v in body["regimes"].items())):
        raise ComputeJobError("INVALID_REQUEST", "regimes must be {evaluated SYMBOL: [{t, label}]}")
    if body["schema"] != EXPERIMENT_REQUEST_SCHEMA:
        raise ComputeJobError("UNSUPPORTED_SCHEMA", repr(body["schema"]))
    symbols, evaluate = body["symbols"], body["evaluate"]
    if (type(symbols) is not list or not 1 <= len(symbols) <= MAX_EXPERIMENT_SYMBOLS
            or any(type(s) is not str or not SYMBOL_RE.fullmatch(s) for s in symbols)
            or len(set(symbols)) != len(symbols)):
        raise ComputeJobError("INVALID_SYMBOLS", f"1..{MAX_EXPERIMENT_SYMBOLS} unique symbols")
    if type(evaluate) is not list or not evaluate or any(s not in symbols for s in evaluate):
        raise ComputeJobError("INVALID_SYMBOLS", "evaluate must be a non-empty subset of symbols")
    if type(body["spec"]) is not dict or type(body["protocol"]) is not dict:
        raise ComputeJobError("INVALID_REQUEST", "spec and protocol must be objects")
    if body["protocol"].get("reveal_holdout") or "reveal_holdout" in body["protocol"]:
        raise ComputeJobError("HOLDOUT_SEALED", "compute jobs never reveal the holdout")
    if body["timeframe"] not in TIMEFRAME_MS:
        raise ComputeJobError("INVALID_TIMEFRAME", repr(body["timeframe"]))
    if type(body["prior_attempts"]) is not int or body["prior_attempts"] < 0:
        raise ComputeJobError("INVALID_REQUEST", "prior_attempts")
    start_ms, end_ms = body["start_ms"], body["end_ms"]
    for v in (start_ms, end_ms):
        if type(v) is not int or not 0 <= v <= MAX_SAFE_INT:
            raise ComputeJobError("INVALID_WINDOW", "start_ms/end_ms must be integer milliseconds")
    if end_ms <= start_ms or start_ms % 60_000 or end_ms % 60_000:
        raise ComputeJobError("INVALID_WINDOW", "1m-aligned window with end_ms after start_ms")
    if (end_ms - start_ms) // 60_000 + 1 > MAX_ROWS:
        raise ComputeJobError("INVALID_WINDOW", "window exceeds the history row limit")
    try:
        canonical_json(body)
    except (TypeError, ValueError) as exc:
        raise ComputeJobError("INVALID_REQUEST", "request is not canonical JSON") from exc
    return json.loads(json.dumps(body))


def validate_any_submission(body):
    """Either request schema; returns (job_type, validated copy)."""
    if type(body) is dict and body.get("schema") == EXPERIMENT_REQUEST_SCHEMA:
        return EXPERIMENT_JOB_TYPE, validate_experiment_submission(body)
    return JOB_TYPE, validate_submission(body)


def build_request(job_id, body):
    request = validate_submission(body)
    request["job_id"] = str(job_id)
    return request


def payload_dict(value):
    """ml_jobs.payload as a dict (asyncpg returns jsonb as text without a codec)."""
    if value is None:
        return {}
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ComputeJobError("INVALID_PAYLOAD", "job payload must be a JSON object")
    return value


def job_request(job):
    """The stored request of a leased/listed job, re-validated."""
    request = payload_dict(job["payload"]).get("request")
    if type(request) is not dict or str(request.get("job_id")) != str(job["id"]):
        raise ComputeJobError("INVALID_PAYLOAD", "job request missing or job_id mismatch")
    body = {k: v for k, v in request.items() if k != "job_id"}
    job_type, _ = validate_any_submission(body)
    stored_type = job.get("job_type") if hasattr(job, "get") else None
    if stored_type is not None and stored_type != job_type:
        raise ComputeJobError("INVALID_PAYLOAD", "request schema does not match the job type")
    return request


# ------------------------------------------------------------- capability


_PROBE_LOCK = threading.Lock()
_PROBE = {"at": 0.0, "ready": False, "running": False, "python": None, "experiment": False}
HISTORY_MANIFEST_KEY = "history_manifest"
PROBE_TTL_SECONDS = 300
PROBE_GRACE_SECONDS = 30


def math_python():
    return str(settings.math_python or "").strip() or sys.executable


def _probe_command(python, command, timeout):
    try:
        done = subprocess.run([python, "-m", MATH_ENTRY, command, "--help"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        return done.returncode == 0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def probe_math_runtime(python=None, timeout=30):
    """Blocking: does ``<python> -m math_backtest run-job --help`` exit 0?

    The experiment command (``run-experiment``) is probed separately: a node
    with an older Math advertises only ``math.backtest.v1``."""
    python = python or math_python()
    ready = _probe_command(python, "run-job", timeout)
    experiment = ready and _probe_command(python, "run-experiment", timeout)
    with _PROBE_LOCK:
        _PROBE.update(at=time.monotonic(), ready=ready, running=False, python=python, experiment=experiment)
    return ready


def math_runtime_status():
    """Nonblocking capability for the heartbeat; refreshed by a background probe."""
    python = math_python()
    now = time.monotonic()
    with _PROBE_LOCK:
        same = _PROBE["python"] == python and _PROBE["at"]
        age = now - _PROBE["at"]
        fresh = same and age < PROBE_TTL_SECONDS
        if not fresh and not _PROBE["running"]:
            _PROBE["running"] = True
            try:
                threading.Thread(target=probe_math_runtime, args=(python,),
                                 name="grid-math-readiness", daemon=True).start()
            except RuntimeError:
                _PROBE["running"] = False
        # Fail closed: a result older than TTL + grace is not evidence, whether the
        # refresh is pending, still running or its thread could not start. The grace
        # (one probe timeout) keeps a healthy node from flapping during refresh.
        ready = bool(same and age < PROBE_TTL_SECONDS + PROBE_GRACE_SECONDS and _PROBE["ready"])
        experiment = ready and bool(_PROBE["experiment"])
    return {"ready": ready, "entry": MATH_ENTRY,
            "job_types": [JOB_TYPE] + ([EXPERIMENT_JOB_TYPE] if experiment else [])}


def node_has_math_runtime(node, job_type=JOB_TYPE):
    """Ready Math runtime; job types other than ``math.backtest.v1`` must also
    be listed in the node's advertised ``job_types``."""
    cap = node.get(CAPABILITY) if isinstance(node, dict) else None
    if not (isinstance(cap, dict) and cap.get("ready") is True):
        return False
    if job_type == JOB_TYPE:
        return True
    types = cap.get("job_types")
    return isinstance(types, list) and job_type in types


# ------------------------------------------------------- CONTROL database


def _uuid(job_id):
    try:
        return uuid.UUID(str(job_id))
    except (TypeError, ValueError):
        return None


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def public_job(row, has_result=False):
    payload = payload_dict(row["payload"])
    error = row["error"]
    return {"job_id": str(row["id"]), "job_type": row["job_type"], "status": row["status"],
            "error": error, "cancelled": bool(error) and str(error).startswith("CANCELLED"),
            "attempts": int(row["attempts"]), "max_attempts": int(row["max_attempts"]),
            "node_id": row["lease_owner"], "created_at": _iso(row["created_at"]),
            "started_at": _iso(row["started_at"]), "finished_at": _iso(row["finished_at"]),
            "request": payload.get("request"), "result_available": bool(has_result)}


_JOB_COLUMNS = ("id,job_type,payload,status,error,attempts,max_attempts,lease_owner,"
                "created_at,started_at,finished_at")
_HAS_RESULT = ("EXISTS(SELECT 1 FROM ml_artifacts a WHERE a.owner_job=j.id AND a.status='ACTIVE' "
               f"AND a.artifact_type='{RESULT_ARTIFACT_TYPE}') AS has_result")


async def submit_job(pool, body, priority=100):
    job_id = uuid.uuid4()
    request = build_request(job_id, body)
    payload = dict(WORKLOAD, request=request)
    await pool.execute("""INSERT INTO ml_jobs(id,job_type,payload,status,priority,max_attempts)
      VALUES($1,$2,$3::jsonb,'queued',$4,$5)""", job_id, JOB_TYPE, json.dumps(payload),
                       int(priority), MAX_ATTEMPTS)
    return await get_job(pool, job_id)


def batch_state(statuses):
    """One state for a batch from its parts' ``ml_jobs`` states."""
    if not statuses:
        return "unknown"
    if any(s in ACTIVE_STATES for s in statuses):
        return "running" if any(s != "queued" for s in statuses) else "queued"
    return "done" if all(s == "done" for s in statuses) else "failed"


async def insert_experiment_jobs(con, bodies, *, priority=150, group=None):
    """Queue ``math.experiment.v1`` jobs inside the caller's transaction.

    Returns the job ids in order. ``group`` (a dict) is stored as the
    payload's ``batch`` so the existing batch view shows a campaign's jobs."""
    ids = []
    for index, body in enumerate(bodies):
        validate_experiment_submission(body)
        job_id = uuid.uuid4()
        request = dict(json.loads(json.dumps(body)), job_id=str(job_id))
        payload = dict(WORKLOAD, request=request)
        if group is not None:
            payload["batch"] = dict(group, index=index, size=len(bodies))
        await con.execute("""INSERT INTO ml_jobs(id,job_type,payload,status,priority,max_attempts)
          VALUES($1,$2,$3::jsonb,'queued',$4,$5)""", job_id, EXPERIMENT_JOB_TYPE, json.dumps(payload),
                          int(priority), MAX_ATTEMPTS)
        ids.append(job_id)
    return ids


async def submit_batch(pool, body, priority=100):
    """One job per symbol of ``body``, all in one transaction; returns the batch."""
    validate_submission(body)
    batch_id = uuid.uuid4()
    symbols = list(body["symbols"])
    async with pool.acquire() as c:
        async with c.transaction():
            for index, symbol in enumerate(symbols):
                job_id = uuid.uuid4()
                request = build_request(job_id, dict(body, symbols=[symbol]))
                payload = dict(WORKLOAD, request=request,
                               batch={"id": str(batch_id), "index": index, "size": len(symbols)})
                await c.execute("""INSERT INTO ml_jobs(id,job_type,payload,status,priority,max_attempts)
                  VALUES($1,$2,$3::jsonb,'queued',$4,$5)""", job_id, JOB_TYPE,
                                json.dumps(payload), int(priority), MAX_ATTEMPTS)
    return await get_batch(pool, batch_id)


async def get_batch(pool, batch_id):
    bid = _uuid(batch_id)
    if bid is None:
        return None
    rows = await pool.fetch(f"""SELECT {_JOB_COLUMNS},{_HAS_RESULT} FROM ml_jobs j
      WHERE job_type=ANY($1::text[]) AND payload->'batch'->>'id'=$2
      ORDER BY (payload->'batch'->>'index')::int""", list(COMPUTE_JOB_TYPES), str(bid))
    if not rows:
        return None
    jobs = [public_job(r, r["has_result"]) for r in rows]
    counts = {}
    for job in jobs:
        counts[job["status"]] = counts.get(job["status"], 0) + 1
    nodes = sorted({j["node_id"] for j in jobs if j["node_id"]})
    return {"batch_id": str(bid), "state": batch_state([j["status"] for j in jobs]),
            "size": len(jobs), "counts": counts, "nodes": nodes, "jobs": jobs}


async def list_jobs(pool, limit=50):
    limit = max(1, min(500, int(limit)))
    rows = await pool.fetch(f"""SELECT {_JOB_COLUMNS},{_HAS_RESULT} FROM ml_jobs j
      WHERE job_type=ANY($1::text[]) ORDER BY created_at DESC,id LIMIT $2""",
                            list(COMPUTE_JOB_TYPES), limit)
    return [public_job(r, r["has_result"]) for r in rows]


async def get_job(pool, job_id):
    jid = _uuid(job_id)
    if jid is None:
        return None
    row = await pool.fetchrow(f"""SELECT {_JOB_COLUMNS},{_HAS_RESULT} FROM ml_jobs j
      WHERE id=$1 AND job_type=ANY($2::text[])""", jid, list(COMPUTE_JOB_TYPES))
    return public_job(row, row["has_result"]) if row else None


async def is_compute_job(pool, job_id):
    jid = _uuid(job_id)
    if jid is None:
        return False
    return bool(await pool.fetchval("SELECT job_type=ANY($2::text[]) FROM ml_jobs WHERE id=$1",
                                    jid, list(COMPUTE_JOB_TYPES)))


async def cancel_job(pool, job_id):
    """Cancel a queued/assigned/running job. Returns the job, ``None`` if
    unknown, or ``False`` if it is already terminal. A running holder loses
    its lease on its next renewal and its Math process is terminated."""
    jid = _uuid(job_id)
    if jid is None:
        return None
    async with pool.acquire() as c:
        async with c.transaction():
            row = await c.fetchrow("""SELECT status FROM ml_jobs WHERE id=$1
              AND job_type=ANY($2::text[]) FOR UPDATE""", jid, list(COMPUTE_JOB_TYPES))
            if not row:
                return None
            if row["status"] not in ACTIVE_STATES:
                return False
            await c.execute("""UPDATE ml_jobs SET status='failed',finished_at=clock_timestamp(),
              lease_until=NULL,error='CANCELLED: by operator' WHERE id=$1""", jid)
            await c.execute("DELETE FROM ml_resource_reservations WHERE job_id=$1", jid)
    return await get_job(pool, jid)


async def result_document(pool, store, job_id):
    """Exact ``result.json`` bytes of a finalized job, or ``None``."""
    jid = _uuid(job_id)
    if jid is None:
        return None
    row = await pool.fetchrow("""SELECT storage_uri,metadata FROM ml_artifacts
      WHERE owner_job=$1 AND status='ACTIVE' AND artifact_type=$2
      ORDER BY created_at DESC LIMIT 1""", jid, RESULT_ARTIFACT_TYPE)
    if not row:
        return None
    meta = payload_dict(row["metadata"])
    data = store.path_for_uri(row["storage_uri"]).read_bytes()
    if sha256_hex(data) != meta.get("sha256"):
        raise ComputeJobError("RESULT_INTEGRITY", "stored result sha256 mismatch")
    return data


async def leased_request(pool, job_id, node_id, generation):
    """Request of a running compute job held by (node_id, generation), else None."""
    jid = _uuid(job_id)
    if jid is None:
        return None
    row = await pool.fetchrow("""SELECT id,payload FROM ml_jobs WHERE id=$1 AND lease_owner=$2
      AND lease_generation=$3 AND status='running' AND lease_until>=clock_timestamp()
      AND job_type=ANY($4::text[])""", jid, str(node_id), int(generation), list(COMPUTE_JOB_TYPES))
    return job_request(row) if row else None


async def history_for_lease(pool, job_id, node_id, generation, symbol):
    """History bytes for one symbol of a leased job; None when the lease is stale."""
    request = await leased_request(pool, job_id, node_id, generation)
    if request is None:
        return None
    if symbol not in request["symbols"]:
        raise ComputeJobError("UNKNOWN_SYMBOL", symbol)
    data, sha = await market_history_bytes(pool, symbol, request["start_ms"], request["end_ms"])
    pinned = await _pin_history(pool, job_id, node_id, generation, symbol, sha)
    if pinned is None:
        return None
    if pinned != sha:
        # The job's input identity is the first served history. A retry after the
        # stored rows changed must not silently compute on different input: refuse
        # the job (typed, terminal); the operator resubmits it as a new job.
        refused = await _refuse_job(pool, job_id, node_id, generation,
                                    f"HISTORY_CHANGED: {symbol} history differs from the pinned "
                                    "input of this job; resubmit as a new job")
        if not refused:
            return None
        raise ComputeJobError("HISTORY_CHANGED", symbol)
    return data, sha


def history_manifest(job):
    """``{symbol: sha256}`` of the history first served for this job (pinned input)."""
    manifest = payload_dict(job["payload"]).get(HISTORY_MANIFEST_KEY) or {}
    if type(manifest) is not dict or any(type(v) is not str or not _HEX64.fullmatch(v)
                                         for v in manifest.values()):
        raise ComputeJobError("INVALID_PAYLOAD", "history manifest malformed")
    return manifest


async def _pin_history(pool, job_id, node_id, generation, symbol, sha):
    """Pin ``sha`` as the job's input for ``symbol`` unless already pinned; return the pin."""
    jid = _uuid(job_id)
    async with pool.acquire() as c:
        async with c.transaction():
            row = await c.fetchrow("""SELECT id,payload FROM ml_jobs WHERE id=$1 AND lease_owner=$2
              AND lease_generation=$3 AND status='running' AND lease_until>=clock_timestamp()
              AND job_type=ANY($4::text[]) FOR UPDATE""", jid, str(node_id), int(generation),
                                   list(COMPUTE_JOB_TYPES))
            if not row:
                return None
            payload = payload_dict(row["payload"])
            manifest = history_manifest(row)
            if symbol not in manifest:
                manifest = {**manifest, symbol: sha}
                payload[HISTORY_MANIFEST_KEY] = manifest
                await c.execute("UPDATE ml_jobs SET payload=$2::jsonb WHERE id=$1", jid,
                                json.dumps(payload, sort_keys=True))
            return manifest[symbol]


async def _refuse_job(pool, job_id, node_id, generation, error):
    """Fenced terminal refusal of a leased compute job."""
    jid = _uuid(job_id)
    async with pool.acquire() as c:
        async with c.transaction():
            done = await c.execute("""UPDATE ml_jobs SET status='failed',finished_at=clock_timestamp(),
              lease_until=NULL,error=$4 WHERE id=$1 AND lease_owner=$2 AND lease_generation=$3
              AND status='running' AND lease_until>=clock_timestamp()
              AND job_type=ANY($5::text[])""", jid, str(node_id),
                                   int(generation), error[:4000], list(COMPUTE_JOB_TYPES))
            if done.endswith(" 1"):
                await c.execute("DELETE FROM ml_resource_reservations WHERE job_id=$1", jid)
                return True
            return False


async def compute_lease_valid(pool, job_id, node_id, generation):
    """Admission for a result upload: a running compute job held by (node, generation)."""
    jid = _uuid(job_id)
    if jid is None:
        return False
    row = await pool.fetchrow("""SELECT job_type FROM ml_jobs WHERE id=$1 AND lease_owner=$2
      AND lease_generation=$3 AND status='running' AND lease_until>=clock_timestamp()""",
                              jid, str(node_id), int(generation))
    # The kind is compared here, not only in SQL: any other leased kind
    # (train, DataFirst) is never admitted to the compute result path.
    return row is not None and row.get("job_type") in COMPUTE_JOB_TYPES


async def register_result_artifact(pool, job_id, node_id, generation, saved):
    """Record an uploaded ``result.json`` for a leased compute job (fenced), or ``None``.

    The training artifact path is restricted to ``train`` jobs; compute results
    have their own fenced registration. The row stays an upload until
    ``finalize_math_job`` verifies it and marks it the job's result.
    """
    jid = _uuid(job_id)
    if jid is None:
        return None
    async with pool.acquire() as c:
        async with c.transaction():
            row = await c.fetchrow("""SELECT id FROM ml_jobs WHERE id=$1 AND lease_owner=$2
              AND lease_generation=$3 AND status='running' AND lease_until>=clock_timestamp()
              AND job_type=ANY($4::text[]) FOR UPDATE""", jid, str(node_id), int(generation),
                                   list(COMPUTE_JOB_TYPES))
            if not row:
                return None
            await c.execute("""INSERT INTO ml_artifacts
              (id,artifact_type,owner_job,storage_uri,bytes,status,reusable,expires_at,metadata)
              VALUES($1,$2,$3,$4,$5,'ACTIVE',false,now()+interval '1 hour',$6::jsonb)""",
                            saved["id"], UPLOAD_ARTIFACT_TYPE, jid, saved["storage_uri"],
                            saved["bytes"], json.dumps({"sha256": saved["sha256"], "node_id": str(node_id),
                                                        "lease_generation": int(generation)}))
    return {"artifact_id": str(saved["id"]), "sha256": saved["sha256"]}


def validate_result(data, request, history_sha256=None, returncode=None):
    """Check Math's ``result.json`` against the contract and this job's inputs."""
    try:
        result = json.loads(data)
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise ComputeJobError("RESULT_INVALID", "result.json is not JSON") from exc
    if type(result) is not dict or set(result) != _RESULT_KEYS:
        raise ComputeJobError("RESULT_INVALID", "result keys do not match the contract")
    expected_schema = (EXPERIMENT_RESULT_SCHEMA if request.get("schema") == EXPERIMENT_REQUEST_SCHEMA
                       else RESULT_SCHEMA)
    if result["schema"] != expected_schema:
        raise ComputeJobError("RESULT_INVALID", "unsupported result schema")
    if result["job_id"] != request["job_id"]:
        raise ComputeJobError("RESULT_INVALID", "job_id mismatch")
    if result["execution_authority"] is not False or result["trading_authorized"] is not False:
        raise ComputeJobError("RESULT_INVALID", "result claims execution/trading authority")
    if result["status"] not in ("COMPLETED", "FAILED"):
        raise ComputeJobError("RESULT_INVALID", "unknown result status")
    if result["status"] == "COMPLETED" and result["error"] is not None:
        raise ComputeJobError("RESULT_INVALID", "COMPLETED result carries an error")
    if result["status"] == "FAILED" and (type(result["error"]) is not str or not result["error"]):
        raise ComputeJobError("RESULT_INVALID", "FAILED result needs an error code")
    if returncode is not None:
        expected = "COMPLETED" if returncode == EXIT_COMPLETED else "FAILED"
        if result["status"] != expected:
            raise ComputeJobError("RESULT_INVALID", f"exit {returncode} with status {result['status']}")
    if result["request_sha256"] != sha256_hex(canonical_json(request)):
        raise ComputeJobError("RESULT_INVALID", "request_sha256 does not match the request")
    hashes = result["history_sha256"]
    if type(hashes) is not dict or any(type(v) is not str or not _HEX64.fullmatch(v)
                                       for v in hashes.values()):
        raise ComputeJobError("RESULT_INVALID", "history_sha256 malformed")
    if result["status"] == "COMPLETED" and set(hashes) != set(request["symbols"]):
        raise ComputeJobError("RESULT_INVALID", "history_sha256 symbols mismatch")
    if history_sha256 is not None:
        for symbol, digest in hashes.items():
            if history_sha256.get(symbol) != digest:
                raise ComputeJobError("RESULT_INVALID", f"history_sha256 mismatch for {symbol}")
    if type(result["trades"]) is not int or result["trades"] < 0 or type(result["metrics"]) is not dict:
        raise ComputeJobError("RESULT_INVALID", "metrics/trades malformed")
    if type(result["math_version"]) is not str:
        raise ComputeJobError("RESULT_INVALID", "math_version malformed")
    return result


# One bound for a compute result: the HTTP upload route, the node runner and
# the finalizer all refuse anything larger (no unbounded reads of result.json).
MAX_RESULT_BYTES = 16 * 1024 * 1024


class _LeaseExpiredAtFinalize(Exception):
    """Internal: roll back the finalize transaction and report a stale lease."""


def _read_result_bounded(path, limit=None):
    limit = MAX_RESULT_BYTES if limit is None else limit
    with open(path, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ComputeJobError("RESULT_INVALID", "result.json exceeds the size limit")
    return data


async def finalize_math_job(pool, store, job_id, node_id, generation, artifact_id):
    """Fenced finalize: verify the uploaded result and set ``done``/``failed``.

    Returns ``None`` when the lease or artifact is stale (HTTP 409); raises
    ``ComputeJobError`` for a result that breaks the contract (the job then
    stays leased and is retried after lease expiry).
    """
    jid, aid = _uuid(job_id), _uuid(artifact_id)
    if jid is None or aid is None:
        return None
    try:
        return await _finalize_math_job(pool, store, jid, node_id, generation, aid)
    except _LeaseExpiredAtFinalize:
        return None


async def _finalize_math_job(pool, store, jid, node_id, generation, aid):
    async with pool.acquire() as c:
        async with c.transaction():
            job = await c.fetchrow("""SELECT id,payload FROM ml_jobs WHERE id=$1 AND lease_owner=$2
              AND lease_generation=$3 AND status='running' AND lease_until>=clock_timestamp()
              AND job_type=ANY($4::text[]) FOR UPDATE""", jid, str(node_id), int(generation),
                                   list(COMPUTE_JOB_TYPES))
            if not job:
                return None
            art = await c.fetchrow("""SELECT storage_uri,metadata FROM ml_artifacts WHERE id=$1
              AND owner_job=$2 AND status='ACTIVE' AND artifact_type=$3 FOR UPDATE""", aid, jid,
                                   UPLOAD_ARTIFACT_TYPE)
            if not art:
                return None
            # Provenance: only an upload made under THIS lease (node + generation)
            # can finalize it. An artifact from an earlier holder or generation,
            # or one already finalized, is stale even with current credentials.
            meta = payload_dict(art["metadata"])
            if meta.get("node_id") != str(node_id) or meta.get("lease_generation") != int(generation):
                return None
            request = job_request(job)
            data = _read_result_bounded(store.path_for_uri(art["storage_uri"]))
            sha = sha256_hex(data)
            if sha != meta.get("sha256"):
                raise ComputeJobError("RESULT_INTEGRITY", "artifact sha256 mismatch")
            manifest = history_manifest(job)
            result = validate_result(data, request, manifest)
            if result["status"] == "COMPLETED" and set(manifest) != set(request["symbols"]):
                raise ComputeJobError("RESULT_INVALID", "history was not served for every symbol")
            status = "done" if result["status"] == "COMPLETED" else "failed"
            error = None if status == "done" else f"MATH_REFUSED: {result['error']}"[:4000]
            await c.execute("""UPDATE ml_artifacts SET artifact_type=$2,reusable=true,
              expires_at=NULL,last_used_at=clock_timestamp() WHERE id=$1""", aid,
                            RESULT_ARTIFACT_TYPE)
            # Re-check expiry at the write: verification can outlast the lease
            # taken at the initial fenced SELECT. Expired -> roll back, stale.
            done = await c.execute("""UPDATE ml_jobs SET status=$4,finished_at=clock_timestamp(),
              lease_until=NULL,error=$5 WHERE id=$1 AND lease_owner=$2 AND lease_generation=$3
              AND status='running' AND lease_until>=clock_timestamp()""",
                                   jid, str(node_id), int(generation), status, error)
            if not done.endswith(" 1"):
                raise _LeaseExpiredAtFinalize()
            await c.execute("DELETE FROM ml_resource_reservations WHERE job_id=$1", jid)
    return {"job_id": str(jid), "status": status, "result_status": result["status"],
            "error": result["error"], "result_sha256": sha}


# ------------------------------------------------------------ node runner


def _workspace_root():
    from .ml_agent_worker import _workspace_root as root
    return root()


def math_argv(python, workdir, job_type=JOB_TYPE):
    workdir = pathlib.Path(workdir)
    command = "run-experiment" if job_type == EXPERIMENT_JOB_TYPE else "run-job"
    return [str(python), "-m", MATH_ENTRY, command,
            "--request", str(workdir / "request.json"),
            "--history-dir", str(workdir / "history"),
            "--result", str(workdir / "result.json")]


def _limits(request_payload):
    timeout = int(settings.math_job_timeout_seconds)
    ram = int(settings.math_job_ram_limit_mb)
    if timeout <= 0 or ram <= 0:
        raise ValueError("math job resource configuration must be positive")
    timeout = min(timeout, max(1, int(request_payload.get("timeout_seconds", timeout))))
    ram = min(ram, max(64, int(request_payload.get("ram_limit_mb", ram))))
    return timeout, ram


def _check_history(data, symbol, request):
    try:
        doc = json.loads(data)
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise ComputeJobError("HISTORY_INVALID", symbol) from exc
    if (type(doc) is not dict or doc.get("schema") not in MARKET_HISTORY_SCHEMAS
            or doc.get("symbol") != symbol or doc.get("start_ms") != request["start_ms"]
            or doc.get("end_ms") != request["end_ms"]):
        raise ComputeJobError("HISTORY_INVALID", symbol)
    if canonical_json(doc) != bytes(data):
        raise ComputeJobError("HISTORY_INVALID", f"{symbol} is not canonical JSON")


async def run_math_job(job, fetch_history, lease_runner, *, python=None, workspace_root=None,
                       env=None):
    """Run one leased ``math.backtest.v1`` job; return (result bytes, result dict).

    ``fetch_history(symbol)`` returns canonical history bytes (``None`` = lease
    lost). ``lease_runner(work)`` runs the coroutine factory while renewing the
    job lease and cancels it when the lease is lost. Raises on crash/timeout,
    which leaves recovery to lease expiry (requeue on another node).
    """
    from .ml_process_supervisor import run_supervised_process
    if job.get("job_type") not in COMPUTE_JOB_TYPES:
        raise ComputeJobError("UNSUPPORTED_JOB", str(job.get("job_type")))
    payload = payload_dict(job.get("payload"))
    request = job_request(job)
    timeout, ram = _limits(payload)
    root = pathlib.Path(workspace_root) if workspace_root else _workspace_root()
    root.mkdir(parents=True, exist_ok=True)
    # mkdtemp: new directory, unique name, owner-only permissions.
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="job-math-", dir=str(root)))
    try:
        (workdir / "request.json").write_bytes(canonical_json(request))
        history_dir = workdir / "history"
        history_dir.mkdir()
        hashes = {}
        argv = math_argv(python or math_python(), workdir, job["job_type"])

        async def work():
            # History transfer runs under the same lease supervision as Math:
            # the lease is renewed (and the work cancelled on loss) while a
            # large multi-symbol history is fetched, not only while Math runs.
            for symbol in request["symbols"]:
                data = await fetch_history(symbol)
                if data is None:
                    raise RuntimeError("compute job lease lost during history transfer")
                _check_history(data, symbol, request)
                (history_dir / f"{symbol}.json").write_bytes(data)
                hashes[symbol] = sha256_hex(data)
            return await run_supervised_process(
                argv, timeout_seconds=timeout, ram_limit_mb=ram, poll_seconds=.2,
                grace_seconds=5, env=dict(env if env is not None else os.environ),
                cwd=str(workdir), accept_returncodes=(EXIT_COMPLETED, EXIT_REFUSED),
                with_returncode=True)
        returncode, _ = await lease_runner(work)
        result_path = workdir / "result.json"
        if not result_path.is_file():
            raise ComputeJobError("RESULT_MISSING", f"Math exited {returncode} without result.json")
        data = _read_result_bounded(result_path)
        result = validate_result(data, request, hashes, returncode)
        return data, result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def execute_remote_math_job(client, job, *, python=None, workspace_root=None,
                                  renew_every=30, env=None):
    """DB-less agent path: history and upload through CONTROL's HTTP API."""
    from .ml_remote_lease import run_remote_lease

    async def lease_runner(work):
        return await run_remote_lease(client, job, work, renew_every=renew_every)

    data, _ = await run_math_job(job, lambda symbol: client.math_history(job, symbol),
                                 lease_runner, python=python, workspace_root=workspace_root, env=env)
    if await client.renew(job) is None:
        raise RuntimeError("compute job lease lost before result upload")
    uploaded = await client.artifact(job, data, sha256_hex(data))
    if uploaded is None:
        raise RuntimeError("compute job lease lost during result upload")
    final = await client.finalize(job, uploaded["artifact_id"], {"result_sha256": sha256_hex(data)})
    if final is None:
        raise RuntimeError("compute job lease lost before finalize")
    return final


async def execute_local_math_job(pool, job, node_id, store, *, python=None, workspace_root=None,
                                 lease_seconds=120, renew_every=30, env=None):
    """DB-attached worker path (``ml_compute_worker``): same runner, direct DB."""
    from .ml_worker_protocol import run_with_lease
    generation = int(job["lease_generation"])

    async def fetch(symbol):
        out = await history_for_lease(pool, job["id"], node_id, generation, symbol)
        return None if out is None else out[0]

    async def lease_runner(work):
        return await run_with_lease(pool, job, node_id, work, lease_seconds=lease_seconds,
                                    renew_every=renew_every)

    data, _ = await run_math_job(dict(job), fetch, lease_runner, python=python,
                                 workspace_root=workspace_root, env=env)
    saved = store.put_bytes(data)
    registered = await register_result_artifact(pool, job["id"], node_id, generation, saved)
    if registered is None:
        store.delete_uri(saved["storage_uri"])
        raise RuntimeError("compute job lease lost before result upload")
    final = await finalize_math_job(pool, store, job["id"], node_id, generation,
                                    registered["artifact_id"])
    if final is None:
        raise RuntimeError("compute job lease lost before finalize")
    return final


# ------------------------------------------------------------------- HTTP


def build_router(pool_getter, auth, node_auth, store_factory, read_auth=None, operator_auth=None):
    """Routes for Terminan (``x-grid-token``) and for leased nodes (history).

    ``auth`` is the admin check; ``read_auth`` guards the GET views and
    ``operator_auth`` Terminan's submit/cancel buttons (both default to
    ``auth``). Batches stay admin-only: Terminan does not submit them.
    """
    read_auth = read_auth or auth
    operator_auth = operator_auth or auth
    from fastapi import APIRouter, Header, HTTPException, Request, Response

    router = APIRouter()

    def refused(exc, status=400):
        return HTTPException(status, {"code": exc.code, "message": str(exc)})

    @router.get("/compute/jobs")
    async def compute_jobs(limit: int = 50, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        return {"jobs": await list_jobs(pool_getter(), limit)}

    @router.post("/compute/jobs")
    async def create_compute_job(request: Request, x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        try:
            body = json.loads(await request.body())
        except (TypeError, ValueError) as exc:
            raise refused(ComputeJobError("INVALID_JSON", "body is not JSON")) from exc
        try:
            validate_submission(body)
        except ComputeJobError as exc:
            raise refused(exc)
        job = await submit_job(pool_getter(), body)
        return {"job_id": job["job_id"], "status": job["status"], "job": job}

    @router.post("/compute/batches")
    async def create_compute_batch(request: Request, x_grid_token: str = Header(default="")):
        auth(x_grid_token)
        try:
            body = json.loads(await request.body())
        except (TypeError, ValueError) as exc:
            raise refused(ComputeJobError("INVALID_JSON", "body is not JSON")) from exc
        try:
            return await submit_batch(pool_getter(), body)
        except ComputeJobError as exc:
            raise refused(exc)

    @router.get("/compute/batches/{batch_id}")
    async def compute_batch(batch_id: str, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        batch = await get_batch(pool_getter(), batch_id)
        if batch is None:
            raise HTTPException(404, "unknown compute batch")
        return batch

    @router.get("/compute/jobs/{job_id}")
    async def compute_job(job_id: str, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        job = await get_job(pool_getter(), job_id)
        if job is None:
            raise HTTPException(404, "unknown compute job")
        return job

    @router.post("/compute/jobs/{job_id}/cancel")
    async def cancel_compute_job(job_id: str, x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        job = await cancel_job(pool_getter(), job_id)
        if job is None:
            raise HTTPException(404, "unknown compute job")
        if job is False:
            raise HTTPException(409, "compute job already finished")
        return job

    @router.get("/compute/jobs/{job_id}/result")
    async def compute_job_result(job_id: str, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        job = await get_job(pool_getter(), job_id)
        if job is None:
            raise HTTPException(404, "unknown compute job")
        data = await result_document(pool_getter(), store_factory(), job_id)
        if data is None:
            raise HTTPException(409 if job["status"] in ACTIVE_STATES else 404,
                                "compute job has no result")
        return Response(content=data, media_type="application/json",
                        headers={"x-content-sha256": sha256_hex(data)})

    @router.get("/ml/jobs/{job_id}/math/history/{symbol}")
    async def compute_job_history(job_id: str, symbol: str, node_id: str, lease_generation: int,
                                  x_grid_token: str = Header(default=""),
                                  x_node_credential: str = Header(default="")):
        await node_auth(node_id, x_node_credential, x_grid_token)
        try:
            out = await history_for_lease(pool_getter(), job_id, node_id, lease_generation, symbol)
        except (ComputeJobError, HistoryError) as exc:
            raise refused(exc, 422)
        if out is None:
            raise HTTPException(409, "stale compute job lease")
        data, sha = out
        return Response(content=data, media_type="application/json",
                        headers={"x-content-sha256": sha})

    return router
