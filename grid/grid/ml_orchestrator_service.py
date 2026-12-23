import asyncio,logging,socket,uuid
from .ml_concurrency import acquire_service_lease
from .ml_adaptive_load import AdaptiveConcurrency
from .runtime_gate import market_work_allowed
log=logging.getLogger("ml_orchestrator")

STARTING="STARTING"; RECOVERING="RECOVERING"; OBSERVING="OBSERVING"
DISPATCHING="DISPATCHING"; DEGRADED="DEGRADED"; DRAINING="DRAINING"

class MLOrchestratorService:
    """Control loop only. Heavy compute belongs to leased compute workers."""
    def __init__(self,pool,dispatcher,health_reader,interval=5):
        self.pool=pool; self.dispatcher=dispatcher; self.health_reader=health_reader
        self.interval=float(interval); self.owner=f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
        self.state=STARTING; self.stop_event=asyncio.Event()
        # Fleet-wide cap on running ML/Math jobs; each job is still placed only
        # on a PC with enough measured headroom (ml_resource_scheduler).
        from .config import settings
        limit=max(1,int(settings.compute_max_concurrent_jobs))
        self.concurrency=AdaptiveConcurrency(min_workers=0,max_workers=limit,step=max(1,limit//8))

    async def recover(self):
        self.state=RECOVERING
        # Reconciliation and reservation cleanup are one transaction. A running
        # job with a valid lease keeps its reservation; terminal/requeued jobs
        # cannot retain capacity, even if the old reservation expiry is future.
        async with self.pool.acquire() as c:
            async with c.transaction():
                # Recovery is a writer operation: fence it with the same
                # leader row used by dispatch, inside this transaction.
                await c.execute("SET LOCAL lock_timeout = '5s'")
                owner_ok=await c.fetchval("""SELECT 1 FROM service_leases
                  WHERE service_key='ml-orchestrator-leader' AND owner=$1
                    AND lease_until>clock_timestamp() FOR UPDATE""",self.owner)
                if owner_ok!=1:
                    self.state=OBSERVING
                    return False
                await c.execute("""UPDATE ml_jobs SET status='queued',lease_owner=NULL,lease_until=NULL,
                  not_before=clock_timestamp()+interval '5 seconds',
                  error=COALESCE(error,'recovered after expired lease')
                  WHERE status IN ('running','assigned') AND lease_until<clock_timestamp()
                    AND attempts<max_attempts""")
                await c.execute("""UPDATE ml_jobs SET status='failed',finished_at=clock_timestamp(),
                  lease_until=NULL,error=COALESCE(error,'max attempts exhausted after expired lease')
                  WHERE status IN ('running','assigned') AND lease_until<clock_timestamp()
                    AND attempts>=max_attempts""")
                await c.execute("""DELETE FROM ml_resource_reservations r
                  WHERE r.expires_at<clock_timestamp() OR NOT EXISTS (
                    SELECT 1 FROM ml_jobs j WHERE j.id=r.job_id
                    AND j.status IN ('assigned','running')
                    AND j.lease_until>=clock_timestamp())""")
                still_owner=await c.fetchval("""SELECT lease_until>clock_timestamp()
                  FROM service_leases WHERE service_key='ml-orchestrator-leader'
                    AND owner=$1""",self.owner)
                if not still_owner:
                    raise RuntimeError('ML recovery leadership expired before commit')
        self.state=OBSERVING
        return True

    async def tick(self):
        leader=await acquire_service_lease(self.pool,"ml-orchestrator-leader",self.owner,30,
                                           {"state":self.state})
        if not leader:
            self.state=OBSERVING; return {"leader":False}
        # Only the current leader may reconcile jobs. Repeating this on each
        # tick also recovers leases that expire long after process startup.
        if not await self.recover():
            return {"leader":False,"workers":0}
        h=await self.health_reader()
        workers=self.concurrency.update(float(h.get("cpu_pct",100)),float(h.get("ram_pct",100)),
          float(h.get("db_latency_ms",9999)),float(h.get("db_queue_ratio",1)),
          float(h.get("disk_free_gb",0)))
        if workers<=0:
            self.state=DEGRADED
            return {"leader":True,"workers":0,"health":h}
        # Recovery and health probes can outlast the leadership TTL. Never
        # dispatch on an earlier leadership decision without reacquiring it.
        leader=await acquire_service_lease(self.pool,"ml-orchestrator-leader",self.owner,30,
                                           {"state":self.state})
        if not leader:
            self.state=OBSERVING
            return {"leader":False,"workers":0,"health":h}
        self.state=DISPATCHING
        dispatched=await self.dispatcher(workers,h,leader_owner=self.owner)
        self.state=OBSERVING
        return {"leader":True,"workers":workers,"dispatched":dispatched,"health":h}

    async def run(self):
        while not self.stop_event.is_set():
            try:
                # Fleet pause/stop: no dispatch/recovery until the gate is ACTIVE.
                if await market_work_allowed(self.pool): await self.tick()
            except Exception:
                self.state=DEGRADED; log.exception("orchestrator tick failed")
            try: await asyncio.wait_for(self.stop_event.wait(),timeout=self.interval)
            except asyncio.TimeoutError: pass
        self.state=DRAINING

    def stop(self): self.stop_event.set()
