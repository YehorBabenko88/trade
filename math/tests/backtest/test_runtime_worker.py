from math_backtest.runtime.worker import WorkerRuntime
from math_backtest.runtime.lifecycle import Lifecycle
from math_backtest.engine.jobs import Job,JobState
from math_backtest.engine.scheduler import Scheduler
from math_backtest.engine.resource_manager import ResourceSnapshot
from math_backtest.persistence.sqlite_state_store import SQLiteStateStore
import logging
GB=1024**3

def _picklable_cpu_executor(job):
    total=0
    for i in range(20000):
        total += (i*i) % 97
    return job.symbol,total

def _hard_exit_executor(job):
    import os
    os._exit(41)
def test_one_failure_is_retryable_and_next_job_completes(tmp_path):
    s=SQLiteStateStore.open(tmp_path/'s.db')
    a=Job.new('x',symbol='BAD',state=JobState.READY); b=Job.new('x',symbol='GOOD',state=JobState.READY)
    s.put_job(a);s.put_job(b)
    def execute(j):
        if j.symbol=='BAD': raise RuntimeError('boom')
    w=WorkerRuntime(s,Scheduler(s),execute,Lifecycle(),logging.getLogger('test'),lambda:ResourceSnapshot(100*GB,100*GB,10*GB))
    assert w.run_once()==2
    assert s.get_job(a.id).state==JobState.RETRYABLE
    assert s.get_job(b.id).state==JobState.COMPLETE
    s.close()

def test_worker_claims_only_jobs_selected_by_scheduler(tmp_path):
    s=SQLiteStateStore.open(tmp_path/'s.db')
    a=Job.new('x',symbol='A',state=JobState.READY); b=Job.new('x',symbol='B',state=JobState.READY)
    s.put_job(a); s.put_job(b)
    class OnlyB:
        def ready_jobs(self,snapshot): return [b]
    seen=[]
    w=WorkerRuntime(s,OnlyB(),lambda j:seen.append(j.symbol),Lifecycle(),logging.getLogger('test'),lambda:ResourceSnapshot(100*GB,100*GB,10*GB))
    assert w.run_once()==1
    assert seen==['B']
    assert s.get_job(a.id).state==JobState.READY


def test_retryable_failure_releases_worker_lease(tmp_path):
    s=SQLiteStateStore.open(tmp_path/'s.db')
    a=Job.new('x',symbol='BAD',resource_key='market:BTCUSDT',state=JobState.READY)
    s.put_job(a)
    w=WorkerRuntime(
        s,Scheduler(s),lambda j:(_ for _ in ()).throw(RuntimeError('boom')),
        Lifecycle(),logging.getLogger('test'),lambda:ResourceSnapshot(100*GB,100*GB,10*GB))
    assert w.run_once()==1
    failed=s.get_job(a.id)
    assert failed.state==JobState.RETRYABLE
    assert failed.lease_owner is None and failed.lease_until is None
    s.close()


def test_worker_runs_independent_jobs_concurrently(tmp_path):
    import threading,time
    s=SQLiteStateStore.open(tmp_path/'s.db')
    jobs=[Job.new('x',symbol=f'S{i}',state=JobState.READY) for i in range(4)]
    for j in jobs: s.put_job(j)
    lock=threading.Lock(); active=0; peak=0
    def execute(j):
        nonlocal active,peak
        with lock:
            active+=1; peak=max(peak,active)
        time.sleep(0.05)
        with lock: active-=1
    w=WorkerRuntime(
        s,Scheduler(s),execute,Lifecycle(),logging.getLogger('test'),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB,0,8),
        execution_mode='thread')
    assert w.run_once()==4
    assert peak>=2
    assert all(s.get_job(j.id).state is JobState.COMPLETE for j in jobs)
    s.close()


