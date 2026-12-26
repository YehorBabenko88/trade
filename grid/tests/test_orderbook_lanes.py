"""Order book lanes follow the PC's headroom while they run."""
import asyncio

import pytest

from grid.orderbook_lanes import LaneBudget, orderbook_lanes
from tests.test_download_lanes import pc


def test_cores_decide_and_one_lane_may_always_run():
    assert orderbook_lanes(pc(4), max_lanes=2) == 1          # two cores reserved for live work
    assert orderbook_lanes(pc(16), max_lanes=2) == 2
    assert orderbook_lanes(pc(32), max_lanes=6) == 6
    assert orderbook_lanes(pc(16), max_lanes=6) < orderbook_lanes(pc(32), max_lanes=6)


def test_pressure_or_a_full_disk_stops_new_days():
    assert orderbook_lanes(pc(32, cpu_pct=90), max_lanes=4) == 0
    assert orderbook_lanes(pc(32, ram_free_gb=2), max_lanes=4) == 0
    assert orderbook_lanes(pc(32, disk_free_gb=26), max_lanes=4) == 0      # no room for two day files
    assert orderbook_lanes(pc(32, disk_free_gb=30), max_lanes=4) == 2       # room for two lanes only
    assert orderbook_lanes(pc(32), max_lanes=0) == 0 and orderbook_lanes({}, max_lanes=2) == 0
    with pytest.raises(ValueError):
        orderbook_lanes(pc(8), max_lanes=-1)


def test_the_lanes_own_cpu_is_not_pressure_but_live_work_is():
    # 16 cores at 80 %: with four lanes of our own busy, 55 % is someone else's
    assert orderbook_lanes(pc(16, cpu_pct=80), max_lanes=4) == 0
    assert orderbook_lanes(pc(16, cpu_pct=80), max_lanes=4, active=4) >= 1
    assert orderbook_lanes(pc(16, cpu_pct=95), max_lanes=4, active=1) == 0


def test_budget_is_measured_again_and_admits_lanes_by_index():
    now, samples = [0.0], [pc(16), pc(16, cpu_pct=90)]
    taken = []

    def sample():
        taken.append(1)
        return samples[min(len(taken), len(samples)) - 1]

    budget = LaneBudget(sample, max_lanes=2, seconds=60, clock=lambda: now[0])

    async def go():
        first, second = budget.admit(0), budget.admit(1)
        assert await first() and await second()
        now[0] = 59
        assert await second() and len(taken) == 1                           # cached
        now[0] = 61
        assert not await first() and not await second()                      # live work took the CPU
    asyncio.run(go())
