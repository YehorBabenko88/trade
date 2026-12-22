"""Regression for continuity after a shared subscriber queue overflows."""
import pytest

from grid.live_feed import QUEUE_SIZE, Subscriber


@pytest.mark.parametrize("count", [1, 2, 60])
def test_backlog_invalidates_every_subscribed_symbol(count):
    symbols = tuple(f"TEST{i}USDT" for i in range(count))
    sub = Subscriber(symbols)
    expected = {(symbol, stream) for symbol in symbols
                for stream in ("trades", "orderbook")}
    for _ in range(2):
        for i in range(QUEUE_SIZE):
            sub.offer({"type": "trade", "symbol": symbols[i % count]})
        sub.offer({"type": "trade", "symbol": symbols[0]})
        assert sub.queue.qsize() == len(expected)
        gaps = [sub.queue.get_nowait() for _ in expected]
        assert {(g["symbol"], g["stream"]) for g in gaps} == expected
        assert all(g["type"] == "gap" and g["reason"] == "client_backlog" for g in gaps)
        assert sub.queue.empty()
        event = {"type": "book", "symbol": symbols[-1]}
        sub.offer(event)
        assert sub.queue.get_nowait() == event


def test_subscriber_rejects_unrepresentable_gap_set():
    with pytest.raises(OverflowError):
        Subscriber(tuple(str(i) for i in range(QUEUE_SIZE // 2 + 1)))
