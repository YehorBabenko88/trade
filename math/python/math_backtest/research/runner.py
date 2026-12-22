from __future__ import annotations

from math_backtest.engine.executor import execute_strategy


class ResearchRunner:
    """Run a strategy over supplied market history for one instrument.

    Grid's collectors and backfill own downloading history; the runner only
    loads the requested window (``load``) and executes the strategy on it.
    ``load(symbol, start_ms, end_ms)`` is an async callable returning a market
    store, typically ``market_store.load_market_history`` over a
    ``math.backtest.market-history.v1`` document. (In Grid the default loader
    read Grid's PostgreSQL through ``con``; Math never reads Grid's tables, so
    a loader is required.)
    """

    def __init__(self, *, load):
        if load is None:
            raise ValueError("ResearchRunner needs a market-history loader")
        self.load = load

    async def run(self, definition, instrument, *, start_ms: int | None = None, end_ms: int,
                  checkpoint=None):
        symbol = instrument["symbol"]
        launch = int(instrument.get("launchTime") or 0)
        launch = (launch // 60_000) * 60_000
        start = launch if start_ms is None else max(launch, int(start_ms))
        if end_ms < start:
            raise ValueError("end_ms precedes instrument availability")
        store = await self.load(symbol, start, end_ms)
        return execute_strategy(definition, store, symbol, checkpoint=checkpoint,
                                start_ms=start, end_ms=end_ms)
