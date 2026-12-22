import asyncio
import pytest
from grid.instrument_lifecycle import reconcile_instruments


class NoIOPool:
    def acquire(self):
        pytest.fail("duplicate roster must be rejected before database access")


@pytest.mark.parametrize("second", [{"symbol": "BTCUSDT"}, {"symbol": "BTCUSDT", "tick_size": "0.01"}])
def test_duplicate_roster_rejected_before_io(second):
    with pytest.raises(ValueError, match="duplicate instrument symbol"):
        asyncio.run(reconcile_instruments(NoIOPool(), [{"symbol": "BTCUSDT"}, second]))


def test_duplicate_roster_iterator_rejected_before_io():
    with pytest.raises(ValueError, match="duplicate instrument symbol"):
        asyncio.run(reconcile_instruments(NoIOPool(), iter([{"symbol": "ETHUSDT"}] * 2)))


class EmptyConnection:
    async def fetch(self, query):
        return []

    async def execute(self, query, *args):
        self.symbols.append(args[0])

    async def __aenter__(self):
        self.symbols = []
        return self

    async def __aexit__(self, *args):
        pass

    def acquire(self):
        return self


def test_distinct_roster_preserves_order_and_additions():
    pool = EmptyConnection()
    result = asyncio.run(reconcile_instruments(pool, [{"symbol": "BTCUSDT"}, {"symbol": "ETHUSDT"}]))
    assert result == (["BTCUSDT", "ETHUSDT"], [])
    assert pool.symbols == ["BTCUSDT", "ETHUSDT"]
