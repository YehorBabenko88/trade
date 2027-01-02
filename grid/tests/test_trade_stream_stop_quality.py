"""Stopping a trade collector persists its minutes with honest quality."""
import asyncio

from tests.test_public_trade_stream_admission import ACK, frame, run


async def _drain(monkeypatch, frames, clock):
    captured = {}

    def setup(worker):
        captured["worker"] = worker

    sink, _ = await run(monkeypatch, frames, clock=clock, setup=setup)
    worker = captured["worker"]
    tasks = list(getattr(worker, "_trade_handoff_tasks", ()))
    await asyncio.gather(*tasks)
    return sink.rows, worker


def test_cancel_persists_ended_but_unpopped_minutes_as_good(monkeypatch):
    async def scenario():
        other = frame(topic="ETHUSDT")
        rows, worker = await _drain(monkeypatch, [
            ACK,
            frame(stamp=600100, trade_id="a"),
            frame(stamp=620100, trade_id="a2"),
            frame(stamp=640100, trade_id="a3"),
            frame(stamp=660100, trade_id="b"),
            # No further BTC trade arrives: the minute at 660000 has ended at
            # 723 s but pop_closed() never ran for it before the stop.
            (other, 723.),
        ], clock=[599.])
        by_start = {row["start_ms"]: row for row in rows}
        assert set(by_start) == {600000, 660000}
        assert by_start[600000]["quality_status"] == "GOOD"
        assert by_start[660000]["quality_status"] == "GOOD"
        assert all(row["source_provenance"] for row in rows)
        assert not worker._pending_trade_rows.get("BTCUSDT")
    asyncio.run(scenario())


def test_cancel_persists_open_bucket_as_collector_stopped(monkeypatch):
    async def scenario():
        rows, _ = await _drain(monkeypatch, [
            ACK,
            frame(stamp=600100, trade_id="a"),
        ], clock=[599.])
        assert len(rows) == 1
        row = rows[0]
        assert row["start_ms"] == 600000 and row["trade_count"] == 1
        assert row["quality_status"] == "DEGRADED"
        assert "collector_stopped" in row["quality_reasons"]
    asyncio.run(scenario())


def test_first_minute_after_subscription_is_partial(monkeypatch):
    async def scenario():
        rows, _ = await _drain(monkeypatch, [
            ACK,
            frame(stamp=600100, trade_id="a"),
            frame(stamp=620100, trade_id="a2"),
            frame(stamp=640100, trade_id="a3"),
            (frame(stamp=660100, trade_id="b"), 663.),
        ], clock=[600.5])
        first = next(row for row in rows if row["start_ms"] == 600000)
        assert first["quality_status"] == "DEGRADED"
        assert first["quality_reasons"] == ["partial_first_minute"]
        # The next minute began after the subscription: not partial, but it
        # was still open at the stop.
        second = next(row for row in rows if row["start_ms"] == 660000)
        assert "partial_first_minute" not in second["quality_reasons"]
        assert second["quality_reasons"] == ["collector_stopped"]
    asyncio.run(scenario())


def test_queued_trades_are_not_lost_when_the_pc_is_busy(monkeypatch):
    async def scenario():
        # Read at 800 s, long after their minute: still all of one minute.
        rows, _ = await _drain(monkeypatch, [
            ACK,
            (frame(stamp=600100, trade_id="a"), 800.),
            frame(stamp=620100, trade_id="a2"),
            frame(stamp=640100, trade_id="a3"),
            frame(stamp=659900, trade_id="a4"),
            frame(stamp=662500, trade_id="b"),
        ], clock=[599.])
        first = next(row for row in rows if row["start_ms"] == 600000)
        assert first["trade_count"] == 4
        assert first["quality_status"] == "GOOD"
    asyncio.run(scenario())