def test_auto_mode_can_use_process_pool_for_picklable_executor(tmp_path):
    s=SQLiteStateStore.open(tmp_path/'s.db')
    jobs=[Job.new('backtest',symbol=f'S{i}',state=JobState.READY) for i in range(2)]
    for j in jobs: s.put_job(j)
    w=WorkerRuntime(
        s,Scheduler(s),_picklable_cpu_executor,Lifecycle(),logging.getLogger('test'),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB,0,4),
        execution_mode='auto')
    assert w._pool_kind()=='process'
    assert w.run_once()==2
    assert all(s.get_job(j.id).state is JobState.COMPLETE for j in jobs)
    s.close()


def test_permanent_failure_stops_after_max_attempts(tmp_path):
    s=SQLiteStateStore.open(tmp_path/'s.db')
    job=Job.new('backtest',symbol='BROKEN',state=JobState.READY)
    s.put_job(job)
    def fail(j): raise RuntimeError('deterministic failure')
    w=WorkerRuntime(
        s,Scheduler(s),fail,Lifecycle(),logging.getLogger('test'),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB,0,4),
        execution_mode='thread',max_attempts=3)
    assert w.run_once()==1
    assert s.get_job(job.id).state is JobState.RETRYABLE
    assert w.run_once()==1
    assert s.get_job(job.id).state is JobState.RETRYABLE
    assert w.run_once()==1
    failed=s.get_job(job.id)
    assert failed.state is JobState.FAILED
    assert failed.attempts==3
    assert w.run_once()==0
    s.close()

def test_broken_job_does_not_block_other_symbols(tmp_path):
    s=SQLiteStateStore.open(tmp_path/'s.db')
    bad=Job.new('backtest',symbol='BAD',state=JobState.READY)
    good=Job.new('backtest',symbol='GOOD',state=JobState.READY)
    s.put_job(bad); s.put_job(good)
    def execute(j):
        if j.symbol=='BAD': raise OSError('simulated local database failure')
        return 'ok'
    w=WorkerRuntime(
        s,Scheduler(s),execute,Lifecycle(),logging.getLogger('test'),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB,0,4),
        execution_mode='thread',max_attempts=1)
    assert w.run_once()==2
    assert s.get_job(bad.id).state is JobState.FAILED
    assert s.get_job(good.id).state is JobState.COMPLETE
    s.close()


def test_cluster_worker_refuses_new_work_when_control_plane_heartbeat_fails(tmp_path):
    base=SQLiteStateStore.open(tmp_path/'s.db')
    job=Job.new('backtest',symbol='BTCUSDT',target_node='PC1',state=JobState.READY)
    base.put_job(job)
    class BrokenControlPlane:
        def heartbeat_node(self,*a,**k): raise ConnectionError('postgres unavailable')
        def live_nodes(self,*a,**k): raise ConnectionError('postgres unavailable')
        def list_jobs(self): return base.list_jobs()
        def claim_ready_jobs(self,*a,**k): raise AssertionError('must not claim while control plane is down')
        def put_job(self,j): return base.put_job(j)
    state=BrokenControlPlane()
    w=WorkerRuntime(
        state,Scheduler(state),lambda j:None,Lifecycle(),logging.getLogger('test'),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB,0,4),
        node_id='PC1',execution_mode='thread')
    assert w.run_once()==0
    assert base.get_job(job.id).state is JobState.READY
    assert not w.control_plane_healthy
    base.close()


def test_cluster_worker_recovers_after_control_plane_returns(tmp_path, monkeypatch):
    monkeypatch.setattr('math_backtest.runtime.worker.can_accept_new_work', lambda node_id: True)
    base=SQLiteStateStore.open(tmp_path/'s.db')
    job=Job.new('backtest',symbol='BTCUSDT',target_node='PC1',state=JobState.READY)
    base.put_job(job)
    class FlakyControlPlane:
        def __init__(self): self.up=False
        def heartbeat_node(self,*a,**k):
            if not self.up: raise ConnectionError('postgres unavailable')
        def reconnect(self): self.up=True; return True
        def live_nodes(self,*a,**k): return ('PC1',)
        def list_jobs(self): return base.list_jobs()
        def put_job(self,j): return base.put_job(j)
        def claim_ready_jobs(self,*a,**k): return base.claim_ready_jobs(*a,**k)
        def transition_claimed(self,*a,**k): return base.transition_claimed(*a,**k)
        def get_job(self,*a,**k): return base.get_job(*a,**k)
        def renew_lease(self,*a,**k): return base.renew_lease(*a,**k)
    state=FlakyControlPlane()
    w=WorkerRuntime(
        state,Scheduler(state),lambda j:None,Lifecycle(),logging.getLogger('test'),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB,0,4),
        node_id='PC1',execution_mode='thread')
    assert w.run_once()==0
    assert base.get_job(job.id).state is JobState.READY
    assert w.run_once()==1
    assert base.get_job(job.id).state is JobState.COMPLETE
    assert w.control_plane_healthy
    base.close()


