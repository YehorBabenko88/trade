"""Ported from donor strattester tests/marketdata/test_universe_sync.py (mass-delist guard)."""
import asyncio
import pytest
from grid.instrument_lifecycle import UniverseSnapshotError,check_universe_snapshot,reconcile_instruments


class KnownPool:
    def __init__(self,known):
        self.known=known;self.writes=[]
    def acquire(self):return self
    async def __aenter__(self):return self
    async def __aexit__(self,*a):pass
    async def fetch(self,query):
        return [{"symbol":s,"status":st} for s,st in self.known.items()]
    async def execute(self,query,*args):self.writes.append((query.split()[0],args[:1]))
    async def fetchrow(self,query,*args):
        self.writes.append(("UPDATE",args[:1]));return {"missing_confirmations":1}


def test_empty_exchange_snapshot_does_not_mass_delist():
    pool=KnownPool({"AUSDT":"Trading","BUSDT":"Trading"})
    with pytest.raises(UniverseSnapshotError,match="empty"):
        asyncio.run(reconcile_instruments(pool,[]))
    assert pool.writes==[]


def test_suspicious_shrink_is_refused_before_any_write():
    pool=KnownPool({f"S{i}USDT":"Trading" for i in range(10)})
    with pytest.raises(UniverseSnapshotError,match="shrank"):
        asyncio.run(reconcile_instruments(pool,[{"symbol":"S1USDT"},{"symbol":"S2USDT"}]))
    assert pool.writes==[]


def test_normal_disappearance_is_still_tracked_not_refused():
    pool=KnownPool({"AUSDT":"Trading","BUSDT":"Trading"})
    added,retired=asyncio.run(reconcile_instruments(pool,[{"symbol":"BUSDT"}]))
    assert added==[] and retired==[]
    assert ("UPDATE",("AUSDT",)) in pool.writes


@pytest.mark.parametrize("active,snapshot,ok",[(0,0,True),(2,1,True),(10,5,True),(10,4,False),(5,0,False)])
def test_ratio_boundaries(active,snapshot,ok):
    if ok:check_universe_snapshot(active,snapshot)
    else:
        with pytest.raises(UniverseSnapshotError):check_universe_snapshot(active,snapshot)


def test_tick_size_is_stored_as_written_not_as_the_nearest_float():
    """Bybit's 0.1 reached the numeric column as a float and became 0.1000000000000000055511151231257827..."""
    from decimal import Decimal

    class Ticks(KnownPool):
        async def execute(self,query,*args):self.writes.append(args[2])
    pool=Ticks({})
    asyncio.run(reconcile_instruments(pool,[{"symbol":"AUSDT","tick_size":.1},{"symbol":"BUSDT","tick_size":1e-7},
                                            {"symbol":"CUSDT"}]))
    assert pool.writes==[Decimal("0.1"),Decimal("0.0000001"),None]
