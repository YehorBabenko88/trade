"""Promotion gate from research hypotheses to deterministic simulation only.

Simulation adapters are registered by hypothesis method (``ADAPTERS``):

* ``combinatorial-v1``: the exact event matcher (``scientific-sim-v1``) on
  stored micro-geometry outcomes after the hypothesis' evidence cutoff.
* ``series-composition-v1`` and ``strategy-spec-v1``: the strict experiment
  protocol (``protocol-v1``): hypothesis -> StrategySpec (Math) -> walk-forward
  with purge/embargo, execution costs, DSR/SPA and baselines on stored
  history (``grid.research_experiments``). The run's verdict maps to
  SIMULATION_PASSED (OOS_RESEARCH_CANDIDATE), SIMULATION_FAILED (REJECTED) or
  WAITING_OOS (INSUFFICIENT_DATA / data not ready); the final holdout stays
  sealed, so no simulation result is a holdout result.

A method without an adapter gets WAITING_OOS with the reason. Nothing here
places orders or grants trading authority.
"""
from __future__ import annotations
import datetime as _dt
import json,uuid
from .scientific_pattern_miner import PatternObservation,tokens,strength_bucket,independent_bucket
from .scientific_simulation import (SimulationConfig,simulate_rows,
    deterministic_bootstrap_drawdowns,promotion_decision,config_json)

SIMULATION_VERSION="scientific-sim-v1"
PROTOCOL_SIMULATION_VERSION="protocol-v1"
PROTOCOL_METHODS=("series-composition-v1","strategy-spec-v1")
# Adapter registry: hypothesis method -> ScientificSimulationGate method name.
ADAPTERS={"combinatorial-v1":"_simulate_combinatorial",
          "series-composition-v1":"_simulate_protocol",
          "strategy-spec-v1":"_simulate_protocol"}
PROTOCOL_ENQUEUE_LIMIT=8
PROTOCOL_VERDICT_STATUS={"OOS_RESEARCH_CANDIDATE":"SIMULATION_PASSED","REJECTED":"SIMULATION_FAILED",
                         "INSUFFICIENT_DATA":"WAITING_OOS"}