def test_recovered_control_plane_respects_closed_work_schedule(tmp_path, monkeypatch):
    monkeypatch.setattr('math_backtest.runtime.worker.can_accept_new_work', lambda node_id: False)
    base=SQLiteStateStore.open(tmp_path/'s.db')
    job=Job.new('backtest',symbol='BTCUSDT',target_node='PC1',state=JobState.READY)
    base.put_job(job)
    class RecoveredControlPlane:
        def heartbeat_node(self,*a,**k): return True
        def live_nodes(self,*a,**k): return ('PC1',)
        def list_jobs(self): return base.list_jobs()
        def put_job(self,j): return base.put_job(j)
        def claim_ready_jobs(self,*a,**k):
            raise AssertionError('must not claim when schedule is closed')
    state=RecoveredControlPlane()
    w=WorkerRuntime(
        state,Scheduler(state),lambda j:None,Lifecycle(),logging.getLogger('test'),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB,0,4),
        node_id='PC1',execution_mode='thread')
    assert w.run_once()==0
    assert w.control_plane_healthy
    assert base.get_job(job.id).state is JobState.READY
    base.close()


def test_executor_crash_never_marks_job_complete(tmp_path):
    s=SQLiteStateStore.open(tmp_path/'s.db')
    job=Job.new('backtest',symbol='BTCUSDT',state=JobState.READY)
    s.put_job(job)
    def crash(j): raise SystemExit(17)
    w=WorkerRuntime(
        s,Scheduler(s),crash,Lifecycle(),logging.getLogger('test'),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB,0,4),
        execution_mode='thread',max_attempts=3)
    assert w.run_once()==1
    after=s.get_job(job.id)
    assert after.state is JobState.RETRYABLE
    assert after.state is not JobState.COMPLETE
    assert after.lease_owner is None
    s.close()


def test_worker_close_releases_owned_resources_once(tmp_path):
    class Resource:
        def __init__(self): self.closed=0
        def close(self): self.closed+=1
    resource=Resource()
    state=SQLiteStateStore.open(tmp_path/'state.db')
    runtime=WorkerRuntime(state,Scheduler(state),lambda job:None,Lifecycle(),
        logging.getLogger('test.worker.close'),
        lambda:ResourceSnapshot(8*1024**3,6*1024**3,50*1024**3,10,4),
        resources=[resource])
    runtime.close()
    runtime.close()
    assert resource.closed==1
    state.close()


def test_process_pool_child_hard_exit_never_completes_job(tmp_path):
    s=SQLiteStateStore.open(tmp_path/'hard-exit.db')
    job=Job.new('backtest',symbol='BTCUSDT',state=JobState.READY)
    s.put_job(job)
    w=WorkerRuntime(s,Scheduler(s),_hard_exit_executor,Lifecycle(),
        logging.getLogger('test.process.hard_exit'),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB,10,4),
        execution_mode='process',max_attempts=3)
    assert w.run_once()==1
    saved=s.get_job(job.id)
    assert saved.state==JobState.RETRYABLE
    assert saved.state!=JobState.COMPLETE
    assert saved.lease_owner is None
    assert saved.lease_until is None
    w.close(); s.close()


