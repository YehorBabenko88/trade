import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest
from grid.retention_v2 import cleanup_dataset_safe
from grid.scheduler import learned_symbol_cost, stabilize_assignments
from grid.storage import Storage


@pytest.mark.parametrize('days,batch,batches', [(-.1, 10, 1), (True, 10, 1), (1, 1.5, 1), (1, 10, True)])
def test_retention_rejects_noninteger_deletion_limits(days, batch, batches):
    with pytest.raises(ValueError):
        asyncio.run(cleanup_dataset_safe(None, 'candles_1m', days, batch, batches))


def test_extreme_telemetry_cost_does_not_crash_scheduler():
    costs, _ = learned_symbol_cost({'a': {'symbol_cost': {'BTC': 10 ** 400}}})
    assert costs == {}


def test_sticky_assignment_cannot_return_drained_symbol_to_old_owner():
    nodes = {'a': {'pressure_state': 'NORMAL', 'drained_symbols': ['BTC']},
             'b': {'pressure_state': 'NORMAL'}}
    # A previous allocation must not override a newly explicit exclusion.
    nodes['a']['pressure_state'] = 'REDUCE_LOAD'
    assert stabilize_assignments({'a': [], 'b': ['BTC']}, {'a': ['BTC']}, nodes, 0)['b'] == ['BTC']


def test_concurrent_revisions_never_regress_derived_features():
    async def scenario():
        class Connection:
            @asynccontextmanager
            async def transaction(self):
                yield self
            async def fetchval(self, sql, *args):
                # The minute's footprint day is not pruned; every insert is accepted.
                return "volume_profile_1d" not in sql
            async def execute(self, *args):
                pass
            async def executemany(self, *args):
                pass

        class Pool:
            @asynccontextmanager
            async def acquire(self):
                yield Connection()

        first_build = asyncio.Event()
        release = asyncio.Event()
        persisted = []
        async def build(pool, row):
            if row['trade_count'] == 10:
                first_build.set()
                await release.wait()
            return row['trade_count']
        async def persist(pool, built):
            persisted.append(built)
        storage = Storage.__new__(Storage)
        storage.pool = Pool()
        storage.feature_builder = type('Builder', (), {'build': staticmethod(build), 'persist': staticmethod(persist)})()
        storage.scientific = None
        storage.derived = type('Derived', (), {'on_candle': AsyncMock()})()
        row = dict(symbol='BTCUSDT', start_ms=0, open=1, high=1, low=1, close=1,
                   buy_volume=1, sell_volume=0, delta=1, trade_count=10, poc_price=1, levels=[])
        with patch('grid.provenance.persist_minute', new=AsyncMock()):
            first = asyncio.create_task(storage._save_direct(row))
            await asyncio.wait_for(first_build.wait(), 2)
            second = asyncio.create_task(storage._save_direct({**row, 'trade_count': 20}))
            await asyncio.sleep(.03)
            release.set()
            await asyncio.gather(first, second)
        assert persisted == [10, 20]
    asyncio.run(scenario())
