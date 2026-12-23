"""A renewal/campaign that outlives (lease - renew) must count as a lost lease.

The pool's command_timeout (30 s) exceeds the 20 s lease, so without its own
bound a hung renewal kept the old leader running past lease expiry.
"""
import asyncio

import pytest

from grid.floating_leader import FloatingLeader


class HangingPool:
    def __init__(self):
        self.started = 0
        self.cancelled = 0

    async def execute(self, *args):
        self.started += 1
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise

    def acquire(self):
        pool = self

        class Ctx:
            async def __aenter__(self):
                pool.started += 1
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    pool.cancelled += 1
                    raise

            async def __aexit__(self, *a):
                return False
        return Ctx()


def test_default_bound_is_below_lease_minus_renew():
    leader = FloatingLeader(pool=None, lease_seconds=20, renew_seconds=5)
    assert 0 < leader.statement_timeout_seconds < 20 - 5
    # Validation: the bound may never reach the lease margin.
    for bad in (15, 16, 0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="statement timeout"):
            FloatingLeader(pool=None, lease_seconds=20, renew_seconds=5, statement_timeout_seconds=bad)


def test_hung_renewal_stops_leading_within_bound():
    async def scenario():
        pool = HangingPool()
        leader = FloatingLeader(pool, node_id="n", lease_seconds=2, renew_seconds=1,
                                statement_timeout_seconds=.1)
        leader.is_leader = True
        leader.epoch = 7
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        assert await leader.renew() is False
        assert loop.time() - t0 < 1  # well within lease - renew
        assert leader.is_leader is False and leader.epoch is None
        assert pool.cancelled == 1
    asyncio.run(scenario())


def test_hung_campaign_never_claims_leadership():
    async def scenario():
        pool = HangingPool()
        leader = FloatingLeader(pool, node_id="n", lease_seconds=2, renew_seconds=1,
                                statement_timeout_seconds=.1)
        assert await leader.campaign() is False
        assert leader.is_leader is False and leader.epoch is None
        assert pool.cancelled == 1
    asyncio.run(scenario())


def test_legacy_loop_runs_on_loss_when_renewal_hangs():
    class Pool(HangingPool):
        def __init__(self):
            super().__init__()
            self.hang = False

        async def execute(self, *args):
            if self.hang:
                return await super().execute(*args)
            return "UPDATE 1"

    async def scenario():
        pool = Pool()
        leader = FloatingLeader(pool, node_id="n", lease_seconds=2, renew_seconds=.05,
                                statement_timeout_seconds=.1)
        leader.is_leader = True
        leader.epoch = 5
        events = []

        async def on_gain(epoch):
            events.append(("gain", epoch))
            pool.hang = True

        async def on_loss():
            events.append(("loss",))
            leader.stop()
        await asyncio.wait_for(leader.run(on_gain, on_loss), 5)
        return events
    events = asyncio.run(scenario())
    assert events == [("gain", 5), ("loss",)]
