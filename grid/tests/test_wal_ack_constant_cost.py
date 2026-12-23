"""ACK/append must not re-parse or re-list the WAL backlog (O(1) amortized)."""
import asyncio

import pytest

from grid.segment_wal import SegmentWAL


def _forbid_rescans(wal, monkeypatch):
    def scan(*args, **kwargs):
        raise AssertionError("WAL backlog rescanned on the hot path")
    monkeypatch.setattr(wal, "_iter_records", scan)
    monkeypatch.setattr(wal, "_segments", scan)


@pytest.mark.parametrize("backlog", [10, 2000])
def test_ack_and_append_do_not_scan_backlog(tmp_path, monkeypatch, backlog):
    async def scenario():
        wal = SegmentWAL(tmp_path, max_bytes=10**9, segment_bytes=4096)
        for i in range(backlog):
            await wal.append({"i": i, "pad": "x" * 40})
        parsed = wal._parsed_records
        with monkeypatch.context() as m:
            _forbid_rescans(wal, m)
            for rid in range(1, 51 if backlog > 50 else backlog + 1):
                await wal.ack(rid)
            await wal.append({"i": "late"})
        # Parsed-record count is independent of backlog size.
        assert wal._parsed_records == parsed
    asyncio.run(scenario())


def test_reopen_parses_each_record_once(tmp_path):
    async def scenario():
        wal = SegmentWAL(tmp_path, segment_bytes=512)
        for i in range(300):
            await wal.append({"i": i})
        reopened = SegmentWAL(tmp_path, segment_bytes=512)
        assert reopened._parsed_records == 300
        for rid in range(1, 301):
            await reopened.ack(rid)
        assert reopened._parsed_records == 300
        assert reopened.recover() == []
    asyncio.run(scenario())


def test_compaction_removes_only_fully_acked_segments(tmp_path):
    async def scenario():
        wal = SegmentWAL(tmp_path, max_bytes=10**7, segment_bytes=200)
        for i in range(40):
            await wal.append({"i": i, "pad": "y" * 30})
        segments = wal._segments()
        assert len(segments) > 3
        first_segment_ids = [rid for p, rid, _ in wal._iter_records() if p == segments[0]]
        # Acking all but the last record of the first segment keeps it on disk.
        for rid in range(1, max(first_segment_ids)):
            await wal.ack(rid)
        assert wal._segments()[0] == segments[0]
        await wal.ack(max(first_segment_ids))
        assert segments[0] not in wal._segments()
        assert wal.bytes_used() == sum(p.stat().st_size for p in wal._segments())
        for rid in range(max(first_segment_ids) + 1, 41):
            await wal.ack(rid)
        # Active segment is never removed; everything else is gone.
        assert len(wal._segments()) == 1
        assert wal.bytes_used() == wal._segments()[0].stat().st_size
        assert wal.recover() == []
    asyncio.run(scenario())


def test_crash_between_acks_recovers_exact_pending_suffix(tmp_path):
    async def scenario():
        wal = SegmentWAL(tmp_path, segment_bytes=256)
        for i in range(50):
            await wal.append({"i": i})
        for rid in range(1, 21):
            await wal.ack(rid)
        # Simulate a crash: drop the owner without any shutdown.
        restored = SegmentWAL(tmp_path, segment_bytes=256)
        assert [rid for rid, _ in restored.recover()] == list(range(21, 51))
        assert restored.bytes_used() == sum(p.stat().st_size for p in restored._segments())
        with pytest.raises(ValueError, match="missing record id"):
            await restored.ack(22)
        await restored.ack(21)
        assert await restored.append({"i": 50}) == 51
        assert [rid for rid, _ in restored.recover()][-1] == 51
    asyncio.run(scenario())


def test_torn_tail_then_reopen_keeps_index_consistent(tmp_path):
    async def scenario():
        wal = SegmentWAL(tmp_path)
        for i in range(3):
            await wal.append({"i": i})
        segment = wal._segments()[-1]
        segment.write_bytes(segment.read_bytes() + b'{"id":4,"crc32":1,"payl')
        restored = SegmentWAL(tmp_path)
        assert [rid for rid, _ in restored.recover()] == [1, 2, 3]
        assert restored.bytes_used() == segment.stat().st_size
        assert await restored.append({"i": 3}) == 4
        for rid in (1, 2, 3, 4):
            await restored.ack(rid)
        assert restored.recover() == []
    asyncio.run(scenario())


def test_primary_checkpoint_corruption_uses_backup_generation(tmp_path):
    async def scenario():
        wal = SegmentWAL(tmp_path)
        for i in range(4):
            await wal.append({"i": i})
        await wal.ack(1)
        await wal.ack(2)
        (tmp_path / "checkpoint").write_text("2x", encoding="ascii")
        restored = SegmentWAL(tmp_path)
        assert [rid for rid, _ in restored.recover()] == [2, 3, 4]
        with pytest.raises(ValueError, match="missing record id"):
            await restored.ack(3)
        await restored.ack(2)
        await restored.ack(3)
        assert [rid for rid, _ in restored.recover()] == [4]
    asyncio.run(scenario())


def test_gap_in_pending_ids_blocks_ack_on_reopen(tmp_path):
    async def scenario():
        wal = SegmentWAL(tmp_path)
        for i in range(4):
            await wal.append({"i": i})
        await wal.ack(1)
        segment = wal._segments()[-1]
        lines = segment.read_bytes().splitlines(keepends=True)
        segment.write_bytes(lines[0] + lines[2] + lines[3])  # lose id 2
        restored = SegmentWAL(tmp_path)
        with pytest.raises(ValueError, match="oldest pending"):
            await restored.ack(2)
        with pytest.raises(ValueError, match="missing record id"):
            await restored.ack(3)
        assert restored._checkpoint_id() == 1
    asyncio.run(scenario())
