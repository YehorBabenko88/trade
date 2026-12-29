from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from grid import coordinator
from grid.config import Settings


def _limit(monkeypatch, value):
    monkeypatch.setenv("ALLOWED_NODES", value)
    monkeypatch.setattr(coordinator, "settings", Settings(_env_file=None))


def test_default_market_scope_is_bitcoin_only(monkeypatch):
    monkeypatch.delenv("MARKET_SYMBOLS", raising=False)
    assert Settings(_env_file=None).market_symbols == ("BTCUSDT",)


@pytest.mark.parametrize("value", ['["a","a"]', '["bad name"]', '[""]'])
def test_invalid_node_scope_is_rejected(monkeypatch, value):
    monkeypatch.setenv("ALLOWED_NODES", value)
    with pytest.raises(ValueError):
        Settings(_env_file=None)


@pytest.mark.asyncio
async def test_only_allowed_nodes_authenticate(monkeypatch):
    async def valid(*_args):
        return True

    monkeypatch.setattr(coordinator, "authenticate_agent", valid)
    monkeypatch.setattr(coordinator, "db", SimpleNamespace(pool=None))
    _limit(monkeypatch, '["local-worker"]')
    await coordinator.node_auth("local-worker", "credential")
    with pytest.raises(HTTPException) as error:
        await coordinator.node_auth("second-pc", "credential")
    assert error.value.status_code == 403

    _limit(monkeypatch, "[]")
    await coordinator.node_auth("second-pc", "credential")


@pytest.mark.asyncio
async def test_other_nodes_cannot_enroll_or_get_a_credential(monkeypatch):
    async def never(*_args, **_kwargs):
        raise AssertionError("a node outside the scope reached the database")

    monkeypatch.setattr(coordinator, "enroll", never)
    monkeypatch.setattr(coordinator, "issue_node_credential", never)
    monkeypatch.setattr(coordinator, "auth", lambda _token: None)
    _limit(monkeypatch, '["local-worker"]')
    with pytest.raises(HTTPException) as error:
        await coordinator.enroll_node({"enrollment_token": "t", "node_id": "second-pc"})
    assert error.value.status_code == 403
    with pytest.raises(HTTPException) as error:
        await coordinator.issue_credential("second-pc", {}, "token")
    assert error.value.status_code == 403
