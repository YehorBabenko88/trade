"""Research experiments: StrategySpec x stored history x protocol, stored once.

Grid owns the data, the queue and the storage; Math owns every computation
(``market_compute_api``: ``strategy_spec``, ``run_strategy_experiment``). An
experiment answers one question with the strict protocol of
``math_backtest.research.experiment_protocol``: does this hypothesis make
money after costs, out of sample, against baselines at matched risk, once the
search over its parameters is accounted for?

Identity and idempotency
    ``experiment_id = sha256(canonical [spec_sha256, data_version,
    protocol_version, cost_model, normalized_protocol])``; ``data_version`` holds the symbols, the
    timeframe, the closed window and its holdout boundary. Creating the same
    experiment twice returns the stored row (``ON CONFLICT DO NOTHING``).

Fencing (same pattern as ``scientific_simulation_runs.attempt_id`` and the
archive claims)
    A worker claims a QUEUED (or abandoned RUNNING) row by writing a fresh
    ``attempt_id``. The result, its attempts and the DONE status are written
    in ONE transaction that first re-reads the row ``FOR UPDATE`` with
    ``status='RUNNING' AND attempt_id=<mine>``. A retried orchestrator node or a
    reclaimed worker therefore cannot publish twice or mix attempts.

Holdout
    Development runs never compute the final holdout (Math drops its bars). A
    reveal is an explicit operator action, recorded append-only in
    ``research_holdout_reveals``. Afterwards no experiment of the same lineage
    may be created unless its own holdout starts after every revealed holdout
    of that lineage (``LINEAGE_HOLDOUT_REVEALED``); a race that slips through
    is marked ``contaminated`` at reveal and can never be HOLDOUT_PASSED. Read
    routes (planners, Terminan, LLM tooling) never return holdout numbers or
    the holdout verdict; only operator routes do.

Attempt ledger
    ``research_attempts`` is append-only: every evaluated parameter set (also
    failed ones), every recorded LLM/planner proposal. The count of distinct
    configurations of a lineage feeds the Deflated Sharpe Ratio of the next
    experiment of that lineage.

No order, exchange or trading path exists here: every row carries
``trading_authorized=false``, ``execution_authority=false``, ``qualified=false``
(CHECK constraints).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid

from .compute_history import build_market_history, canonical_json, dt_of

log = logging.getLogger("research_experiments")

PROTOCOL_VERSION = "math.experiment.protocol.v1"
REQUEST_SCHEMA = "math.experiment.request.v1"
SPEC_REQUEST_SCHEMA = "math.strategy.spec.request.v1"
VERDICTS = ("INSUFFICIENT_DATA", "REJECTED", "OOS_RESEARCH_CANDIDATE", "HOLDOUT_PASSED")
TIMEFRAME_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
                "1h": 3_600_000, "4h": 14_400_000}
HEX64 = re.compile(r"^[0-9a-f]{64}$")
SYMBOL = re.compile(r"^[A-Z0-9]{2,30}$")
RECLAIM_AFTER = "2 hours"
MAX_EXPERIMENTS_PER_LINEAGE = 256
MAX_ATTEMPTS_PER_RUN = 20_000
MAX_EXTERNAL_ATTEMPTS_PER_CALL = 256
MAX_WINDOW_MINUTES = 400_000        # in-process (CONTROL) experiments; campaigns use compute jobs
MAX_BOOK_ROWS = 5_000
BOOK_WINDOW_MS = 3 * 86_400_000     # stored snapshots are kept ~14 days; sample the last 3
EXTERNAL_KINDS = ("llm_proposal", "planner_proposal", "manual")
AUTHORITY = {"trading_authorized": False, "execution_authority": False, "qualified": False}

SCHEMA = [
"""CREATE TABLE IF NOT EXISTS research_experiments(
experiment_id text PRIMARY KEY CHECK(experiment_id ~ '^[0-9a-f]{64}$'),
spec_sha256 text NOT NULL CHECK(spec_sha256 ~ '^[0-9a-f]{64}$'),
lineage_sha256 text NOT NULL CHECK(lineage_sha256 ~ '^[0-9a-f]{64}$'),
spec jsonb NOT NULL, data_version jsonb NOT NULL, protocol jsonb NOT NULL,
protocol_version text NOT NULL, cost_model jsonb NOT NULL,
hypothesis_id uuid, source text NOT NULL CHECK(source IN('api','simulation-gate','campaign')),
status text NOT NULL DEFAULT 'QUEUED' CHECK(status IN('QUEUED','RUNNING','DONE','FAILED')),
attempt_id uuid, started_at timestamptz, completed_at timestamptz, error text,
verdict text CHECK(verdict IS NULL OR verdict IN('INSUFFICIENT_DATA','REJECTED','OOS_RESEARCH_CANDIDATE','HOLDOUT_PASSED')),
dev_verdict text CHECK(dev_verdict IS NULL OR dev_verdict IN('INSUFFICIENT_DATA','REJECTED','OOS_RESEARCH_CANDIDATE')),
result jsonb, result_sha256 text,
holdout_state text NOT NULL DEFAULT 'SEALED' CHECK(holdout_state IN('SEALED','REVEALED')),
holdout_result jsonb, contaminated boolean NOT NULL DEFAULT false, contamination_reason text,
cpu_seconds double precision, evaluations integer, cpu_seconds_per_evaluation double precision,
trading_authorized boolean NOT NULL DEFAULT false CHECK(NOT trading_authorized),
execution_authority boolean NOT NULL DEFAULT false CHECK(NOT execution_authority),
qualified boolean NOT NULL DEFAULT false CHECK(NOT qualified),
created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now())""",
"CREATE INDEX IF NOT EXISTS research_experiments_lineage_idx ON research_experiments(lineage_sha256,created_at)",
"CREATE INDEX IF NOT EXISTS research_experiments_queue_idx ON research_experiments(status,created_at)",
"CREATE INDEX IF NOT EXISTS research_experiments_hypothesis_idx ON research_experiments(hypothesis_id) WHERE hypothesis_id IS NOT NULL",
"""CREATE TABLE IF NOT EXISTS research_attempts(
id bigserial PRIMARY KEY,
experiment_id text REFERENCES research_experiments(experiment_id),
lineage_sha256 text NOT NULL CHECK(lineage_sha256 ~ '^[0-9a-f]{64}$'),
run_attempt_id uuid NOT NULL, attempt_no integer NOT NULL CHECK(attempt_no>0),
kind text NOT NULL CHECK(kind IN('search','llm_proposal','planner_proposal','manual')),
fold integer, variant text, params jsonb NOT NULL DEFAULT '{}'::jsonb,
objective double precision, status text NOT NULL, error text, cpu_seconds double precision,
source text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
UNIQUE(lineage_sha256,run_attempt_id,attempt_no))""",
"CREATE INDEX IF NOT EXISTS research_attempts_lineage_idx ON research_attempts(lineage_sha256,kind)",
"CREATE INDEX IF NOT EXISTS research_attempts_experiment_idx ON research_attempts(experiment_id,attempt_no)",
"""CREATE TABLE IF NOT EXISTS research_holdout_reveals(
id bigserial PRIMARY KEY,
experiment_id text NOT NULL UNIQUE REFERENCES research_experiments(experiment_id),
lineage_sha256 text NOT NULL, spec_sha256 text NOT NULL,
holdout_start_ms bigint NOT NULL, holdout_end_ms bigint NOT NULL,
revealed_by text NOT NULL, reason text, contaminated boolean NOT NULL,
result_sha256 text NOT NULL, revealed_at timestamptz NOT NULL DEFAULT now())""",
"CREATE INDEX IF NOT EXISTS research_holdout_reveals_lineage_idx ON research_holdout_reveals(lineage_sha256,holdout_end_ms)",
# The attempt ledger and the reveal log are evidence for multiple-testing
# correction and holdout discipline: never rewritten.
"""CREATE OR REPLACE FUNCTION research_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'research attempts and holdout reveals are append-only'; END $$""",
"""CREATE TRIGGER research_attempts_append_only BEFORE UPDATE OR DELETE ON research_attempts
FOR EACH ROW EXECUTE FUNCTION research_append_only()""",
"""CREATE TRIGGER research_holdout_reveals_append_only BEFORE UPDATE OR DELETE ON research_holdout_reveals
FOR EACH ROW EXECUTE FUNCTION research_append_only()""",
# A revealed holdout is never re-sealed and an experiment's identity never changes.
"""CREATE OR REPLACE FUNCTION research_experiment_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.spec IS DISTINCT FROM OLD.spec OR NEW.spec_sha256<>OLD.spec_sha256
     OR NEW.lineage_sha256<>OLD.lineage_sha256 OR NEW.data_version IS DISTINCT FROM OLD.data_version
     OR NEW.protocol IS DISTINCT FROM OLD.protocol OR NEW.cost_model IS DISTINCT FROM OLD.cost_model THEN
    RAISE EXCEPTION 'research experiment identity is immutable';
  END IF;
  IF OLD.holdout_state='REVEALED' AND NEW.holdout_state<>'REVEALED' THEN
    RAISE EXCEPTION 'a revealed holdout cannot be sealed again';
  END IF;
  IF OLD.contaminated AND NOT NEW.contaminated THEN
    RAISE EXCEPTION 'contamination cannot be cleared';
  END IF;
  RETURN NEW;
