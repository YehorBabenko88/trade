"""The replica snapshot is built on every agent heartbeat: one query, not one per key."""
import asyncio

from grid.control_replica_builder import KEYS, build_replica


class CountingPool:
    def __init__(self, rows):
        self.rows, self.calls = rows, 0

    async def fetch(self, sql, keys):
        self.calls += 1
        assert "replicated_control_state" in sql and keys == list(KEYS)
        return [r for r in self.rows if r["state_key"] in keys]

    async def fetchrow(self, sql, key):
        self.calls += 1
        return next(({"value": r["value"], "version": r["version"], "updated_at": None, "updated_by": "t"}
                     for r in self.rows if r["state_key"] == key), None)


def test_replica_is_one_query_and_keeps_the_version_vector():
    pool = CountingPool([{"state_key": "cluster_config", "value": {"a": 1}, "version": 3},
                         {"state_key": "runtime_policy", "value": {"b": 2}, "version": 5},
                         {"state_key": "unrelated", "value": {}, "version": 9}])
    out = asyncio.run(build_replica(pool))
    assert pool.calls == 1
    assert out["state"] == {"cluster_config": {"_version": 3, "value": {"a": 1}},
                            "runtime_policy": {"_version": 5, "value": {"b": 2}}}
    assert out["version_vector"] == ("telegram_cursor:0;cluster_config:3;active_model:0;"
                                     "scheduler_generation:0;leader_epoch:0;runtime_policy:5")
    assert out["version"] == 2 * 3 + 6 * 5
