"""Instrument discovery must not hold the heartbeat (and STOP/RESUME ACKs)."""
import asyncio
from grid import worker as module


def test_discovery_runs_in_background_and_starts_assignments_when_ready(monkeypatch):
    async def scenario():
        release=asyncio.Event();calls=[];reconciled=[]
        async def discovery(url):
            calls.append(url);await release.wait()
            return [{'symbol':'BTCUSDT','tick_size':.1}]
        monkeypatch.setattr(module,'linear_symbols',discovery)
        worker=module.Worker.__new__(module.Worker)
        worker.meta={};worker.enabled=True;worker.runtime_state='ACTIVE';worker.assignment_lock=asyncio.Lock()
        async def reconcile():reconciled.append(dict(worker.meta))
        worker.reconcile=reconcile
        task=worker.ensure_meta()
        # The caller (heartbeat loop) is not blocked while Bybit is unreachable.
        await asyncio.sleep(0)
        assert not task.done() and worker.meta=={}
        assert worker.ensure_meta() is task and len(calls)==1   # no duplicate discovery
        release.set();await task
        assert set(worker.meta)=={'BTCUSDT'} and reconciled==[{'BTCUSDT':{'symbol':'BTCUSDT','tick_size':.1}}]
    asyncio.run(scenario())


def test_failed_discovery_is_retried_by_a_later_heartbeat(monkeypatch):
    async def scenario():
        attempts=[]
        async def discovery(url):
            attempts.append(url)
            if len(attempts)==1:raise RuntimeError('Bybit unreachable')
            return [{'symbol':'ETHUSDT','tick_size':.01}]
        monkeypatch.setattr(module,'linear_symbols',discovery)
        worker=module.Worker.__new__(module.Worker)
        worker.meta={};worker.enabled=True;worker.runtime_state='INFRA_ONLY';worker.assignment_lock=asyncio.Lock()
        async def reconcile():raise AssertionError('no market work outside ACTIVE')
        worker.reconcile=reconcile
        await worker.ensure_meta()
        assert worker.meta=={}
        await worker.ensure_meta()
        assert set(worker.meta)=={'ETHUSDT'} and len(attempts)==2
    asyncio.run(scenario())