END $$""",
"""CREATE TRIGGER research_experiments_guard BEFORE UPDATE ON research_experiments
FOR EACH ROW EXECUTE FUNCTION research_experiment_guard()""",
]


class ExperimentRefused(Exception):
    """A well-formed request refused by the protocol rules; ``code`` is stable."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def sha256_hex(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def experiment_id(spec_sha256, data_version, protocol_version, cost_model, *, protocol=None):
    identity = [spec_sha256, data_version, protocol_version, cost_model]
    if protocol is not None:
        identity.append(protocol)
    return sha256_hex(identity)


def _json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _dumps(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


# ------------------------------------------------------------------ Math (in-process)

def _math():
    import market_compute_api
    return market_compute_api


def normalize_spec(spec=None, *, hypothesis=None, symbols=(), peer_symbol=None):
    """Math-normalized spec document + sha/lineage (raises ExperimentRefused)."""
    request = {"schema": SPEC_REQUEST_SCHEMA}
    if spec is not None:
        request["spec"] = spec
    else:
        request["hypothesis"] = hypothesis
        request["symbols"] = list(symbols)
        if peer_symbol:
            request["peer_symbol"] = peer_symbol
    try:
        return _math().strategy_spec(request)
    except ValueError as exc:
        raise ExperimentRefused("SPEC_REFUSED", str(exc)[:200]) from None


# ------------------------------------------------------------------ data

async def book_summaries(con, symbol, start_ms, end_ms, step):
    """At most one stored order-book snapshot per bar (latest in the bar),
    top 20 levels, over the last ``BOOK_WINDOW_MS`` of the window."""
    lo = max(start_ms, end_ms - BOOK_WINDOW_MS)
    rows = await con.fetch("""SELECT DISTINCT ON (b) b,event_ts,payload FROM (
        SELECT floor(extract(epoch FROM event_ts)*1000/$4)::bigint AS b,event_ts,payload FROM market_events
        WHERE symbol=$1 AND event_type='orderbook_snapshot' AND event_ts>=$2 AND event_ts<=$3) q
        ORDER BY b,event_ts DESC LIMIT $5""", symbol, dt_of(lo), dt_of(end_ms + step), int(step), MAX_BOOK_ROWS)
    out = []
    for r in rows:
        payload = _json(r["payload"])
        book = payload.get("book") if isinstance(payload, dict) else None
        if not isinstance(book, dict):
            continue
        try:
            bids = [[str(p), str(q)] for p, q in (book.get("bids") or [])[:20]]
            asks = [[str(p), str(q)] for p, q in (book.get("asks") or [])[:20]]
        except (TypeError, ValueError):
            continue
        if bids and asks:
            out.append({"t": int(r["event_ts"].timestamp() * 1000), "bids": bids, "asks": asks})
    return out


async def load_inputs(pool, symbols, peer, timeframe, start_ms, end_ms):
    """History documents (+ books) for a bar window, one read snapshot."""
    step = TIMEFRAME_MS[timeframe]
    hist_end = end_ms + step - 60_000
    if (hist_end - start_ms) // 60_000 + 1 > MAX_WINDOW_MINUTES:
        raise ExperimentRefused("WINDOW_TOO_LARGE", "use a campaign (compute jobs) for long windows")
    names = list(symbols) + ([peer] if peer and peer not in symbols else [])
    histories, books, hashes = [], {}, {}
    async with pool.acquire() as con:
        async with con.transaction(isolation="repeatable_read", readonly=True):
            for s in names:
                doc = await build_market_history(con, s, start_ms, hist_end)
                histories.append(doc)
                hashes[s] = hashlib.sha256(canonical_json(doc)).hexdigest()
                if s in symbols and await con.fetchval("SELECT to_regclass('market_events')") is not None:
                    books[s] = await book_summaries(con, s, start_ms, end_ms, step)
    return histories, books, hashes


# ------------------------------------------------------------------ rows

async def revealed_until(con, lineage):
    """Latest end of a revealed holdout of ``lineage`` (None if never revealed)."""
    return await con.fetchval("SELECT max(holdout_end_ms) FROM research_holdout_reveals WHERE lineage_sha256=$1",
                              lineage)


async def prior_attempts(con, lineage, exclude_experiment=None):
    """Distinct configurations already tried for ``lineage`` + external proposals."""
    searched = await con.fetchval("""SELECT count(DISTINCT (experiment_id, params::text)) FROM research_attempts
        WHERE lineage_sha256=$1 AND kind='search' AND experiment_id IS DISTINCT FROM $2""", lineage,
                                  exclude_experiment)
    external = await con.fetchval("""SELECT count(*) FROM research_attempts WHERE lineage_sha256=$1
        AND kind<>'search'""", lineage)
    return int(searched or 0) + int(external or 0)


async def create_experiment(pool, spec_result, *, symbols, peer, start_ms, end_ms, protocol=None,
                            source="api", hypothesis_id=None):
    """Idempotent upsert of an experiment; returns (row dict, created flag)."""
    doc = spec_result["spec"]
    tf = doc["data"]["timeframe"]
    step = TIMEFRAME_MS[tf]
    try:
        protocol = _math().normalize_experiment_protocol(protocol)
    except ValueError as exc:
        raise ExperimentRefused("BAD_PROTOCOL", str(exc)) from None
    if not symbols or any(type(s) is not str or not SYMBOL.match(s) for s in symbols):
        raise ExperimentRefused("BAD_SYMBOLS")
    if type(start_ms) is not int or type(end_ms) is not int or start_ms % step or end_ms % step or end_ms <= start_ms:
        raise ExperimentRefused("BAD_WINDOW", f"bar-aligned {tf} window required")
    holdout_fraction = float(protocol.get("holdout_fraction", 0.2))
    span = end_ms + step - start_ms
    holdout_start = start_ms + int(span * (1.0 - holdout_fraction)) // step * step
    data_version = {"symbols": sorted(symbols), "peer_symbol": peer, "timeframe": tf, "start_ms": start_ms,
                    "end_ms": end_ms, "holdout_start_ms": holdout_start, "holdout_end_ms": end_ms}
    cost = doc["cost_model"]
    eid = experiment_id(spec_result["spec_sha256"], data_version, PROTOCOL_VERSION, cost, protocol=protocol)
    lineage = spec_result["lineage_sha256"]
    async with pool.acquire() as con:
        async with con.transaction():
            await con.execute("SELECT pg_advisory_xact_lock(hashtext('grid.research.lineage:' || $1))", lineage)
            row = await con.fetchrow("SELECT * FROM research_experiments WHERE experiment_id=$1", eid)
            if row is not None:
                return dict(row), False
            until = await revealed_until(con, lineage)
            if until is not None and holdout_start <= until:
                raise ExperimentRefused("LINEAGE_HOLDOUT_REVEALED",
                                        f"a holdout of this lineage was revealed through {until}; the new "
                                        f"experiment's holdout must start after it")
            count = await con.fetchval("SELECT count(*) FROM research_experiments WHERE lineage_sha256=$1", lineage)
            if count >= MAX_EXPERIMENTS_PER_LINEAGE:
                raise ExperimentRefused("LINEAGE_EXPERIMENT_LIMIT", str(MAX_EXPERIMENTS_PER_LINEAGE))
            row = await con.fetchrow("""INSERT INTO research_experiments(experiment_id,spec_sha256,lineage_sha256,spec,
                data_version,protocol,protocol_version,cost_model,hypothesis_id,source)
                VALUES($1,$2,$3,$4::jsonb,$5::jsonb,$6::jsonb,$7,$8::jsonb,$9,$10)
                ON CONFLICT(experiment_id) DO NOTHING RETURNING *""",
                eid, spec_result["spec_sha256"], lineage, _dumps(doc), _dumps(data_version), _dumps(protocol),
                PROTOCOL_VERSION, _dumps(cost), hypothesis_id, source)
            created = row is not None
            if row is None:
                row = await con.fetchrow("SELECT * FROM research_experiments WHERE experiment_id=$1", eid)
            return dict(row), created


async def claim(pool, eid):
    """Fresh attempt_id on a QUEUED or abandoned RUNNING experiment, else None."""
    attempt = uuid.uuid4()
    got = await pool.fetchval(f"""UPDATE research_experiments SET status='RUNNING',attempt_id=$2,started_at=now(),
        completed_at=NULL,error=NULL,updated_at=now()
        WHERE experiment_id=$1 AND (status='QUEUED' OR
          (status='RUNNING' AND started_at < now() - interval '{RECLAIM_AFTER}'))
        RETURNING experiment_id""", eid, attempt)
    return attempt if got is not None else None


async def publish(pool, eid, attempt_id, result):
    """Fenced, atomic publication of a result and its attempt ledger."""
    ledger = result.get("attempt_ledger", [])
    stored = {k: v for k, v in result.items() if k not in ("attempt_ledger", "holdout", "learning_samples")}
    stored["holdout"] = {k: v for k, v in (result.get("holdout") or {}).items() if k in ("state", "start_ms")}
    compute = result.get("compute") or {}
    async with pool.acquire() as con:
        async with con.transaction():
            owner = await con.fetchrow("""SELECT lineage_sha256 FROM research_experiments
                WHERE experiment_id=$1 AND status='RUNNING' AND attempt_id=$2 FOR UPDATE""", eid, attempt_id)
            if owner is None:
                return False
            from .simulation_learning import enqueue_research
            await enqueue_research(con,eid,result)
            if type(ledger) is not list or len(ledger) > MAX_ATTEMPTS_PER_RUN:
                raise ExperimentRefused("BAD_ATTEMPT_LEDGER", "invalid list or attempt limit exceeded")
            numbers = set()
            for a in ledger:
                number = a.get("attempt_no") if type(a) is dict else None
                if type(number) is not int or number <= 0 or number in numbers:
                    raise ExperimentRefused("BAD_ATTEMPT_LEDGER", "attempt numbers must be positive and unique")
                numbers.add(number)
            for a in ledger:
                await con.execute("""INSERT INTO research_attempts(experiment_id,lineage_sha256,run_attempt_id,
                    attempt_no,kind,fold,variant,params,objective,status,error,cpu_seconds,source)
                    VALUES($1,$2,$3,$4,'search',$5,$6,$7::jsonb,$8,$9,$10,$11,'protocol')""",
                                  eid, owner["lineage_sha256"], attempt_id, a["attempt_no"],
                                  a.get("fold"), a.get("variant"), _dumps(a.get("params") or {}), a.get("objective"),
                                  str(a.get("status"))[:32], (a.get("error") or None), a.get("cpu_seconds"))
            verdict = result.get("dev_verdict") or result.get("verdict")
            await con.execute("""UPDATE research_experiments SET status='DONE',completed_at=now(),updated_at=now(),
                verdict=$3,dev_verdict=$3,result=$4::jsonb,result_sha256=$5,cpu_seconds=$6,evaluations=$7,
                cpu_seconds_per_evaluation=$8 WHERE experiment_id=$1 AND attempt_id=$2 AND status='RUNNING'""",
                eid, attempt_id, verdict, _dumps(stored), sha256_hex(stored), compute.get("cpu_seconds"),
                compute.get("evaluations"), compute.get("cpu_seconds_per_evaluation"))
    return True


async def fail(pool, eid, attempt_id, error):
    await pool.execute("""UPDATE research_experiments SET status='FAILED',error=$3,completed_at=now(),updated_at=now()
        WHERE experiment_id=$1 AND attempt_id=$2 AND status='RUNNING'""", eid, attempt_id, str(error)[:500])


def _request(row, histories, books, prior, reveal=False, regimes=None):
    dv = _json(row["data_version"])
    req = {"schema": REQUEST_SCHEMA, "spec": _json(row["spec"]), "histories": histories,
           "symbols": dv["symbols"], "start_ms": dv["start_ms"], "end_ms": dv["end_ms"],
           "protocol": _json(row["protocol"]) or {}, "books": books, "prior_attempts": prior,
           "reveal_holdout": reveal}
    if regimes:
        req["regimes"] = regimes
    return req


async def run_experiment(pool, eid, *, loader=None):
    """Claim, compute (Math, in a thread) and publish one experiment.

    Returns the stored row as a dict (planner view) or a status dict when the
    experiment is not runnable or the attempt became stale."""
    attempt = await claim(pool, eid)
    if attempt is None:
        row = await pool.fetchrow("SELECT * FROM research_experiments WHERE experiment_id=$1", eid)
        return {"experiment_id": eid, "status": row["status"] if row else "UNKNOWN", "claimed": False}
    row = await pool.fetchrow("SELECT * FROM research_experiments WHERE experiment_id=$1", eid)
    dv = _json(row["data_version"])
    try:
        histories, books, hashes = await (loader or load_inputs)(pool, dv["symbols"], dv.get("peer_symbol"),
                                                               dv["timeframe"], dv["start_ms"], dv["end_ms"])
        async with pool.acquire() as con:
            prior = await prior_attempts(con, row["lineage_sha256"], eid)
        result = await asyncio.to_thread(_math().run_strategy_experiment, _request(row, histories, books, prior))
        result["history_sha256"] = hashes
        result["books_sha256"] = sha256_hex(books)
        if not await publish(pool, eid, attempt, result):
            return {"experiment_id": eid, "status": "SKIPPED_STALE_ATTEMPT", "claimed": True}
    except (ExperimentRefused, ValueError) as exc:
        await fail(pool, eid, attempt, getattr(exc, "code", None) or str(exc))
        return {"experiment_id": eid, "status": "FAILED", "error": str(exc)[:200], "claimed": True}
    return await get_experiment(pool, eid)


REVEAL_ATTEMPTS = 3


async def reveal_holdout(pool, eid, actor, reason=None, *, loader=None):
    """Operator action: compute the sealed holdout once, record it, return it."""
    initial = await pool.fetchrow("SELECT * FROM research_experiments WHERE experiment_id=$1", eid)
    if initial is None:
        raise ExperimentRefused("UNKNOWN_EXPERIMENT")
    if initial["holdout_state"] == "REVEALED":
        return holdout_view(dict(initial), idempotent=True)
    if initial["status"] != "DONE":
        raise ExperimentRefused("NOT_DONE", "reveal only after the development run is DONE")
    dv = _json(initial["data_version"])
    # Read a self-contained snapshot BEFORE reserving the publication connection.
    # Otherwise concurrent reveals can exhaust the pool while each waits for
    # another connection in load_inputs (even a single reveal deadlocks at size 1).
    histories, books, hashes = await (loader or load_inputs)(pool, dv["symbols"], dv.get("peer_symbol"),
                                                            dv["timeframe"], dv["start_ms"], dv["end_ms"])
    _require_recorded_inputs(initial, histories, books, hashes)
    # The Math run (minutes on a long window) happens with no transaction open: it
    # used to hold the lineage lock, the experiment row lock and a pooled
    # connection idle in transaction for the whole computation, which blocked the
    # lineage and is killed by idle_in_transaction_session_timeout (DB-AUDIT).
    # Its only mutable input is the prior-attempt count; the publication below
    # re-reads it under the lock and computes again if it moved.
    for _ in range(REVEAL_ATTEMPTS):
        async with pool.acquire() as con:
            prior = await prior_attempts(con, initial["lineage_sha256"], eid)
        result = await asyncio.to_thread(_math().run_strategy_experiment,
                                         _request(initial, histories, books, prior, reveal=True))
        async with pool.acquire() as con:
            async with con.transaction():
                # Same lock and order as creation: overlapping holdouts of a lineage
                # cannot both be judged independent by concurrent operators.
                await con.execute("SELECT pg_advisory_xact_lock(hashtext('grid.research.lineage:' || $1))",
                                  initial["lineage_sha256"])
                row = await con.fetchrow("SELECT * FROM research_experiments WHERE experiment_id=$1 FOR UPDATE", eid)
                if row is None:
                    raise ExperimentRefused("UNKNOWN_EXPERIMENT")
                if row["holdout_state"] == "REVEALED":
                    return holdout_view(dict(row), idempotent=True)
                if row["status"] != "DONE":
                    raise ExperimentRefused("NOT_DONE", "reveal only after the development run is DONE")
                _require_recorded_inputs(row, histories, books, hashes)
                if await prior_attempts(con, row["lineage_sha256"], eid) != prior:
                    continue  # attempts were recorded meanwhile: the correction changed
                dv = _json(row["data_version"])
                others = await con.fetchval("""SELECT count(*) FROM research_holdout_reveals WHERE lineage_sha256=$1
                    AND experiment_id<>$2 AND holdout_end_ms>=$3""", row["lineage_sha256"], eid, dv["holdout_start_ms"])
                contaminated = bool(row["contaminated"]) or bool(others)
                holdout = dict(result.get("holdout") or {})
                dev = row["dev_verdict"]
                verdict = "HOLDOUT_PASSED" if (dev == "OOS_RESEARCH_CANDIDATE" and holdout.get("passed")
                                               and not contaminated) else dev
                holdout.update(final_verdict=verdict, contaminated=contaminated,
                               final_model=result.get("final_model"), dev_verdict_recomputed=result.get("dev_verdict"))
                digest = sha256_hex(holdout)
                await con.execute("""INSERT INTO research_holdout_reveals(experiment_id,lineage_sha256,spec_sha256,
                    holdout_start_ms,holdout_end_ms,revealed_by,reason,contaminated,result_sha256)
                    VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""", eid, row["lineage_sha256"], row["spec_sha256"],
                                  dv["holdout_start_ms"], dv["end_ms"], str(actor)[:64], (reason or "")[:500],
                                  contaminated, digest)
                updated = await con.fetchrow("""UPDATE research_experiments SET holdout_state='REVEALED',
                    holdout_result=$2::jsonb,verdict=$3,contaminated=$4,contamination_reason=CASE WHEN $4 THEN
                      COALESCE(contamination_reason,'lineage holdout revealed by another experiment') END,
                    updated_at=now() WHERE experiment_id=$1 RETURNING *""", eid, _dumps(holdout), verdict, contaminated)
                return holdout_view(dict(updated), idempotent=False)
    raise ExperimentRefused("ATTEMPTS_CHANGED", "attempts of the lineage kept changing during the reveal; retry")


def _require_recorded_inputs(row, histories, books, hashes):
    development = _json(row["result"]) or {}
    if development.get("history_sha256") != hashes or development.get("books_sha256") != sha256_hex(books):
        raise ExperimentRefused("INPUT_DATA_CHANGED", "history/book snapshot differs or has no recorded version; run a new experiment")


async def record_external_attempts(pool, lineage, proposals, *, source, idempotency_key):
    """Count LLM / planner proposals (negative results included) for a lineage."""
    if not HEX64.match(str(lineage)):
        raise ExperimentRefused("BAD_LINEAGE")
    if type(proposals) is not list or not 1 <= len(proposals) <= MAX_EXTERNAL_ATTEMPTS_PER_CALL:
        raise ExperimentRefused("BAD_PROPOSALS")
    key = uuid.UUID(str(idempotency_key))
    inserted = 0
    async with pool.acquire() as con:
        async with con.transaction():
            for n, p in enumerate(proposals, 1):
                if type(p) is not dict:
                    raise ExperimentRefused("BAD_PROPOSALS")
                kind = p.get("kind", "llm_proposal")
                if kind not in EXTERNAL_KINDS:
                    raise ExperimentRefused("BAD_KIND", str(kind)[:32])
                tag = await con.execute("""INSERT INTO research_attempts(experiment_id,lineage_sha256,run_attempt_id,
                    attempt_no,kind,params,objective,status,error,source) VALUES(NULL,$1,$2,$3,$4,$5::jsonb,$6,$7,$8,$9)
                    ON CONFLICT DO NOTHING""", lineage, key, n, kind, _dumps(p.get("params") or {}),
                    p.get("objective") if isinstance(p.get("objective"), (int, float)) else None,
                    str(p.get("status") or "PROPOSED")[:32], (str(p["error"])[:500] if p.get("error") else None),
                    str(source)[:32])
                inserted += tag.endswith(" 1")
            total = await prior_attempts(con, lineage)
    return {"lineage_sha256": lineage, "inserted": inserted, "idempotent": inserted == 0,
            "lineage_attempts": total}


# ------------------------------------------------------------------ views

def _summary(row):
    result = _json(row.get("result")) or {}
    oos = result.get("oos") or {}
    return {"experiment_id": row["experiment_id"], "spec_sha256": row["spec_sha256"],
            "lineage_sha256": row["lineage_sha256"], "name": (_json(row["spec"]) or {}).get("name"),
            "source": row["source"], "hypothesis_id": str(row["hypothesis_id"]) if row.get("hypothesis_id") else None,
            "status": row["status"], "verdict": row["dev_verdict"], "holdout_state": row["holdout_state"],
            "contaminated": row["contaminated"], "data_version": _json(row["data_version"]),
            "oos": {k: oos.get(k) for k in ("trades", "net_pnl", "sharpe_annual", "max_drawdown", "profitable_folds",
                                            "folds")},
            "deflated_sharpe_ratio": (result.get("dsr") or {}).get("deflated_sharpe_ratio"),
            "spa_p_value": (result.get("spa") or {}).get("spa_p_value"),
            "cpu_seconds": row.get("cpu_seconds"), "evaluations": row.get("evaluations"),
            "cpu_seconds_per_evaluation": row.get("cpu_seconds_per_evaluation"), "error": row.get("error"),
            "created_ms": int(row["created_at"].timestamp() * 1000) if row.get("created_at") else None,
            **AUTHORITY}


def planner_view(row):
    """What planners, LLM tooling and read tokens may see: never holdout numbers
    nor the holdout verdict (the development verdict only)."""
    out = _summary(row)
    result = _json(row.get("result")) or {}
    out["result"] = {k: v for k, v in result.items() if k not in ("holdout", "verdict", "trades_sample")}
    out["result"]["verdict"] = row["dev_verdict"]
    out["result"]["holdout"] = {"state": row["holdout_state"],
                                "start_ms": (_json(row["data_version"]) or {}).get("holdout_start_ms")}
    return out


def holdout_view(row, idempotent=False):
    """Operator view, including the revealed holdout."""
    out = _summary(row)
    out.update(final_verdict=row["verdict"], holdout=_json(row.get("holdout_result")), idempotent=idempotent)
    return out


async def get_experiment(pool, eid):
    row = await pool.fetchrow("SELECT * FROM research_experiments WHERE experiment_id=$1", eid)
    return planner_view(dict(row)) if row else None


async def list_experiments(pool, limit=50, lineage=None):
    rows = await pool.fetch("""SELECT experiment_id,spec_sha256,lineage_sha256,spec,source,hypothesis_id,status,
        dev_verdict,holdout_state,contaminated,data_version,result,cpu_seconds,evaluations,cpu_seconds_per_evaluation,
        error,created_at FROM research_experiments WHERE ($2::text IS NULL OR lineage_sha256=$2)
        ORDER BY created_at DESC LIMIT $1""", max(1, min(500, int(limit))), lineage)
    return [_summary(dict(r)) for r in rows]


# ------------------------------------------------------------------ queue service

async def run_queued(pool, limit=1):
    rows = await pool.fetch(f"""SELECT experiment_id FROM research_experiments WHERE status='QUEUED'
        OR (status='RUNNING' AND started_at < now() - interval '{RECLAIM_AFTER}') ORDER BY created_at LIMIT $1""",
                            max(1, int(limit)))
    out = []
    for r in rows:
        out.append(await run_experiment(pool, r["experiment_id"]))
    return out


class ResearchExperimentService:
    """Control-side loop: runs queued experiments and collects campaign jobs.

    Pause-gated: while the fleet runtime gate is not ACTIVE it reads only the
    gate (no experiment, no campaign collection); background work also needs
    ``background_work_allowed`` (operator stop/pause flags, CPU/RAM/disk/DB).
    """

    PAUSED_POLL_SECONDS = 10

    def __init__(self, pool, interval=15.0, store_factory=None):
        self.pool, self.interval, self.store_factory = pool, float(interval), store_factory
        self._stop = asyncio.Event()
        self.state = {"state": "NOT_RUN"}
        from .simulation_learning import SimulationLearning
        self.learning = SimulationLearning(pool)

    def stop(self):
        self._stop.set()

    async def run_once(self):
        from .background_guard import background_work_allowed
        allowed, reasons = await background_work_allowed(self.pool)
        if not allowed:
            return {"state": "PAUSED", "reasons": reasons}
        ran = await run_queued(self.pool, 1)
        from . import research_campaigns
        submitted = await research_campaigns.submit_pending(self.pool)
        collected = []
        if self.store_factory is not None:
            collected = await research_campaigns.collect(self.pool, self.store_factory())
        if time.monotonic()-self.learning.last_run>=60:
            await self.learning.run_once()
        return {"state": "OK", "experiments": len(ran), "campaign_jobs_submitted": submitted,
                "campaign_groups": len(collected),"simulation_learning":self.learning.state}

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
                log.exception("research experiment service failed", extra={"event": "research_experiments_failed"})
            try:
                await asyncio.wait_for(self._stop.wait(), wait)
            except asyncio.TimeoutError:
                pass


# ------------------------------------------------------------------ hypotheses

async def symbols_for(pool, method, pattern, params, limit=3):
    """Symbols on which a hypothesis was screened (series runs), else active instruments."""
    out = []
    async with pool.acquire() as con:
        if method == "series-composition-v1" and await con.fetchval("SELECT to_regclass('scientific_composition_runs')"):
            rows = await con.fetch("""SELECT DISTINCT symbol FROM scientific_composition_runs r,
                jsonb_array_elements(r.result->'runs') x WHERE x->>'selected_method'=$1 AND x->>'timeframe'=$2
                AND x->>'status'='OOS_RESEARCH_CANDIDATE' ORDER BY symbol LIMIT $3""", pattern,
                                   str(params.get("timeframe")), limit)
            out = [r["symbol"] for r in rows]
        if not out and await con.fetchval("SELECT to_regclass('instruments')"):
            rows = await con.fetch("""SELECT symbol FROM instruments WHERE status IN ('Trading','ACTIVE')
                ORDER BY symbol LIMIT $1""", limit + 1)
            out = [r["symbol"] for r in rows][:limit]
    return out


async def run_for_hypothesis(pool, h, dataset_cutoff_ms, *, max_bars=20_000, loader=None):
    """Simulation adapter body: hypothesis -> StrategySpec -> experiment -> result.

    Returns {"state": "DONE"|"WAITING"|"FAILED", "experiment": planner view, "reason"}."""
    method = str(h["method"])
    definition = _json(h["definition"]) or {}
    params = definition.get("parameters") or {}
    if method == "strategy-spec-v1":
        spec_in = params.get("spec") or {}
        symbols = list((spec_in.get("data") or {}).get("symbols") or [])
        peer = (spec_in.get("data") or {}).get("peer_symbol")
        if not symbols:
            symbols = await symbols_for(pool, method, h["pattern"], params)
        spec = normalize_spec(spec_in)
    else:
        symbols = await symbols_for(pool, method, h["pattern"], params)
        if not symbols:
            return {"state": "WAITING", "reason": "no symbols with stored history"}
        peer = None
        try:
            spec = normalize_spec(hypothesis={"method": method, "definition": definition}, symbols=symbols)
        except ExperimentRefused as exc:
            if "METHOD_NEEDS_PEER" not in exc.detail:
                raise
            async with pool.acquire() as con:
                peer = await con.fetchval("""SELECT symbol FROM instruments WHERE status IN ('Trading','ACTIVE')
                    AND symbol<>ALL($1::text[]) ORDER BY symbol LIMIT 1""", symbols)
            if peer is None:
                return {"state": "WAITING", "reason": "method needs a peer series"}
            spec = normalize_spec(hypothesis={"method": method, "definition": definition}, symbols=symbols,
                                  peer_symbol=peer)
    tf = spec["spec"]["data"]["timeframe"]
    step = TIMEFRAME_MS[tf]
    end = int(dataset_cutoff_ms) // step * step - step
    bars = min(int(max_bars), MAX_WINDOW_MINUTES * 60_000 // step - 1)
    start = end - (bars - 1) * step
    try:
        row, _ = await create_experiment(pool, spec, symbols=symbols, peer=peer, start_ms=start, end_ms=end,
                                         source="simulation-gate", hypothesis_id=h.get("id"))
    except ExperimentRefused as exc:
        return {"state": "WAITING", "reason": f"{exc.code}: {exc.detail}"[:300]}
    if row["status"] != "DONE":
        out = await run_experiment(pool, row["experiment_id"], loader=loader)
        if out.get("status") != "DONE":
            return {"state": "FAILED" if out.get("status") == "FAILED" else "WAITING",
                    "reason": f"experiment {row['experiment_id'][:12]} {out.get('status')} {out.get('error') or ''}"[:300]}
    full = await pool.fetchrow("SELECT * FROM research_experiments WHERE experiment_id=$1", row["experiment_id"])
    view = planner_view(dict(full))
    result = _json(full["result"]) or {}
    return {"state": "DONE", "experiment": view, "verdict": full["dev_verdict"],
            "trades": result.get("trades_sample") or []}


# ------------------------------------------------------------------ routes

def build_router(get_pool, read_auth, operator_auth):
    """``/research/v1``: reads with the read scope (no holdout numbers), operator
    actions (create, reveal, campaigns, paper-forward) with the operator scope."""
    from fastapi import APIRouter, Body, Header, HTTPException
    from . import research_campaigns, strategy_forward

    router = APIRouter(prefix="/research/v1")

    def refused(exc):
        return HTTPException(409, {"error": exc.code, "detail": exc.detail})

    def hex_id(value):
        if type(value) is not str or not HEX64.match(value):
            raise HTTPException(400, "invalid id")
        return value

    @router.get("/experiments")
    async def experiments(limit: int = 50, lineage: str | None = None, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        if lineage is not None:
            hex_id(lineage)
        return {"experiments": await list_experiments(get_pool(), limit, lineage), **AUTHORITY}

    @router.get("/experiments/{eid}")
    async def experiment(eid: str, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        out = await get_experiment(get_pool(), hex_id(eid))
        if out is None:
            raise HTTPException(404, "UNKNOWN_EXPERIMENT")
        return out

    @router.get("/experiments/{eid}/attempts")
    async def attempts(eid: str, limit: int = 500, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        rows = await get_pool().fetch("""SELECT attempt_no,kind,fold,variant,params,objective,status,error,cpu_seconds,
            source FROM research_attempts WHERE experiment_id=$1 ORDER BY run_attempt_id,attempt_no LIMIT $2""",
                                      hex_id(eid), max(1, min(5000, int(limit))))
        return {"experiment_id": eid, "attempts": [dict(r, params=_json(r["params"])) for r in rows]}

    @router.post("/experiments")
    async def create(payload: dict | None = Body(default=None), x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        p = payload or {}
        if set(p) - {"spec", "symbols", "start_ms", "end_ms", "protocol"}:
            raise HTTPException(400, "unknown field")
        try:
            spec = normalize_spec(p.get("spec"))
            symbols = p.get("symbols") or spec["spec"]["data"]["symbols"]
            row, created = await create_experiment(get_pool(), spec, symbols=symbols,
                                                   peer=spec["spec"]["data"]["peer_symbol"],
                                                   start_ms=p.get("start_ms"), end_ms=p.get("end_ms"),
                                                   protocol=p.get("protocol"))
        except ExperimentRefused as exc:
            raise refused(exc) from None
        return {"created": created, **planner_view(row)}

    @router.post("/experiments/{eid}/reveal")
    async def reveal(eid: str, payload: dict | None = Body(default=None), x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        try:
            return await reveal_holdout(get_pool(), hex_id(eid), "operator", (payload or {}).get("reason"))
        except ExperimentRefused as exc:
            raise refused(exc) from None

    @router.get("/experiments/{eid}/holdout")
    async def holdout(eid: str, x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        row = await get_pool().fetchrow("SELECT * FROM research_experiments WHERE experiment_id=$1", hex_id(eid))
        if row is None:
            raise HTTPException(404, "UNKNOWN_EXPERIMENT")
        return holdout_view(dict(row))

    @router.post("/attempts")
    async def external(payload: dict | None = Body(default=None), x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        p = payload or {}
        try:
            return await record_external_attempts(get_pool(), p.get("lineage_sha256"), p.get("proposals"),
                                                  source=p.get("source", "llm"), idempotency_key=p.get("idempotency_key"))
        except (ValueError, TypeError):
            raise HTTPException(400, "idempotency_key must be a UUID") from None
        except ExperimentRefused as exc:
            raise refused(exc) from None

    @router.post("/hypotheses")
    async def hypothesis(payload: dict | None = Body(default=None), x_grid_token: str = Header(default="")):
        """Register a lab / Claude hypothesis as ``strategy-spec-v1`` (a DSL
        hypothesis is converted by Math first)."""
        operator_auth(x_grid_token)
        p = payload or {}
        try:
            if "dsl" in p:
                spec = normalize_spec(hypothesis={"method": "geometry-dsl-v1", "definition": p["dsl"]},
                                      symbols=p.get("symbols") or ())
            else:
                spec = normalize_spec(p.get("spec"))
        except ExperimentRefused as exc:
            raise refused(exc) from None
        return await register_spec_hypothesis(get_pool(), spec)

    router.include_router(research_campaigns.build_router(get_pool, read_auth, operator_auth))
    router.include_router(strategy_forward.build_router(get_pool, read_auth, operator_auth))
    from . import research_orchestrator
    router.include_router(research_orchestrator.build_router(get_pool, read_auth, operator_auth))
    return router


async def register_spec_hypothesis(pool, spec):
    from .scientific_hypotheses import HypothesisSpec
    from .scientific_memory import register_hypothesis
    doc = spec["spec"]
    step = TIMEFRAME_MS[doc["data"]["timeframe"]]
    side = doc["entry"]["side"]
    h = HypothesisSpec("strategy-spec-v1", doc["name"], int(doc["horizon_bars"]) * step,
                       1 if side == "long" else (-1 if side == "short" else 0), "strategy-spec-v1",
                       {"spec": doc, "spec_sha256": spec["spec_sha256"], "lineage_sha256": spec["lineage_sha256"]})
    row = await register_hypothesis(pool, h)
    return {"hypothesis_id": str(row["id"]), "fingerprint": row["fingerprint"], "status": row["status"],
            "spec_sha256": spec["spec_sha256"], "lineage_sha256": spec["lineage_sha256"], **AUTHORITY}
