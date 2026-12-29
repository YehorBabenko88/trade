"""One timed-out heartbeat must not cost the collectors their assignment lease."""
import asyncio
from unittest.mock import AsyncMock

import pytest

import grid.worker as worker_module
from grid.config import settings
from grid.worker import Worker


class _Session:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, *args, **kwargs):
        raise asyncio.TimeoutError()


def test_failed_heartbeat_is_retried_before_the_lease_expires(monkeypatch):
    delays = []

    async def sleep(delay, *args):
        delays.append(delay)
        raise asyncio.CancelledError()

    async def run():
        worker = Worker()
        worker.pressure.update = lambda *args: "NORMAL"
        worker._apply_local_pressure = AsyncMock()
        monkeypatch.setattr(worker_module, "snapshot", dict)
        monkeypatch.setattr(worker_module, "internet_available", lambda: True)
        monkeypatch.setattr(worker_module, "mark_internet_success", lambda: None)
        monkeypatch.setattr(worker_module.aiohttp, "ClientSession", _Session)
        monkeypatch.setattr(worker_module.asyncio, "sleep", sleep)
        with pytest.raises(asyncio.CancelledError):
            await worker.heartbeat()

    asyncio.run(run())
    # success, pause, 10 s timeout, retry delay, and time left for the retry itself
    assert settings.heartbeat_seconds + 10 + delays[0] < 3 * settings.heartbeat_seconds - 5
    assert delays[0] > 0
