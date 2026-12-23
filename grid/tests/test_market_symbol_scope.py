import pytest

from grid import bybit
from grid.config import Settings


@pytest.mark.asyncio
async def test_market_universe_is_restricted_to_active_configured_symbols(monkeypatch):
    async def discover(_url):
        return [{"symbol": "BTCUSDT"}, {"symbol": "ETHUSDT"}]

    monkeypatch.setattr(bybit, "linear_symbols", discover)
    monkeypatch.setenv("MARKET_SYMBOLS", '["ETHUSDT","UNAVAILABLE"]')
    monkeypatch.setattr("grid.config.settings", Settings(_env_file=None))
    assert await bybit.configured_linear_symbols("fixture") == [{"symbol": "ETHUSDT"}]

    monkeypatch.setenv("MARKET_SYMBOLS", '["UNAVAILABLE"]')
    monkeypatch.setattr("grid.config.settings", Settings(_env_file=None))
    with pytest.raises(RuntimeError, match="none of the configured"):
        await bybit.configured_linear_symbols("fixture")