def test_worker_registers_generation_once_and_sends_it_on_heartbeat():
    class Store:
        def __init__(self):self.registers=0;self.beats=[]
        def register_node_generation(self,node_id,meta=None):
            self.registers+=1;return 7
        def heartbeat_node(self,node_id,meta=None,generation=None):
            self.beats.append((node_id,generation,meta));return True
    class EmptyScheduler:
        def ready_jobs(self,snapshot,node_id=None):return []
    s=Store()
    w=WorkerRuntime(s,EmptyScheduler(),lambda j:None,Lifecycle(),logging.getLogger("test"),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB),node_id="pc4")
    assert w.run_once()==0 and w.run_once()==0
    assert s.registers==1
    assert all(x[1]==7 for x in s.beats)

def test_fenced_generation_refuses_new_work():
    class Store:
        def register_node_generation(self,node_id,meta=None):return 3
        def heartbeat_node(self,node_id,meta=None,generation=None):return False
    class ShouldNotSchedule:
        def ready_jobs(self,*a,**k):raise AssertionError("fenced worker reached scheduler")
    w=WorkerRuntime(Store(),ShouldNotSchedule(),lambda j:None,Lifecycle(),logging.getLogger("test"),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB),node_id="ls5")
    assert w.run_once()==0
    assert not w.control_plane_healthy


def test_disk_full_is_terminal_and_quarantines_worker_until_cleared(tmp_path):
    import errno
    s=SQLiteStateStore.open(tmp_path/'s.db')
    first=Job.new('sync',symbol='A',state=JobState.READY);s.put_job(first)
    def full(j):raise OSError(errno.ENOSPC,'No space left on device')
    w=WorkerRuntime(s,Scheduler(s),full,Lifecycle(),logging.getLogger('test'),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB),execution_mode='thread',max_attempts=9)
    assert w.run_once()==1
    assert s.get_job(first.id).state is JobState.FAILED
    second=Job.new('sync',symbol='B',state=JobState.READY);s.put_job(second)
    assert w.run_once()==0 and s.get_job(second.id).state is JobState.READY
    w.clear_resource_exhaustion();w.executor=lambda j:None
    assert w.run_once()==1 and s.get_job(second.id).state is JobState.COMPLETE
    s.close()

def test_sqlite_disk_full_message_is_resource_exhaustion():
    import sqlite3
    assert WorkerRuntime._is_resource_exhaustion(sqlite3.OperationalError('database or disk is full'))
    assert not WorkerRuntime._is_resource_exhaustion(sqlite3.OperationalError('database is locked'))


def test_generation_loss_during_batch_never_completes_inflight_job(tmp_path):
    import time
    base=SQLiteStateStore.open(tmp_path/'s.db')
    job=Job.new('backtest',symbol='BTCUSDT',target_node='PC4',state=JobState.READY);base.put_job(job)
    class Store:
        def __init__(self):self.beats=0
        def register_node_generation(self,*a,**k):return 1
        def heartbeat_node(self,*a,**k):self.beats+=1;return self.beats==1
        def reconnect(self):return False
        def live_nodes(self,*a,**k):return ('PC4',)
        def list_jobs(self):return base.list_jobs()
        def claim_ready_jobs(self,*a,**k):return base.claim_ready_jobs(*a,**k)
        def transition_claimed(self,*a,**k):return base.transition_claimed(*a,**k)
        def get_job(self,*a,**k):return base.get_job(*a,**k)
        def renew_lease(self,*a,**k):return base.renew_lease(*a,**k)
    def slow(j):time.sleep(.03)
    w=WorkerRuntime(Store(),Scheduler(Store()),slow,Lifecycle(),logging.getLogger('test'),
        lambda:ResourceSnapshot(100*GB,100*GB,10*GB,0,2),node_id='PC4',
        execution_mode='thread',lease_heartbeat_seconds=.005)
    # Scheduler must share the same state facade.
    w.scheduler=Scheduler(w.state_store)
    assert w.run_once()==1
    assert base.get_job(job.id).state is JobState.RUNNING
    assert not w.control_plane_healthy
    base.close()
