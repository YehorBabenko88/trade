"""Attach the terminal crossing service to Grid's live trade feed.

An operator must explicitly supply a verified symbol-to-connection mapping.
"""
from __future__ import annotations
from .crossing_service import CrossingService
from .grid_live import GridLiveSession

def build_terminal_pipeline(tick_sizes, level_sync, connection_for_symbol,
                            *, on_closed=None, live_factory=GridLiveSession):
    crossing = CrossingService(level_sync, connection_for_symbol)

    async def on_execution(event, *, contiguous):
        await crossing.execution(event, contiguous=contiguous)

    async def on_gap(stream, symbols, reason):
        if stream == "trades":
            for symbol in symbols:
                crossing.gap(symbol)

    live = live_factory(tick_sizes, on_closed=on_closed, on_execution=on_execution, on_gap=on_gap)
    return live, crossing
