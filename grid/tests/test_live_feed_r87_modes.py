"""Strict separation of passive and loopback-only modes."""
import pytest
from grid.live_feed import LiveHub


@pytest.mark.parametrize("url", [
    "wss://stream.bybit.com/v5/public/linear",
    "ws://localhost:9000", "ws://192.0.2.1:9000",
    "ws://user@127.0.0.1:9000",
])
def test_legacy_constructor_refuses_nonliteral_loopback(url):
    with pytest.raises(ValueError):
        LiveHub(url)


def test_loopback_cannot_activate_passive_epoch():
    hub = LiveHub("ws://127.0.0.1:9000")
    assert hub.activate("BTCUSDT", 1) is False
    assert hub.publish("BTCUSDT", 1, {"type": "trade", "symbol": "BTCUSDT"}) is False
