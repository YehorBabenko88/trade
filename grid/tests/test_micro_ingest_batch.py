import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from grid import coordinator
from grid.micro_event_storage import MicroEventStorage
from grid.segment_wal import SegmentWAL
from grid.write_queue import BoundedWriteQueue


def event(timestamp):
    return {"symbol": "BTCUSDT", "event_type": "trade_tape_250ms",
            "event_ts": timestamp, "payload": {"sample": timestamp}}


def test_batch_validation_happens_before_inserting_any_rows(monkeypatch):
    writes = []

    async def insert_events(rows):
        writes.append(rows)

    async def require_ingest(node_id, credential):
        assert (node_id, credential) == ("local", "agent-credential")

    async def runtime_state(pool):
        return {"state": "ACTIVE"}

    async def run(rows):
        async def stream():
            yield json.dumps(rows).encode("utf-8")

        return await coordinator.ingest_events(SimpleNamespace(stream=stream),
                                               "agent-credential", "local")

    monkeypatch.setattr(coordinator, "require_micro_ingest", require_ingest)
    monkeypatch.setattr(coordinator, "runtime_state", runtime_state)
    monkeypatch.setattr(coordinator, "db", SimpleNamespace(pool=None, insert_events=insert_events))
    monkeypatch.setattr(coordinator, "require_normal_micro_disk", lambda: None)
    with pytest.raises(HTTPException) as error:
        asyncio.run(run([event(1), event(2.5)]))
    assert error.value.status_code == 400
    assert writes == []
    assert asyncio.run(run([event(1), event(2)])) == {"ok": True}
    assert [row[1] for row in writes[0]] == [1, 2]


def test_failed_batch_retries_before_checkpointing_the_ordered_prefix(tmp_path):
    async def run():
        storage = MicroEventStorage.__new__(MicroEventStorage)
        storage.spool = SegmentWAL(tmp_path)
        storage.replay_ids = set()
        storage.replay_sent = 0
        storage._batch_supported = True
        rows = [event(i) for i in range(1, 4)]
        record_ids = [await storage.spool.append(row) for row in rows]
        requests = []

        async def post(path, headers, **body):
            requests.append((path, json.loads(body["data"])))
            assert [rid for rid, _ in storage.spool.recover()] == record_ids
            return 500 if len(requests) == 1 else 200

        storage._post = post
        queue = BoundedWriteQueue(storage._save_batch, workers=1, batch_size=3,
                                  retry_base_seconds=.001)
        for rid, row in zip(record_ids, rows):
            await queue.put(rid, row)
        await queue.start()
        try:
            await asyncio.wait_for(queue.q.join(), 5)
        finally:
            await queue.close()
        assert requests == [("/ingest/events", rows)] * 2
        assert SegmentWAL(tmp_path).recover() == []
        assert queue.metrics()["writes_per_sec"] > 0

    asyncio.run(run())


def test_checkpoint_rejects_noncontiguous_ack_and_preserves_pending_data(tmp_path):
    async def run():
        wal = SegmentWAL(tmp_path)
        ids = [await wal.append(event(i)) for i in range(1, 5)]
        with pytest.raises(ValueError, match="missing record"):
            await wal.ack_batch((ids[0], ids[2]))
        assert [rid for rid, _ in SegmentWAL(tmp_path).recover()] == ids
        await wal.ack_batch(ids[:2])
        assert [rid for rid, _ in SegmentWAL(tmp_path).recover()] == ids[2:]

    asyncio.run(run())
