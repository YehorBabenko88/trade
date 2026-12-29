"""Background CONTROL consumer for the scientific research layer."""
from __future__ import annotations
import asyncio,datetime,json,logging,time
from dataclasses import replace
from .scientific_orchestrator import ScientificResearchOrchestrator
from .scientific_event_router import route_market_event
from .retention_v2 import register_consumer
from .runtime_gate import market_work_allowed
from .control_state import set_consumer_watermarks
from .micro_agents import MicroSignal
from .scientific_mining_scheduler import ScientificMiningScheduler
from .scientific_simulation_gate import ScientificSimulationGate
from .scientific_method_registry import ScientificMethodRegistry,ScientificMethod
from .book_tape_research import VERSION as BOOK_TAPE_VERSION
from .book_tape_paper import BookTapePaperLearner
from .series_research import SeriesResearch
from .scientific_repair import repair_outcomes,with_basis

log=logging.getLogger("scientific_service")

MICRO_AGENTS_SQL="""WITH RECURSIVE keys AS (
  (SELECT symbol,agent FROM micro_agent_signals ORDER BY symbol,agent LIMIT 1)
  UNION ALL
  SELECT n.symbol,n.agent FROM keys k CROSS JOIN LATERAL (
    SELECT symbol,agent FROM micro_agent_signals WHERE (symbol,agent)>(k.symbol,k.agent)
    ORDER BY symbol,agent LIMIT 1) n)
  SELECT x.symbol,x.event_ts,x.agent,x.state,x.score,x.direction,x.features
  FROM keys k CROSS JOIN LATERAL (
    SELECT s.*,max(s.event_ts) OVER() newest FROM (
      SELECT symbol,event_ts,agent,state,score,direction,features FROM micro_agent_signals
      WHERE symbol=k.symbol AND agent=k.agent
        AND (source_event_id IS NULL OR source_event_id<=$1)
        AND ($2::timestamptz IS NULL OR event_ts<=$2)
      ORDER BY event_ts DESC LIMIT 600) s) x
  WHERE x.event_ts>x.newest-interval '7 days' ORDER BY x.symbol,x.agent,x.event_ts"""


