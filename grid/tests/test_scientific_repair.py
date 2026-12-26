"""Early scientific records get their context back; hypotheses collect observations."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from grid.micro_agents import DeltaAgent
from grid.scientific_hypotheses import Evidence, HypothesisSpec
from grid.scientific_memory import register_hypothesis, record_evidence
from grid.scientific_orchestrator import ScientificResearchOrchestrator, _aggregate_evidence, hypothesis_parameters
from grid.scientific_repair import repair_outcomes, with_basis
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)

T0 = datetime(2026, 12, 25, 14, tzinfo=timezone.utc)
MS = int(T0.timestamp() * 1000)


def test_strength_no_longer_splits_a_hypothesis():
    a, b = (hypothesis_parameters(("oi", "delta"), "NORMAL", "MIXED", s) for s in (3.2, -3.9))
    assert a == b and a["strength_bucket"] == "S3" and a["agents"] == ("delta", "oi")
    assert hypothesis_parameters((), "NORMAL", "MIXED", 1.7e12)["strength_bucket"] == "UNSCORED"


def test_flat_baseline_does_not_explode_the_score():
    agent = DeltaAgent()
    for i in range(60):
        agent.update("BTC", i, 0.0, 1.0)
    assert agent.update("BTC", 61, 0.001, 1.0).score == 100
    mostly_flat = DeltaAgent()
    for i in range(60):
        mostly_flat.update("BTC", i, 0.0 if i % 3 else 0.5, 1.0)
    assert 0 < abs(mostly_flat.update("BTC", 61, 0.4, 1.0).score) < 10


FEATURES = {"return_1m": .0001, "realized_volatility": .001, "range_pct": .001, "volume_ratio": 1.0, "delta_ratio": .1,
            "close_vs_poc": 0.0, "poc_location": .5, "book_imbalance": .1, "spread": .1, "open_interest": 1.0,
            "funding_rate": .0001, "basis_rate": None, "mark_price": 101.0, "index_price": 100.0}


def test_basis_is_filled_from_stored_prices_only_when_missing():
    assert with_basis(FEATURES)["basis_rate"] == pytest.approx(.01)
    assert with_basis({**FEATURES, "basis_rate": .5})["basis_rate"] == .5


def test_repair_is_causal_complete_and_repeatable(env):
    loop, pool = env

    async def request(minute, second, strength, agents=("delta", "volume"), event_id=None):
        spec = HypothesisSpec("micro_geometry_consensus", "+".join(agents), 1000, 1, "scientific-v1",
                              {"agents": agents, "regime": "STALE_CONTEXT", "geometry_bucket": "STALE_CONTEXT",
                               "consensus_strength": strength})
        h = await register_hypothesis(pool, spec)
        ts = MS + minute * 60_000 + second * 1000
        payload = {"spec": spec.canonical(), "hypothesis_id": str(h["id"]), "split_key": "2026-W52",
                   "regime": "STALE_CONTEXT", "geometry_bucket": "STALE_CONTEXT", "agents": list(agents), "strength": strength}
        rid = uuid.uuid4()
        await pool.execute("""INSERT INTO scientific_outcome_requests(id,event_id,hypothesis_fingerprint,symbol,event_ts_ms,
          due_ts_ms,horizon_ms,reference_price,event_type,payload,status,observed_ts_ms,return_bps)
          VALUES($1,$2,$3,'BTCUSDT',$4,$4::bigint+1000,1000,100,'micro_geometry_consensus',$5::jsonb,'DONE',$4::bigint+1000,2)""",
                           rid, event_id or str(rid), spec.fingerprint(), ts, json.dumps(payload))
        await record_evidence(pool, h["id"], spec, await _aggregate_evidence(
            pool, spec, spec.fingerprint(), "BTCUSDT", "STALE_CONTEXT", "2026-W52", 1.0))
        return rid

    async def go():
        # Minutes 0..39 quiet; from 40 returns are ten times larger.
        for m in range(60):
            r = (.0001 if m < 40 else .003) * (1 if m % 2 else -1)
            await pool.execute("""INSERT INTO market_features_1m(symbol,ts,eligible,quality_status,features,capabilities)
              VALUES('BTCUSDT',$1,true,'GOOD',$2::jsonb,'{}')""", T0 + timedelta(minutes=m),
                               json.dumps({**FEATURES, "return_1m": r}))
        quiet = [await request(30, s, 3.0 + s / 100) for s in (1, 2, 3)]
        loud = await request(50, 1, 3.5)
        before = await request(0, 30, 3.5)     # no minute had closed yet
        spurious = await request(30, 5, 1.7e12)
        # One signal written twice within a millisecond, differing only in strength.
        await pool.execute("UPDATE scientific_outcome_requests SET event_id='twin' WHERE id=$1", quiet[0])
        twin = await request(30, 1, 3.011, event_id="twin")
        count = await pool.fetchval("SELECT count(*) FROM scientific_hypotheses")
        assert await repair_outcomes(pool) == 7
        rows = {r["id"]: json.loads(r["payload"]) for r in await pool.fetch(
            "SELECT id,payload FROM scientific_outcome_requests")}
        assert {rows[i]["regime"] for i in quiet} == {"NORMAL"} and rows[loud]["regime"] == "HIGH"
        assert rows[before]["regime"] == "STALE_CONTEXT"
        assert rows[spurious]["strength"] is None and rows[spurious]["repair"]["strength"] == 1.7e12
        assert len({rows[i]["hypothesis_id"] for i in quiet}) == 1
        assert rows[twin]["repair"]["duplicate"] is True and "duplicate" not in rows[quiet[0]]["repair"]
        assert rows[twin]["hypothesis_id"] != rows[quiet[0]]["hypothesis_id"]
        evidence = await pool.fetchrow("""SELECT sample_count,regime FROM scientific_hypothesis_evidence
          WHERE hypothesis_id=$1""", uuid.UUID(rows[quiet[0]]["hypothesis_id"]))
        assert tuple(evidence) == (3, "NORMAL")
        assert await pool.fetchval("SELECT count(*) FROM scientific_hypotheses WHERE status='SUPERSEDED'") == count
        assert await pool.fetchval("""SELECT count(*) FROM scientific_hypothesis_evidence
          WHERE metrics ? 'superseded'""") == count
        assert await repair_outcomes(pool) == 0

        # The live path writes the same identity the repair produced.
        o = ScientificResearchOrchestrator()
        spec = rows[quiet[0]]["spec"]["parameters"]
        assert json.loads(json.dumps(hypothesis_parameters(("volume", "delta"), "NORMAL", spec["geometry_bucket"], 3.1))) == spec
        assert o.cost_bps == 15.0
    loop.run_until_complete(go())


def test_evidence_that_passed_on_one_basis_point_is_judged_with_real_costs(env):
    loop, pool = env

    async def go():
        async def hypothesis(name, returns, key="BTCUSDT|NORMAL|2026-W52|1000"):
            spec = HypothesisSpec("micro_geometry_consensus", name, 1000, -1, "scientific-v1", {"agents": [name]})
            h = await register_hypothesis(pool, spec)
            for i, r in enumerate(returns):
                rid = uuid.uuid4()
                await pool.execute("""INSERT INTO scientific_outcome_requests(id,event_id,hypothesis_fingerprint,symbol,
                  event_ts_ms,due_ts_ms,horizon_ms,reference_price,event_type,payload,status,observed_ts_ms,return_bps)
                  VALUES($1,$2,$3,'BTCUSDT',$4,$4::bigint+1000,1000,100,'micro_geometry_consensus',$5::jsonb,'DONE',
                  $4::bigint+1000,$6)""", rid, str(rid), spec.fingerprint(), MS + i * 1000,
                                   json.dumps({"regime": "NORMAL", "split_key": "2026-W52"}), r)
            await record_evidence(pool, h["id"], spec, Evidence(
                key, "BTCUSDT", "NORMAL", "2026-W52", len(returns), sum(returns) / len(returns), 1.0, 1.0,
                "2026-12-26 00:00:00+00:00"))
            return h["id"]

        async def state(h):
            r = await pool.fetchrow("""SELECT h.status,e.passed,e.cost_bps,e.hit_rate,e.dataset_cutoff
              FROM scientific_hypotheses h JOIN scientific_hypothesis_evidence e ON e.hypothesis_id=h.id WHERE h.id=$1""", h)
            return tuple(r)
        cutoff = datetime(2026, 12, 26, tzinfo=timezone.utc)
        small, large = await hypothesis("small", [-4.0] * 40), await hypothesis("large", [-40.0] * 30 + [-2.0] * 10)
        mined = await hypothesis("mined", [-5.0] * 40, "BTCUSDT|NORMAL|2026-W52|1000|miner")
        assert await state(small) == ("OBSERVED", True, 1.0, 1.0, cutoff)
        await repair_outcomes(pool)
        assert await state(small) == ("CANDIDATE", False, 15.0, 0.0, cutoff)
        assert await state(large) == ("OBSERVED", True, 15.0, .75, cutoff)
        assert (await state(mined))[:3] == ("CANDIDATE", False, 15.0)
        first = await pool.fetch("SELECT id,created_at FROM scientific_hypothesis_evidence ORDER BY id")
        await repair_outcomes(pool)
        assert await pool.fetch("SELECT id,created_at FROM scientific_hypothesis_evidence ORDER BY id") == first
    loop.run_until_complete(go())


def test_every_live_module_charges_the_real_round_trip():
    from grid.book_tape_paper import BookTapePaperLearner
    from grid.scientific_pattern_miner import ScientificPatternMiner, directional_stats
    assert {x().cost_bps for x in (BookTapePaperLearner, ScientificPatternMiner, ScientificResearchOrchestrator)} == {15.0}
    assert directional_stats([20.0, 20.0], 1)["mean_net_bps"] == 5.0
