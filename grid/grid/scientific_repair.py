"""Give early scientific records the context and identity they should have had.

Three defects made the first records useless for comparing market regimes:

* the feature rows of perpetuals had no ``basis_rate``, so every context was
  refused and events were labelled ``STALE_CONTEXT``;
* the exact signal strength was part of a hypothesis' identity, so nearly every
  event founded its own hypothesis with a single observation;
* a signal scored against a baseline without any spread got a strength of up
  to 10^12.

``repair_outcomes`` rebuilds the context from what was stored at the time. The
stored feature rows contain the mark and index price, so the missing basis is
exact; the rows go through the live engine in time order, and an event gets the
context of the newest minute that had closed before it. The engine's return
series starts with the exchange candles before the first row, as if it had
been running already.

A fourth one made edges look real: a round trip was charged 1 bp instead of what it
costs (``charge_real_costs``).

Nothing is deleted. A corrected request keeps its previous labels and identity
under ``payload.repair``; a second record of the same observation is only marked
there as ``duplicate`` and not counted; hypotheses left without requests become
``SUPERSEDED`` with their evidence marked. Running it again changes nothing.
"""
from __future__ import annotations

import bisect
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

from .scientific_hypotheses import Evidence, HypothesisSpec, ROUND_TRIP_COST_BPS
from .scientific_memory import record_evidence, register_hypothesis
from .scientific_orchestrator import (ScientificResearchOrchestrator, UNSCORED, _aggregate_evidence,
                                      hypothesis_parameters)
from .unified_features import _basis_rate

log = logging.getLogger("scientific_repair")

STALE = "STALE_CONTEXT"
MINUTE_MS = 60_000
BATCH = 2000
OLD_SQL = """SELECT id,event_id,symbol,event_ts_ms,horizon_ms,hypothesis_fingerprint,payload FROM scientific_outcome_requests
  WHERE event_type='micro_geometry_consensus' AND payload->'spec'->'parameters' ? 'consensus_strength'
    AND NOT payload ? 'repair'
  ORDER BY symbol,event_ts_ms,created_at,id LIMIT $1"""


def _dict(v):
    return v if isinstance(v, dict) else json.loads(v)


def with_basis(features):
    """Stored features with the basis the live pipeline now computes."""
    if features.get("basis_rate") is not None:
        return features
    return {**features, "basis_rate": _basis_rate(features)}


async def contexts(pool, symbol, first_ms, last_ms, orchestrator):
    """[(known since ms, minute ms, regime, geometry bucket)] for one symbol, oldest first."""
    first = datetime.fromtimestamp(first_ms / 1000, timezone.utc) - timedelta(minutes=256)
    last = datetime.fromtimestamp(last_ms / 1000, timezone.utc)
    rows = await pool.fetch("""SELECT ts,quality_status,features FROM market_features_1m
      WHERE symbol=$1 AND ts>=$2 AND ts<=$3 AND eligible AND quality_status='GOOD' ORDER BY ts""", symbol, first, last)
    if not rows:
        return []
    closes = [float(r["close"]) for r in reversed(await pool.fetch("""SELECT close FROM ohlcv_1m
      WHERE symbol=$1 AND ts<$2 ORDER BY ts DESC LIMIT 201""", symbol, rows[0]["ts"]))]
    orchestrator.discovery.series[symbol].extend(b / a - 1 for a, b in zip(closes, closes[1:]) if a > 0)
    out = []
    for r in rows:
        ts = int(r["ts"].timestamp() * 1000)
        if orchestrator.ingest_feature_row(symbol, ts, with_basis(_dict(r["features"])), r["quality_status"],
                                           "repair").get("accepted"):
            c = orchestrator.latest_context[symbol]
            out.append((ts + MINUTE_MS, ts, c["regime"], c["geometry_bucket"]))
    return out


async def repair_outcomes(pool):
    """Repair every request with the old identity, all or nothing. Returns the number repaired."""
    async with pool.acquire() as con:
        async with con.transaction():
            total = await _repair(con)
            await charge_real_costs(con)
            return total


async def charge_real_costs(pool):
    """Evidence that passed with less than a real round trip is judged again with the real one.

    The first records were charged 1 bp. Evidence that failed then fails now as well."""
    rows = await pool.fetch("""SELECT e.*,h.definition FROM scientific_hypothesis_evidence e
      JOIN scientific_hypotheses h ON h.id=e.hypothesis_id WHERE e.passed AND e.cost_bps<$1""", ROUND_TRIP_COST_BPS)
    for r in rows:
        spec = HypothesisSpec(**_dict(r["definition"]))
        details = {**_dict(r["metrics"] or {}), "recosted_from_bps": r["cost_bps"]}
        again = None
        if not r["experiment_key"].endswith("|miner"):
            again = await _aggregate_evidence(pool, spec, spec.fingerprint(), r["symbol"], r["regime"], r["split_key"],
                                              ROUND_TRIP_COST_BPS)
        # Without the single returns the hit rate stays the recorded one: an upper bound.
        n, mean, hit = ((again.sample_count, again.mean_return_bps, again.hit_rate) if again else
                        (r["sample_count"], r["mean_return_bps"], r["hit_rate"]))
        await record_evidence(pool, r["hypothesis_id"], spec, Evidence(
            r["experiment_key"], r["symbol"], r["regime"], r["split_key"], int(n), float(mean), float(hit),
            ROUND_TRIP_COST_BPS, r["dataset_cutoff"], details))
    return len(rows)


