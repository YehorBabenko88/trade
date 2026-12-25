"""Archive downloads are spread over PCs in proportion to their capacity."""
import asyncio
import pathlib

import pytest

from grid.download_lanes import download_lanes

GB = 1024 ** 3


def pc(cores, cpu_pct=10.0, ram_gb=32, ram_free_gb=24, disk_gb=1000, disk_free_gb=600):
    return {"cpu_count": cores, "cpu_pct": cpu_pct, "ram_total": ram_gb * GB,
            "ram_available": ram_free_gb * GB, "ram_pct": 100 * (1 - ram_free_gb / ram_gb),
            "disk_total": disk_gb * GB, "disk_free": disk_free_gb * GB}


def test_stronger_pc_gets_more_lanes():
    weak, strong = download_lanes(pc(4)), download_lanes(pc(32))
    assert 1 <= weak < strong <= 6


def test_busy_or_full_pc_takes_no_downloads():
    assert download_lanes(pc(32, cpu_pct=90)) == 0
    assert download_lanes(pc(32, ram_free_gb=2)) == 0
    assert download_lanes(pc(32, disk_free_gb=5)) == 0


def test_lane_cap_and_bad_input():
    assert download_lanes(pc(128), max_lanes=3) == 3
    assert download_lanes({}) == 0
    with pytest.raises(ValueError):
        download_lanes(pc(8), max_lanes=0)


def test_archive_service_runs_one_worker_per_lane(monkeypatch):
    from grid import archive_service

    started = []

    class DB:
        pool = object()

    async def prepare_database():
        return DB()

    async def allowed(pool):
        return True, []

    async def symbols(url):
        return [{"symbol": "BTCUSDT", "tick_size": 0.1}]

    async def nothing(*args, **kwargs):
        return None

    async def archive_worker(pool, root, ticks, attempts, stop, *, discovery):
        assert isinstance(discovery, asyncio.Task)
        started.append(root)
        stop.set()

    monkeypatch.setattr(archive_service, "prepare_database", prepare_database)
    monkeypatch.setattr(archive_service, "background_work_allowed", allowed)
    monkeypatch.setattr(archive_service, "linear_symbols", symbols)
    for name in ("seed_discovery", "seed_backfill", "recover_stale_backfills", "run_discovery_worker",
                 "run_backfill_worker"):
        monkeypatch.setattr(archive_service, name, nothing)
    monkeypatch.setattr(archive_service.derivatives_backfill, "seed", nothing)
    monkeypatch.setattr(archive_service.derivatives_backfill, "run_worker", nothing)
    monkeypatch.setattr(archive_service, "run_archive_worker", archive_worker)
    monkeypatch.setattr(archive_service.orderbook_archive, "run", nothing)
    monkeypatch.setattr(archive_service.resources, "snapshot", lambda: pc(32))
    monkeypatch.setattr(archive_service.os, "makedirs", lambda *a, **k: None)
    stop = asyncio.Event()
    asyncio.run(asyncio.wait_for(archive_service.service_loop(stop), 5))
    assert len(started) == download_lanes(pc(32)) > 1
