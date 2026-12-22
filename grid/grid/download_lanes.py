"""How many archive downloads one PC runs in parallel, from its own capacity.

Every PC that runs the archive service pulls archive days from the shared
PostgreSQL queue (``FOR UPDATE SKIP LOCKED``). Giving a PC a number of parallel
lanes proportional to its measured headroom makes stronger PCs take a larger
share of the downloads, while a busy or overloaded PC takes fewer or none. The
measure is the same ``capacity_score`` the coordinator uses to place live
symbols, so the two stay consistent.

Bybit REST backfill (klines, open interest, funding) is not scaled here: all PCs
of one site usually share a public IP and with it the REST rate limit.
"""
import math

from .resources import capacity_score


def download_lanes(snapshot, *, max_lanes=6, cpu_limit=75, ram_limit=78, min_disk_gb=25,
                   reserve_cores=2):
    """0 when the PC must not take downloads now, else 1..max_lanes."""
    if type(max_lanes) is not int or max_lanes < 1:
        raise ValueError("invalid archive lane cap")
    try:
        score = capacity_score(snapshot, cpu_limit, ram_limit, min_disk_gb, reserve_cores)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return 0
    if not math.isfinite(score) or score <= 0:
        return 0
    return max(1, min(max_lanes, math.ceil(score)))