class ScientificSimulationGate:
    def __init__(self,pool,config=None):
        self.pool=pool;self.config=config or SimulationConfig()

    async def enqueue_validated(self,dataset_cutoff):
        rows=await self.pool.fetch("""SELECT id FROM scientific_hypotheses
          WHERE status='VALIDATED' AND research_only=true""")
        made=0
        for r in rows:
            tag=await self.pool.execute("""INSERT INTO scientific_simulation_runs(
              id,hypothesis_id,simulation_version,config,dataset_cutoff)
              VALUES($1,$2,$3,$4::jsonb,$5)
              ON CONFLICT(hypothesis_id,simulation_version,dataset_cutoff) DO NOTHING""",
              uuid.uuid4(),r["id"],SIMULATION_VERSION,config_json(self.config),dataset_cutoff)
            if str(tag).endswith("1"):made+=1
        # A new dataset cutoff gets a distinct run; keep older WAITING_OOS
        # records immutable for reproducibility and auditability.
        return made

    async def enqueue_protocol_candidates(self,dataset_cutoff):
        """Queue protocol runs for series-composition / strategy-spec hypotheses.

        These methods are screened by their own OOS pipeline and never collect
        combinatorial evidence, so non-rejected hypotheses (CANDIDATE or
        VALIDATED) are queued directly. The cutoff is floored to the UTC day:
        at most one protocol run per hypothesis and day (bounded work)."""
        day=_floor_day(dataset_cutoff)
        rows=await self.pool.fetch("""SELECT h.id FROM scientific_hypotheses h
          WHERE h.method=ANY($1::text[]) AND h.status IN ('CANDIDATE','VALIDATED') AND h.research_only=true
            AND NOT EXISTS(SELECT 1 FROM scientific_simulation_runs r WHERE r.hypothesis_id=h.id
              AND r.simulation_version=$2 AND r.dataset_cutoff=$3)
          ORDER BY h.updated_at DESC LIMIT $4""",list(PROTOCOL_METHODS),PROTOCOL_SIMULATION_VERSION,day,
          PROTOCOL_ENQUEUE_LIMIT)
        made=0
        for r in rows:
            tag=await self.pool.execute("""INSERT INTO scientific_simulation_runs(
              id,hypothesis_id,simulation_version,config,dataset_cutoff)
              VALUES($1,$2,$3,$4::jsonb,$5)
              ON CONFLICT(hypothesis_id,simulation_version,dataset_cutoff) DO NOTHING""",
              uuid.uuid4(),r["id"],PROTOCOL_SIMULATION_VERSION,
              json.dumps({"protocol":"math.experiment.protocol.v1"},separators=(",",":")),day)
            if str(tag).endswith("1"):made+=1
        return made

    async def run_queued(self,limit=4):
        rows=await self.pool.fetch("""SELECT id,hypothesis_id,dataset_cutoff,simulation_version
          FROM scientific_simulation_runs
          WHERE status='QUEUED' OR
            (status='RUNNING' AND started_at < now() - interval '24 hours')
          ORDER BY created_at LIMIT $1""",max(1,int(limit)))
        out=[]
        for r in rows:
            version=r.get("simulation_version") if hasattr(r,"get") else None
            out.append(await self.run_one(r["id"],r["hypothesis_id"],r["dataset_cutoff"],version))
        return out

    async def run_one(self,run_id,hypothesis_id,dataset_cutoff,simulation_version=None):
        # Reclaim an abandoned run only after its prior owner has had a
        # generous opportunity to finish. Attempt fencing rejects stale writes.
        # The 24-hour timeout is a recovery backstop, not a heartbeat lease.
        attempt_id=uuid.uuid4()
        claimed=await self.pool.fetchval("""UPDATE scientific_simulation_runs
          SET status='RUNNING',started_at=now(),completed_at=NULL,attempt_id=$2
          WHERE id=$1 AND (status='QUEUED' OR
            (status='RUNNING' AND started_at < now() - interval '24 hours'))
          RETURNING id""",run_id,attempt_id)
        if claimed is None:
            return {"run_id":str(run_id),"status":"SKIPPED_NOT_QUEUED"}
        if simulation_version==PROTOCOL_SIMULATION_VERSION:
            # Protocol runs evaluate stored history with their own walk-forward
            # split (no evidence cutoff): the hypothesis need not be VALIDATED.
            h=await self.pool.fetchrow("""SELECT id,method,pattern,horizon_ms,direction,definition,status
              FROM scientific_hypotheses WHERE id=$1""",hypothesis_id)
            if not h or str(h["status"]) not in ("CANDIDATE","VALIDATED"):
                return await self._fail(run_id,attempt_id,"hypothesis is rejected or missing")
            if ADAPTERS.get(str(h["method"]))!="_simulate_protocol":
                return await self._waiting(run_id,attempt_id,f"no protocol adapter for method {h['method']}")
            return await self._simulate_protocol(run_id,attempt_id,h,dataset_cutoff)
        oos_start=await self.pool.fetchval("""SELECT max(dataset_cutoff)
          FROM scientific_hypothesis_evidence WHERE hypothesis_id=$1 AND passed=true""",hypothesis_id)
        if oos_start is None:
            return await self._waiting(run_id,attempt_id,"validated hypothesis has no fixed evidence cutoff")
        await self.pool.execute("UPDATE scientific_simulation_runs SET oos_start=$2 WHERE id=$1 AND attempt_id=$3",run_id,oos_start,attempt_id)
        h=await self.pool.fetchrow("""SELECT method,pattern,horizon_ms,direction,definition,status
          FROM scientific_hypotheses WHERE id=$1""",hypothesis_id)
        if not h or str(h["status"])!="VALIDATED":
            return await self._fail(run_id,attempt_id,"hypothesis is no longer VALIDATED")
        adapter=ADAPTERS.get(str(h["method"]))
        if adapter is None:
            return await self._waiting(run_id,attempt_id,
              f"no simulation adapter registered for method {h['method']} "
              f"(registered: {', '.join(sorted(ADAPTERS))})")
        if adapter=="_simulate_protocol":
            h=dict(h);h["id"]=hypothesis_id
            return await self._simulate_protocol(run_id,attempt_id,h,dataset_cutoff)
        return await self._simulate_combinatorial(run_id,attempt_id,h,oos_start,dataset_cutoff)

    async def _simulate_combinatorial(self,run_id,attempt_id,h,oos_start,dataset_cutoff):
        """Exact matcher for ``combinatorial-v1`` (scientific-sim-v1)."""
        definition=_dict(h["definition"]);params=definition.get("parameters") or {}
        wanted=set(str(x) for x in params.get("tokens") or ())
        rows=await self.pool.fetch("""SELECT symbol,event_ts_ms,return_bps,payload
          FROM scientific_outcome_requests WHERE status='DONE' AND horizon_ms=$1
            AND to_timestamp(event_ts_ms/1000.0)>$2
            AND to_timestamp(observed_ts_ms/1000.0)<=$3
            AND event_type='micro_geometry_consensus' ORDER BY event_ts_ms""",
            int(h["horizon_ms"]),oos_start,dataset_cutoff)
        matched=[];seen=set();embargo=max(int(h["horizon_ms"]),5000)
        for r in rows:
            p=_dict(r["payload"]);raw=p.get("spec") or {};rp=raw.get("parameters") or {}
            try:
                if int(raw.get("direction",0))!=int(h["direction"]):continue
                o=PatternObservation(str(r["symbol"]),int(r["event_ts_ms"]),str(p.get("split_key","")),
                  str(p.get("regime","UNKNOWN")),str(p.get("geometry_bucket","UNKNOWN")),
                  int(raw["direction"]),tuple(str(x) for x in p.get("agents") or rp.get("agents") or ()),
                  strength_bucket(p.get("strength",rp.get("consensus_strength",0))),float(r["return_bps"]))
            except (KeyError,TypeError,ValueError):continue
            if str(h["method"])=="combinatorial-v1" and not wanted.issubset(set(tokens(o))):continue
            key=(o.symbol,independent_bucket(o.event_ts_ms,embargo))
            if key in seen:continue
            seen.add(key)
            matched.append({"symbol":o.symbol,"event_ts_ms":o.event_ts_ms,"split_key":o.split_key,
                            "return_bps":o.return_bps})
        if len(matched)<self.config.min_trades:
            return await self._waiting(run_id,attempt_id,f"insufficient OOS trades: {len(matched)}/{self.config.min_trades}")
        base=simulate_rows(matched,int(h["direction"]),int(h["horizon_ms"]),self.config,1.0)
        stress=simulate_rows(matched,int(h["direction"]),int(h["horizon_ms"]),self.config,1.75)
        mc=deterministic_bootstrap_drawdowns(
            [x["net_return_bps"] for x in base["trades"]],self.config.monte_carlo_paths,str(run_id),
            float(self.config.position_risk_fraction)/.005)
        passed,checks,p95=promotion_decision(base["metrics"],stress["metrics"],mc,self.config)
        metrics={**base["metrics"],"checks":checks,"monte_carlo_max_dd_p95":p95}
        status="SIMULATION_PASSED" if passed else "SIMULATION_FAILED"
        # Persist all trade rows and the final run status as one atomic unit.
        # A crash or SQL error must not expose a completed run with partial trades.
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # Lock and fence the current attempt before writing any results.
                owner=await conn.fetchval("""SELECT id FROM scientific_simulation_runs
                  WHERE id=$1 AND status='RUNNING' AND attempt_id=$2 FOR UPDATE""",
                  run_id,attempt_id)
                if owner is None:
                    return {"run_id":str(run_id),"status":"SKIPPED_STALE_ATTEMPT"}
                # A reclaimed run must replace, never mix, old and new results.
                await conn.execute("DELETE FROM scientific_simulation_trades WHERE run_id=$1",run_id)
                for t in base["trades"]:
                    await conn.execute("""INSERT INTO scientific_simulation_trades(
                      run_id,ordinal,symbol,event_ts_ms,split_key,raw_return_bps,net_return_bps,
                      fill_fraction,fee_bps,spread_bps,slippage_bps,latency_bps,funding_bps,equity_after)
                      VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)
                      ON CONFLICT(run_id,ordinal) DO NOTHING""",run_id,t["ordinal"],t["symbol"],
                      t["event_ts_ms"],t["split_key"],t["raw_return_bps"],t["net_return_bps"],
                      t["fill_fraction"],t["fee_bps"],t["spread_bps"],t["slippage_bps"],t["latency_bps"],
                      t["funding_bps"],t["equity_after"])
                await conn.execute("""UPDATE scientific_simulation_runs SET status=$2,
                  metrics=$3::jsonb,stress_metrics=$4::jsonb,reason=$5,completed_at=now()
                  WHERE id=$1 AND status='RUNNING' AND attempt_id=$6""",
                  run_id,status,json.dumps(metrics,separators=(",",":")),
                  json.dumps(stress["metrics"],separators=(",",":")),
                  None if passed else "one or more promotion checks failed",attempt_id)
        return {"run_id":str(run_id),"status":status,"metrics":metrics,"stress":stress["metrics"]}

    async def _simulate_protocol(self,run_id,attempt_id,h,dataset_cutoff):
        """Experiment-protocol adapter (series-composition-v1, strategy-spec-v1)."""
        from . import research_experiments as rx
        cutoff_ms=int(_floor_day(dataset_cutoff).timestamp()*1000)
        try:
            out=await rx.run_for_hypothesis(self.pool,dict(h),cutoff_ms)
        except rx.ExperimentRefused as exc:
            return await self._fail(run_id,attempt_id,f"strategy spec refused: {exc.code} {exc.detail}"[:500])
        if out["state"]=="WAITING":
            return await self._waiting(run_id,attempt_id,out["reason"])
        if out["state"]=="FAILED":
            return await self._fail(run_id,attempt_id,out["reason"])
        view=out["experiment"];verdict=out["verdict"]
        status=PROTOCOL_VERDICT_STATUS.get(verdict,"WAITING_OOS")
        result=view.get("result") or {}
        metrics={"adapter":"experiment-protocol","experiment_id":view["experiment_id"],
                 "spec_sha256":view["spec_sha256"],"verdict":verdict,"reasons":result.get("reasons"),
                 "oos":view.get("oos"),"deflated_sharpe_ratio":view.get("deflated_sharpe_ratio"),
                 "spa_p_value":view.get("spa_p_value"),"holdout":"SEALED",
                 "trading_authorized":False,"execution_authority":False}
        rows=protocol_trade_rows(out.get("trades") or [])
        reason=None if status=="SIMULATION_PASSED" else "; ".join(result.get("reasons") or [verdict])[:500]
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                owner=await conn.fetchval("""SELECT id FROM scientific_simulation_runs
                  WHERE id=$1 AND status='RUNNING' AND attempt_id=$2 FOR UPDATE""",run_id,attempt_id)
                if owner is None:
                    return {"run_id":str(run_id),"status":"SKIPPED_STALE_ATTEMPT"}
                await conn.execute("DELETE FROM scientific_simulation_trades WHERE run_id=$1",run_id)
                for t in rows:
                    await conn.execute("""INSERT INTO scientific_simulation_trades(
                      run_id,ordinal,symbol,event_ts_ms,split_key,raw_return_bps,net_return_bps,
                      fill_fraction,fee_bps,spread_bps,slippage_bps,latency_bps,funding_bps,equity_after)
                      VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)
                      ON CONFLICT(run_id,ordinal) DO NOTHING""",run_id,*t)
                await conn.execute("""UPDATE scientific_simulation_runs SET status=$2,
                  metrics=$3::jsonb,reason=$4,completed_at=now()
                  WHERE id=$1 AND status='RUNNING' AND attempt_id=$5""",
                  run_id,status,json.dumps(metrics,separators=(",",":"),default=str),reason,attempt_id)
        return {"run_id":str(run_id),"status":status,"metrics":metrics}

    async def _waiting(self,run_id,attempt_id,reason):
        await self.pool.execute("""UPDATE scientific_simulation_runs SET status='WAITING_OOS',
          reason=$2,completed_at=now() WHERE id=$1 AND attempt_id=$3
          AND status='RUNNING'""",run_id,str(reason),attempt_id)
        return {"run_id":str(run_id),"status":"WAITING_OOS","reason":str(reason)}

    async def _fail(self,run_id,attempt_id,reason):
        await self.pool.execute("""UPDATE scientific_simulation_runs SET status='SIMULATION_FAILED',
          reason=$2,completed_at=now() WHERE id=$1 AND attempt_id=$3
          AND status='RUNNING'""",run_id,str(reason),attempt_id)
        return {"run_id":str(run_id),"status":"SIMULATION_FAILED","reason":str(reason)}