class ScientificResearchService:
    def __init__(self,pool,poll_seconds=.25,batch_size=500):
        self.pool=pool;self.poll_seconds=float(poll_seconds);self.batch_size=max(10,int(batch_size))
        self.orchestrator=ScientificResearchOrchestrator()
        self.stop_event=asyncio.Event();self.last_id=0;self.processed=0;self.scheduled=0
        self.errors=0;self.last_event_ts=None;self.started=False;self.repaired=False
        self.mining=ScientificMiningScheduler(pool);self.simulation=ScientificSimulationGate(pool)
        self.methods=ScientificMethodRegistry()
        self.series_research=SeriesResearch(pool);self.last_series_check=0.0;self.series_research_state={'state':'NOT_RUN'}
        # Isolated observational plugin: writes versioned candidate evidence to
        # scientific_method_events; existing consensus/ML/simulation gates stay intact.
        self.book_tape=BookTapePaperLearner()
        self.methods.register(ScientificMethod(
            key="book_tape_research",version=BOOK_TAPE_VERSION,schema_version=1,
            handler=self.book_tape.observe,
            capabilities={"research_only":True,"live_orders":False,
                          "input_events":["trade_tape_250ms"],
                          "profile_kind":"bucket_close_proxy"}))
        self.last_mining_check=0.0;self.last_simulation_check=0.0;self.mining_runs=0;self.simulation_runs=0

    async def start(self):
        if self.started:return
        await register_consumer(self.pool,"market_events","scientific_research",required=False,active=True)
        await self.methods.sync_db(self.pool)
        row=await self.pool.fetchrow("""SELECT state,last_ts FROM observer_checkpoints
          WHERE observer='scientific_research' AND symbol='*'""")
        if row:
            state=_dict(row["state"]);self.last_id=int(state.get("last_id") or 0);self.last_event_ts=row["last_ts"]
            # A retention purge may remove all older events, so MAX(id) is
            # not proof that the checkpoint is corrupt. Only reject an invalid
            # negative cursor; a restored database may legitimately be empty.
            if self.last_id<0:
                raise RuntimeError("scientific checkpoint contains a negative event id")
        else:
            self.last_id=int(await self.pool.fetchval("SELECT COALESCE(max(id),0) FROM market_events") or 0)
            self.last_event_ts=await self.pool.fetchval("SELECT max(event_ts) FROM market_events")
            await self._checkpoint()
        # Recreate volatile state on every startup attempt. Reusing agents
        # after a failed batch would mix uncheckpointed observations with
        # restored history and could distort subsequent scientific signals.
        self.orchestrator=ScientificResearchOrchestrator()
        # The built-in observational learner also holds mutable history.
        # Replace its bound handler on retry without discarding third-party
        # scientific methods registered on the existing registry.
        self.book_tape=BookTapePaperLearner()
        method=self.methods.methods["book_tape_research"]
        self.methods.methods["book_tape_research"]=replace(
            method,handler=self.book_tape.observe)
        # Hydrate only state known to be at-or-before the durable source checkpoint.
        await self._hydrate_features()
        await self._hydrate_micro_agents()
        self.started=True

    async def _hydrate_micro_agents(self):
        # K-1: the 7-day horizon is measured back from each (symbol, agent)'s own
        # newest checkpointed signal (exchange time), not from the database clock:
        # replayed or delayed history would otherwise hydrate nothing.
        # Each agent's newest 600 rows come from the (symbol,agent,event_ts) index:
        # a window over the whole table outlived the pool's timeout and stopped the start.
        rows=await self.pool.fetch(MICRO_AGENTS_SQL,
          int(self.last_id),self.last_event_ts)
        groups={}
        latest={}
        for r in rows:
            key=(str(r["symbol"]),str(r["agent"]))
            features=_dict(r["features"])
            groups.setdefault(key,[]).append((r,features))
            latest[key]=(r,features)
        mapping={
            "oi":(self.orchestrator.oi_agent,"oi_return_per_s"),
            "delta":(self.orchestrator.delta_agent,"delta_ratio"),
            "book_velocity":(self.orchestrator.book_agent,"book_update_rate"),
            "large_order":(self.orchestrator.wall_agent,"wall_ratio"),
            "volume":(self.orchestrator.volume_agent,"volume"),
        }
        for (symbol,agent_name),items in groups.items():
            pair=mapping.get(agent_name)
            if pair is not None:
                agent,key=pair
                agent.restore(symbol,[f.get(key) for _,f in items if f.get(key) is not None])
            row,features=items[-1]
            if agent_name=="oi" and features.get("oi") is not None:
                self.orchestrator.oi_agent.restore_prev(
                    symbol,int(row["event_ts"].timestamp()*1000),features["oi"])
            self.orchestrator.consensus.last[symbol][agent_name]=MicroSignal(
                agent_name,symbol,int(row["event_ts"].timestamp()*1000),str(row["state"]),
                float(row["score"]),int(row["direction"]),features)

    async def _hydrate_features(self):
        # Newest 128 eligible GOOD rows per symbol, oldest first. Symbols come
        # from a loose index scan and each symbol's rows from a LATERAL
        # ORDER BY ts DESC LIMIT over market_features_1m_hydrate_idx, so no
        # window function sorts every eligible row (that spilled ~830 MB).
        rows=await self.pool.fetch("""WITH RECURSIVE symbols AS (
          (SELECT symbol FROM market_features_1m
            WHERE eligible AND quality_status='GOOD' ORDER BY symbol LIMIT 1)
          UNION ALL
          SELECT (SELECT f.symbol FROM market_features_1m f
                   WHERE f.eligible AND f.quality_status='GOOD' AND f.symbol>s.symbol
                   ORDER BY f.symbol LIMIT 1)
          FROM symbols s WHERE s.symbol IS NOT NULL)
          SELECT r.symbol,r.ts,r.quality_status,r.features
          FROM symbols s CROSS JOIN LATERAL (
            SELECT f.symbol,f.ts,f.quality_status,f.features FROM market_features_1m f
            WHERE f.symbol=s.symbol AND f.eligible AND f.quality_status='GOOD'
              AND ($1::timestamptz IS NULL OR f.ts<=$1)
            ORDER BY f.ts DESC LIMIT 128) r
          WHERE s.symbol IS NOT NULL
          ORDER BY r.symbol,r.ts""",self.last_event_ts)
        for r in rows:
            features=with_basis(_dict(r["features"]))
            ts_ms=int(r["ts"].timestamp()*1000)
            self.orchestrator.ingest_feature_row(r["symbol"],ts_ms,features,r["quality_status"],"market_features_1m")

    async def _checkpoint(self):
        state=json.dumps({"last_id":int(self.last_id),"processed":int(self.processed),
                          "scheduled":int(self.scheduled),"errors":int(self.errors)},separators=(",",":"))
        await self.pool.execute("""INSERT INTO observer_checkpoints(observer,symbol,last_ts,state)
          VALUES('scientific_research','*',$1,$2::jsonb)
          ON CONFLICT(observer,symbol) DO UPDATE SET last_ts=EXCLUDED.last_ts,
          state=EXCLUDED.state,updated_at=now()""",self.last_event_ts,state)

    def ingest_feature_row(self,row,built):
        ts=built.get("ts") or row.get("ts")
        ts_ms=int(ts.timestamp()*1000) if hasattr(ts,"timestamp") else int(ts)
        return self.orchestrator.ingest_feature_row(
            row["symbol"],ts_ms,built.get("features") or {},
            built.get("quality_status") or row.get("quality_status","UNKNOWN"),"live_unified")

    async def repair(self):
        """Correct records of earlier versions before new ones join them."""
        try:await repair_outcomes(self.pool)
        except asyncio.CancelledError:raise
        except Exception:
            log.exception("scientific record repair failed",extra={"event":"scientific_repair_failed"})

    async def run_once(self):
        if not self.started:await self.start()
        rows=await self.pool.fetch("""SELECT id,symbol,event_ts,event_type,payload FROM market_events
          WHERE id>$1 ORDER BY id LIMIT $2""",int(self.last_id),int(self.batch_size))
        if not rows:return 0
        watermarks={}
        try:
            for r in rows:
                payload=_dict(r["payload"]);ts_ms=int(r["event_ts"].timestamp()*1000)
                split_key=_split_key(r["event_ts"])
                result=await route_market_event(
                    self.orchestrator,self.pool,r["symbol"],ts_ms,r["event_type"],payload,split_key,int(r["id"]))
                # Optional scientific plugins are fault-isolated: their failure is
                # journaled/quarantined and cannot block the core event checkpoint.
                await self.methods.dispatch(self.pool,{
                    "source_event_id":int(r["id"]),"symbol":r["symbol"],"event_ts":r["event_ts"],
                    "event_type":r["event_type"],"payload":payload,"split_key":split_key})
                self.processed+=1;self.scheduled+=int(result.get("scheduled") or 0)
                self.last_id=int(r["id"]);self.last_event_ts=r["event_ts"]
                watermarks[r["symbol"]]=r["event_ts"]
        except BaseException:
            # Invalidate all volatile state if any event in the batch fails.
            # The next run reloads the durable cursor and rebuilds agents.
            self.started=False
            raise
        try:
            await self._checkpoint()
        except BaseException:
            # The database may still be unavailable: avoid a second query
            # that could mask the original checkpoint failure. start() will
            # reload the durable cursor and rebuild volatile agents on retry.
            self.started=False
            raise
        await set_consumer_watermarks(self.pool,[
            ("market_events","scientific_research",sym,ts,False) for sym,ts in watermarks.items()])
        return len(rows)

    async def run(self):
        while not self.stop_event.is_set():
            try:
                # Fleet pause/stop: consume no events and run no mining/simulation
                # until the gate is ACTIVE again.
                if not await market_work_allowed(self.pool):
                    try:await asyncio.wait_for(self.stop_event.wait(),timeout=max(1.0,self.poll_seconds))
                    except asyncio.TimeoutError:pass
                    continue
                if not self.repaired:
                    await self.repair();self.repaired=True
                n=await self.run_once()
                # Re-check between units: a pause during the batch stops mining/simulation.
                if not await market_work_allowed(self.pool):continue
                now=time.monotonic()
                if now-self.last_series_check>=60:
                    self.last_series_check=now
                    try:self.series_research_state=await self.series_research.run_once()
                    except asyncio.CancelledError:raise
                    except Exception:
                        self.errors+=1
                        self.series_research_state={'state':'ERROR'}
                        log.exception('series composition failed',extra={'event':'series_composition_failed'})
                    if not await market_work_allowed(self.pool):continue
                if now-self.last_mining_check>=3600:
                    # Isolate research failures from the independent simulation queue.
                    # Back off a failed mining attempt rather than retrying in a hot loop.
                    self.last_mining_check=now
                    try:
                        mined=await self.mining.run_closed_split_once()
                        self.mining_runs+=len(mined.get("runs") or [])
                        cutoff=mined["dataset_cutoff"]
                        await self.simulation.enqueue_validated(cutoff)
                        # Series-composition / strategy-spec hypotheses go to the
                        # experiment-protocol adapter (bounded, one run per day).
                        protocol=getattr(self.simulation,"enqueue_protocol_candidates",None)
                        if protocol is not None:
                            await protocol(cutoff)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        self.errors+=1
                        log.exception("scientific mining failed",extra={"event":"scientific_mining_failed"})
                    if not await market_work_allowed(self.pool):continue
                if now-self.last_simulation_check>=30:
                    self.last_simulation_check=now
                    try:
                        simulated=await self.simulation.run_queued(limit=1)
                        self.simulation_runs+=len(simulated)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        self.errors+=1
                        log.exception("scientific simulation queue failed",extra={"event":"scientific_simulation_queue_failed"})
                if not n:await asyncio.sleep(self.poll_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.errors+=1
                log.exception("scientific consumer failed",extra={"event":"scientific_consumer_failed"})
                await asyncio.sleep(max(1.0,self.poll_seconds))

    def stop(self):self.stop_event.set()

    def status(self):
        lag=None
        if self.last_event_ts is not None:
            lag=max(0.0,time.time()-self.last_event_ts.timestamp())
        return {"started":self.started,"last_event_id":int(self.last_id),
                "processed":int(self.processed),"scheduled_outcomes":int(self.scheduled),
                "errors":int(self.errors),"mining_runs":int(self.mining_runs),
                "simulation_runs":int(self.simulation_runs),
                "series_research":self.series_research_state,
                "lag_seconds":round(lag,2) if lag is not None else None}

def _split_key(ts):
    iso=ts.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"

def _dict(v):
    if isinstance(v,dict):return v
    if isinstance(v,str):
        try:
            x=json.loads(v);return x if isinstance(x,dict) else {}
        except (ValueError,TypeError):return {}
    try:return dict(v) if v is not None else {}
    except (TypeError,ValueError):return {}
