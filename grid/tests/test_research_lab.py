"""Research-lab storage: migration 57, scoped tokens (read token cannot
write), bounds, authority refusal, idempotency and per-symbol retention.
All tokens are obvious fakes."""
import pytest
from fastapi import HTTPException

from grid import coordinator, research_lab
from test_history_analysis import env  # noqa: F401  (PostgreSQL fixture)

ADMIN = "fake-admin-token-" + "a" * 24
READ = "fake-read-token-" + "r" * 24
OPERATOR = "fake-operator-token-" + "o" * 24


@pytest.fixture
def routes(env, monkeypatch):
    loop, pool = env
    monkeypatch.setattr(coordinator.settings, "grid_shared_token", ADMIN)
    monkeypatch.setattr(coordinator.settings, "grid_read_token", READ)
    monkeypatch.setattr(coordinator.settings, "grid_operator_token", OPERATOR)
    monkeypatch.setattr(research_lab.settings, "research_lab_keep_per_symbol", 3)
    router = research_lab.build_router(lambda: pool, coordinator.read_auth, coordinator.operator_auth)
    table = {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}

    def call(method, path, **kwargs):
        try:
            return 200, loop.run_until_complete(table[(method, path)](**kwargs))
        except HTTPException as exc:
            return exc.status_code, exc.detail
    return call


def item(n=0, kind="region", **body):
    return {"kind": kind, "symbol": "BTCUSDT", "title": f"item {n}",
            "body": {"schema": "math.geometry.region.v1", "n": n, "trading_authorized": False, **body}}


def test_migration_57_is_registered():
    from grid.migrations import MIGRATIONS
    assert (57, "research_lab", research_lab.SCHEMA) in MIGRATIONS
    assert [v for v, _, _ in MIGRATIONS].count(57) == 1


def test_storage_routes_with_token_scopes(routes):
    save = lambda payload, token: routes("POST", "/research-lab/items", payload=payload, x_grid_token=token)
    read = lambda token, **q: routes("GET", "/research-lab/items", symbol="BTCUSDT", x_grid_token=token,
                                     **{"kind": None, "limit": 50, **q})
    # The read token can read but never write or delete.
    assert save(item(), READ)[0] == 401
    assert routes("POST", "/research-lab/items/delete", payload={"item_id": "0" * 32}, x_grid_token=READ)[0] == 401
    assert save(item(), "")[0] == 401
    status, first = save(item(), OPERATOR)
    assert status == 200 and first["created"] is True
    assert save(item(), OPERATOR)[1] == {**first, "created": False}  # idempotent
    status, got = read(READ)
    assert status == 200 and [i["body"]["n"] for i in got["items"]] == [0]
    assert got["trading_authorized"] is False and got["execution_authority"] is False
    assert read("")[0] == 401
    assert read(ADMIN)[0] == 200 and read(OPERATOR)[0] == 200
    # Refusals: authority claims, unknown kinds, oversize bodies, bad symbols.
    assert save(item(1, trading_authorized=True), OPERATOR)[0] == 400
    assert save({**item(2), "body": {"nested": [{"execution_authority": True}]}}, OPERATOR)[0] == 400
    assert save({**item(3), "kind": "order"}, OPERATOR)[0] == 400
    assert save({**item(4), "symbol": "btc;drop"}, OPERATOR)[0] == 400
    assert save({**item(5), "body": {"x": "a" * (research_lab.MAX_BODY_BYTES + 1)}}, OPERATOR)[0] == 413
    assert read(READ, limit=0)[0] == 400
    # Retention: newest 3 per symbol and kind.
    for n in range(1, 6):
        assert save(item(n), OPERATOR)[0] == 200
    assert save(item(9, kind="test_result", results=[{}, {}]), OPERATOR)[0] == 200
    status, got = read(READ, kind="region")
    assert [i["body"]["n"] for i in got["items"]] == [5, 4, 3]
    status, stats = routes("GET", "/research-lab/stats", symbol="BTCUSDT", x_grid_token=READ)
    assert stats["counts"] == {"region": 3, "hypothesis": 0, "test_result": 1}
    assert stats["tested_hypotheses"] == 2
    victim = got["items"][0]["item_id"]
    assert routes("POST", "/research-lab/items/delete", payload={"item_id": victim},
                  x_grid_token=OPERATOR)[1]["deleted"] is True
    assert routes("POST", "/research-lab/items/delete", payload={"item_id": "x"}, x_grid_token=OPERATOR)[0] == 400
    assert [i["body"]["n"] for i in read(READ, kind="region")[1]["items"]] == [4, 3]


def test_reads_answer_empty_before_the_table_exists(monkeypatch):
    import asyncio

    class Con:
        async def fetchval(self, *a):
            return None

    class Pool:
        def acquire(self):
            class Ctx:
                async def __aenter__(self):
                    return Con()

                async def __aexit__(self, *exc):
                    return False
            return Ctx()

    monkeypatch.setattr(coordinator.settings, "grid_read_token", READ)
    router = research_lab.build_router(lambda: Pool(), coordinator.read_auth, coordinator.operator_auth)
    get = next(r.endpoint for r in router.routes if r.path == "/research-lab/items")
    assert asyncio.run(get(symbol="BTCUSDT", kind=None, limit=5, x_grid_token=READ))["items"] == []
