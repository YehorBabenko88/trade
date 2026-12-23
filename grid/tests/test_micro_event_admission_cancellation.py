"""A micro-event WAL record must reach the ordered queue even if its caller is cancelled."""
import asyncio

import pytest

from grid.micro_event_storage import MicroEventStorage
from grid.segment_wal import SegmentWAL


def _storage(wal, queue):
    storage = MicroEventStorage.__new__(MicroEventStorage)
    storage.spool = wal
    storage.write_queue = queue
    storage.replay_done = asyncio.Event()
    storage.replay_done.set()
    storage._enqueue_lock = asyncio.Lock()
    return storage


@pytest.mark.parametrize("mode", ["cancel", "timeout"])
def test_cancel_between_append_and_put_still_enqueues_and_acks(tmp_path, mode):
    async def scenario():
        wal = SegmentWAL(tmp_path)
        entered = asyncio.Event()
        release = asyncio.Event()
        queued = []

        class Queue:
            async def put(self, record_id, row):
                if record_id == 1:
                    entered.set()
                    await release.wait()
                queued.append(record_id)

        storage = _storage(wal, Queue())
        first = asyncio.create_task(storage.insert_event("BTCUSDT", 1, "trade", {"n": 1}))
        await asyncio.wait_for(entered.wait(), 1)
        if mode == "cancel":
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(first, 0.01)
        second = asyncio.create_task(storage.insert_event("BTCUSDT", 2, "trade", {"n": 2}))
        await asyncio.sleep(0.02)
        assert queued == []  # id 2 must not overtake id 1
        release.set()
        await asyncio.wait_for(second, 1)
        assert queued == [1, 2]
        # The pipeline is not wedged: ACKs proceed in order.
        await wal.ack(1)
        await wal.ack(2)
        assert wal.recover() == []
    asyncio.run(scenario())


def test_queue_failure_after_append_blocks_newer_ids(tmp_path):
    async def scenario():
        wal = SegmentWAL(tmp_path)

        class Queue:
            async def put(self, *args):
                raise RuntimeError("synthetic queue failure")

        storage = _storage(wal, Queue())
        with pytest.raises(RuntimeError, match="synthetic"):
            await storage.insert_event("BTCUSDT", 1, "trade", {"n": 1})
        with pytest.raises(RuntimeError, match="requires replay"):
            await storage.insert_event("BTCUSDT", 2, "trade", {"n": 2})
        assert [rid for rid, _ in wal.recover()] == [1]
    asyncio.run(scenario())


def test_close_quiesces_inflight_admission_and_refuses_new_events(tmp_path):
    async def scenario():
        wal = SegmentWAL(tmp_path)
        entered = asyncio.Event()

        class Queue:
            async def put(self, *args):
                entered.set()
                await asyncio.Event().wait()

            async def close(self, *args):
                pass

        storage = _storage(wal, Queue())
        storage.replay_task = None
        storage.http = None
        caller = asyncio.create_task(storage.insert_event("BTCUSDT", 1, "trade", {"n": 1}))
        await asyncio.wait_for(entered.wait(), 1)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert len(storage._admissions) == 1
        await asyncio.wait_for(storage.close(0.01), 1)
        assert not storage._admissions
        with pytest.raises(RuntimeError, match="closing"):
            await storage.insert_event("BTCUSDT", 2, "trade", {"n": 2})
        # The appended record survives for the next owner's replay.
        assert [rid for rid, _ in SegmentWAL(tmp_path).recover()] == [1]
    asyncio.run(scenario())