def _floor_day(value):
    if isinstance(value,_dt.datetime):
        v=value if value.tzinfo else value.replace(tzinfo=_dt.timezone.utc)
        v=v.astimezone(_dt.timezone.utc)
        return v.replace(hour=0,minute=0,second=0,microsecond=0)
    raise TypeError("dataset_cutoff must be a datetime")


def protocol_trade_rows(trades):
    """Protocol trades as scientific_simulation_trades value tuples (sans run_id)."""
    out=[];equity=1.0
    for n,t in enumerate(trades,1):
        try:
            notional=float(t["notional"])
            if notional<=0:continue
            gross=float(t.get("gross_pnl") or 0.0)/notional*1e4
            net=float(t["net_pnl"])/notional*1e4
            fee=float(t.get("fees") or 0.0)/notional*1e4
            spread=float(t.get("spread_cost") or 0.0)/notional*1e4
            slip=float(t.get("slippage_cost") or 0.0)/notional*1e4
            fund=float(t.get("funding") or 0.0)/notional*1e4
        except (KeyError,TypeError,ValueError,ZeroDivisionError):
            continue
        equity*=1+net/1e4
        out.append((n,str(t["symbol"]),int(t["entry_t"]),str(t.get("regime") or "UNKNOWN"),gross,net,1.0,fee,
                    spread,slip,0.0,fund,equity))
    return out


def _dict(v):
    if isinstance(v,dict):return v
    if isinstance(v,str):
        try:
            x=json.loads(v);return x if isinstance(x,dict) else {}
        except (ValueError,TypeError):return {}
    try:return dict(v) if v is not None else {}
    except (TypeError,ValueError):return {}