async def _repair(pool):
    known, total = {}, 0
    groups, replaced = {}, set()
    while True:
        rows = await pool.fetch(OLD_SQL, BATCH)
        if not rows:
            break
        for r in rows:
            symbol = r["symbol"]
            if symbol not in known:
                span = await pool.fetchrow("""SELECT min(event_ts_ms) a,max(event_ts_ms) b
                  FROM scientific_outcome_requests WHERE symbol=$1 AND payload->>'regime'=$2""", symbol, STALE)
                orchestrator = ScientificResearchOrchestrator()
                known[symbol] = ([] if span["a"] is None else
                                 await contexts(pool, symbol, span["a"], span["b"], orchestrator),
                                 orchestrator.max_context_age_ms)
            history, max_age = known[symbol]
            p = _dict(r["payload"])
            old = p["spec"]
            regime, geometry = str(p.get("regime", "UNKNOWN")), str(p.get("geometry_bucket", "UNKNOWN"))
            if regime == STALE:
                i = bisect.bisect_right(history, r["event_ts_ms"], key=lambda c: c[0]) - 1
                if i >= 0 and r["event_ts_ms"] - history[i][1] <= max_age:
                    regime, geometry = history[i][2], history[i][3]
            spec = HypothesisSpec(str(old["method"]), str(old["pattern"]), int(old["horizon_ms"]), int(old["direction"]),
                                  str(old["feature_version"]),
                                  hypothesis_parameters(p.get("agents") or (), regime, geometry, p.get("strength")))
            fingerprint = spec.fingerprint()
            replaced.add(p["hypothesis_id"])
            repair = {"regime": p.get("regime"), "geometry_bucket": p.get("geometry_bucket"),
                      "strength": p.get("strength"), "hypothesis_id": p["hypothesis_id"],
                      "fingerprint": r["hypothesis_fingerprint"]}
            if await pool.fetchval("""SELECT EXISTS(SELECT 1 FROM scientific_outcome_requests
              WHERE event_id=$1 AND hypothesis_fingerprint=$2 AND horizon_ms=$3)""",
                                   r["event_id"], fingerprint, r["horizon_ms"]):
                # Two trades of one millisecond were recorded as two signals: one observation, counted once.
                await pool.execute("UPDATE scientific_outcome_requests SET payload=$2::jsonb WHERE id=$1", r["id"],
                                   json.dumps({**p, "repair": {**repair, "duplicate": True}},
                                              sort_keys=True, separators=(",", ":")))
                total += 1
                continue
            if fingerprint not in groups:
                registered = await register_hypothesis(pool, spec)
                groups[fingerprint] = (spec, registered["id"], set())
            _, hypothesis_id, keys = groups[fingerprint]
            keys.add((symbol, regime, str(p.get("split_key"))))
            scored = spec.parameters["strength_bucket"] != UNSCORED
            new = {**p, "spec": spec.canonical(), "hypothesis_id": str(hypothesis_id), "regime": regime,
                   "geometry_bucket": geometry, "strength": p.get("strength") if scored else None,
                   "repair": repair}
            await pool.execute("""UPDATE scientific_outcome_requests SET hypothesis_fingerprint=$2,payload=$3::jsonb
              WHERE id=$1""", r["id"], fingerprint, json.dumps(new, sort_keys=True, separators=(",", ":")))
            total += 1
    if not total:
        return 0
    cost = ScientificResearchOrchestrator().cost_bps
    for spec, hypothesis_id, keys in groups.values():
        for symbol, regime, split_key in sorted(keys):
            evidence = await _aggregate_evidence(pool, spec, spec.fingerprint(), symbol, regime, split_key, cost)
            if evidence is not None:
                await record_evidence(pool, hypothesis_id, spec, evidence)
    old_ids = [uuid.UUID(x) for x in replaced - {str(g[1]) for g in groups.values()}]
    await pool.execute("""UPDATE scientific_hypotheses SET status='SUPERSEDED',updated_at=now()
      WHERE id=ANY($1::uuid[])""", old_ids)
    await pool.execute("""UPDATE scientific_hypothesis_evidence SET passed=false,
      metrics=metrics||'{"superseded":true}'::jsonb WHERE hypothesis_id=ANY($1::uuid[])""", old_ids)
    log.info("scientific records repaired", extra={"event": "scientific_records_repaired",
                                                   "component": f"{total} requests, {len(groups)} hypotheses"})
    return total
