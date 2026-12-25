import asyncio
import hashlib
import json
import aiohttp
import os

from .config import settings
from .event_clock import validate_event_milliseconds
from .micro_ingest_limits import MAX_BATCH_BYTES, MAX_BATCH_EVENTS
from .resources import NODE_ID
from .segment_wal import SegmentWAL
from .write_queue import BoundedWriteQueue


class MicroEventStorage:
    """Durable remote sink for high-frequency research events.

    Workers remain DB-less. Events are first appended to a dedicated WAL and
    acknowledged only after CONTROL accepts them.
    """
    def __init__(self):
        root=os.path.join(
            os.getenv("ProgramData",os.getcwd()),
            "BybitClusterGrid",
            "micro-spool",
        )
        self.spool=SegmentWAL(
            root,
            max_bytes=int(settings.micro_event_spool_max_gb*1024**3),
        )
        self.http=None
        self.replay_task=None
        self.replay_done=asyncio.Event(); self.replay_done.set()
        self.replay_ids=set()
        # Preserve WAL ID order across concurrent producers until queue admission.
        self._enqueue_lock=asyncio.Lock()
        self._admissions=set()
        self._closing=False
        self._admission_fault=False
        self._last_replay_send=0.0
        self.replay_started_at=0.0
        self.replay_sent=0
        self.replay_rate=float(settings.replay_micro_per_second)
        self._batch_supported=True
        self.write_queue=BoundedWriteQueue(
            self._save_batch,
            maxsize=20000,
            workers=1,
            batch_size=MAX_BATCH_EVENTS,
        )

    async def start(self):
        self.http=aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        await self.write_queue.start()
        pending=self.spool.iter_recover()
        self.replay_done.clear()
        self.replay_task=asyncio.create_task(self._replay(pending))

    async def _replay(self,pending):
        try:
            self.replay_started_at=asyncio.get_running_loop().time()
            self.replay_sent=0
            # Deterministic node jitter prevents all agents from hammering CONTROL
            # in the same second after a fleet/network outage.
            jitter=max(0.0,float(settings.replay_start_jitter_seconds))
            if jitter:
                seed=int(hashlib.sha256(NODE_ID.encode("utf-8")).hexdigest()[:8],16)
                await asyncio.sleep((seed%10000)/10000.0*jitter)
            for record_id,row in pending:
                self.replay_ids.add(record_id)
                await self.write_queue.put(record_id,row)
            # Recovery is complete only after every recovered WAL record has
            # reached the durable sink and _save_spooled() has ACKed its WAL id.
            await self.write_queue.q.join()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Fail closed: live producers must not overtake an incomplete replay.
            self.replay_done.clear()
            raise
        else:
            self.replay_done.set()

    async def insert_event(self,symbol,event_ts,event_type,payload):
        await self.replay_done.wait()
        if self.spool.ratio()>=settings.spool_critical_ratio:
            raise BufferError("Grid micro-event WAL critical threshold reached; load shedding required")
        row={
            "symbol":symbol,
            "event_ts":validate_event_milliseconds(event_ts),
            "event_type":event_type,
            "payload":payload,
        }
        if getattr(self,'_closing',False):raise RuntimeError('micro-event storage is closing')
        if not hasattr(self,'_admissions'):self._admissions=set()
        # The retained task, not its cancellable caller, owns append -> put:
        # a WAL id that reached disk must also reach the ordered queue, or a
        # later ACK would have to cross it and the pipeline would wedge.
        task=asyncio.create_task(self._admit(row))
        self._admissions.add(task)
        def _done(done):
            self._admissions.discard(done)
            # Observe the exception so it is never reported as unretrieved.
            if not done.cancelled():done.exception()
        task.add_done_callback(_done)
        await asyncio.shield(task)

    async def _admit(self,row):
        async with self._enqueue_lock:
            if getattr(self,'_admission_fault',False):
                raise RuntimeError('micro-event WAL admission requires replay')
            record_id=await self.spool.append(row)
            try:
                await self.write_queue.put(record_id,row)
            except BaseException:
                # An appended id that missed the queue must not be overtaken
                # by newer ids; a fresh owner replays it from the WAL.
                self._admission_fault=True
                raise


    def set_replay_rate(self,rate):
        try:self.replay_rate=max(0.0,float(rate))
        except (TypeError,ValueError):pass

    async def close(self,drain_timeout=5):
        self._closing=True
        tasks=list(getattr(self,'_admissions',()))
        if tasks:
            _,pending=await asyncio.wait(tasks,timeout=max(0.,float(drain_timeout)))
            for task in pending:task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
        if self.replay_task is not None and not self.replay_task.done():
            self.replay_task.cancel()
            await asyncio.gather(self.replay_task,return_exceptions=True)
        self.replay_task=None
        await self.write_queue.close(drain_timeout)
        if self.http is not None:
            await self.http.close(); self.http=None

    async def _save_batch(self,items):
        from .credential_store import node_credential
        record_ids=[record_id for record_id,_ in items]
        replay_count=sum(record_id in self.replay_ids for record_id in record_ids)
        if replay_count:
            rate=float(self.replay_rate)
            while rate<=0:
                await asyncio.sleep(1.0)
                rate=float(self.replay_rate)
            interval=replay_count/max(0.1,rate)
            wait=interval-(asyncio.get_running_loop().time()-self._last_replay_send)
            if wait>0: await asyncio.sleep(wait)
            self._last_replay_send=asyncio.get_running_loop().time()

        headers={
            "X-Grid-Token":settings.grid_shared_token,
            "X-Node-Credential":node_credential(),
            "X-Node-ID":NODE_ID,
        }
        rows=[row for _,row in items]
        if len(rows)>1 and self._batch_supported:
            body=json.dumps(rows,separators=(",",":"),allow_nan=False).encode("utf-8")
            if len(body)<=MAX_BATCH_BYTES:
                status=await self._post("/ingest/events",{**headers,"Content-Type":"application/json"},data=body)
                if status in (404,405):
                    self._batch_supported=False
                elif status==200:
                    rows=[]
                else:
                    raise RuntimeError(f"CONTROL micro-event batch rejected: {status}")
        for row in rows:
            status=await self._post("/ingest/event",headers,json=row)
            if status!=200:
                raise RuntimeError(f"CONTROL micro-event ingest rejected: {status}")
        await self.spool.ack_batch(record_ids)
        self.replay_sent+=replay_count
        self.replay_ids.difference_update(record_ids)

    async def _post(self,path,headers,**body):
        if self.http is None:
            raise RuntimeError("micro-event ingest session is not started")
        async with self.http.post(settings.coordinator_url+path,headers=headers,**body) as response:
            return response.status

    def metrics(self):
        m=self.write_queue.metrics()
        m["spool_bytes"]=self.spool.bytes_used()
        m["spool_ratio"]=self.spool.ratio()
        m["replay_active"]=not self.replay_done.is_set()
        m["replay_backlog_bytes"]=m["spool_bytes"] if m["replay_active"] else 0
        m["replay_rate_per_second"]=float(self.replay_rate)
        elapsed=max(0.0,asyncio.get_running_loop().time()-self.replay_started_at) if self.replay_started_at else 0.0
        m["replay_sent"]=int(self.replay_sent)
        m["replay_elapsed_seconds"]=round(elapsed,1)
        m["replay_observed_per_second"]=round(self.replay_sent/elapsed,2) if elapsed>0 else 0.0
        return m
