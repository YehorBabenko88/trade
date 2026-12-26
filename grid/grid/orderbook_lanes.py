"""How many order book days one PC replays at once, from its own headroom.

A lane replays one day in Math at a time, about one CPU core for a minute or
more, and keeps up to two day files on disk (the one replaying and the next one
downloading). Unlike ``download_lanes`` the count is re-measured while the lanes
run: on a PC that also collects live data the lanes above the measured headroom
finish their current day and then wait, so live work gets the CPU back within
one day of replay.

The CPU that the lanes use themselves is not counted against them (one core per
lane admitted at the last measurement), otherwise every running lane would
lower its own budget. The cap
is ``settings.orderbook_archive_lanes``; one lane is always allowed while the
resource guard allows background work at all.
"""
from __future__ import annotations

import asyncio
import math
import time

from .resources import capacity_score

GB = 1024 ** 3
LANE_DISK_BYTES = 2 * GB          # two day files of at most 1 GB each


def orderbook_lanes(snapshot, *, max_lanes, active=0, cpu_limit=75, ram_limit=78, min_disk_gb=25,
                    reserve_cores=2):
    """0..max_lanes order book lanes for this snapshot; ``active`` lanes are running now."""
    if type(max_lanes) is not int or max_lanes < 0:
        raise ValueError("invalid order book lane cap")
    if max_lanes == 0:
        return 0
    try:
        cores = max(1, int(snapshot["cpu_count"]))
        own = min(float(snapshot["cpu_pct"]), 100.0 * max(0, int(active)) / cores)
        s = {**snapshot, "cpu_pct": float(snapshot["cpu_pct"]) - own}
        score = capacity_score(s, cpu_limit, ram_limit, min_disk_gb, reserve_cores)
        disk = (float(snapshot["disk_free"]) - min_disk_gb * GB) // LANE_DISK_BYTES
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return 0
    if not math.isfinite(score) or score <= 0 or disk < 1:
        return 0
    # A lane needs a whole core: round down, but one lane may always run.
    return int(max(1, min(max_lanes, math.floor(score), disk)))


class LaneBudget:
    """The current lane count, measured at most every ``seconds``."""

    def __init__(self, sample, *, max_lanes, seconds=60.0, clock=time.monotonic, **limits):
        self.sample, self.max_lanes, self.seconds, self.clock = sample, max_lanes, seconds, clock
        self.limits = limits
        self._lanes, self._at = None, None

    async def lanes(self):
        now = self.clock()
        if self._at is None or now - self._at >= self.seconds:
            snap = await asyncio.to_thread(self.sample)
            # The lanes admitted last time are taken as busy: their own CPU is not pressure.
            self._lanes, self._at = orderbook_lanes(snap, max_lanes=self.max_lanes, active=self._lanes or 0,
                                                    **self.limits), now
        return self._lanes

    def admit(self, index):
        """An ``admit`` callable for lane ``index`` (0-based) of ``run_lane``."""
        async def admitted():
            return index < await self.lanes()
        return admitted
