"""The bounded backfill command must stop after one chunk per requested symbol.

Before this bound, a chunk that did not reach the launch time was queued again
and claimed again in the same run, so `market-data backfill --max-pages N`
fetched a symbol's whole history (years for BTCUSDT) instead of N pages.
"""
import asyncio

import pytest

from market_data import data_capabilities, market_backfill


class Queue:
    """Claimable states that never complete: each chunk re-queues its symbol."""

    def __init__(self, symbols):
        self.symbols = list(symbols)
        self.claims = 0

    async def claim(self, pool):
        self.claims += 1
        return {"symbol": self.symbols[(self.claims - 1) % len(self.symbols)], "timeframe": "1"}


def run(monkeypatch, symbols, *, max_chunks, fail=()):
    queue = Queue(symbols)
    calls = []

    async def backfill_symbol(pool, base_url, state, max_pages=50, pause=.08):
        calls.append((state["symbol"], max_pages))
        if state["symbol"] in fail:
            raise RuntimeError("provider refused")
        return {"symbol": state["symbol"], "complete": False}

    async def nothing(*args, **kwargs):
        return None

    class Pool:
        execute = staticmethod(nothing)

    monkeypatch.setattr(market_backfill, "claim_backfill", queue.claim)
    monkeypatch.setattr(market_backfill, "backfill_symbol", backfill_symbol)
    monkeypatch.setattr(market_backfill, "recover_stale_backfill_jobs", nothing)
    monkeypatch.setattr(data_capabilities, "set_capability", nothing)
    result = asyncio.run(market_backfill.run_backfill_worker(Pool(), "https://example.invalid",
                                                            max_pages=2, max_chunks=max_chunks))
    return result, calls, queue


def test_one_chunk_per_symbol_even_when_history_continues(monkeypatch):
    result, calls, queue = run(monkeypatch, ["BTCUSDT"], max_chunks=1)
    assert calls == [("BTCUSDT", 2)]
    assert queue.claims == 1
    assert result == {"completed": 0, "chunks": 1, "failed": 0}


def test_failed_chunks_count_towards_the_bound(monkeypatch):
    result, calls, _ = run(monkeypatch, ["BTCUSDT", "ETHUSDT"], max_chunks=2, fail={"ETHUSDT"})
    assert calls == [("BTCUSDT", 2), ("ETHUSDT", 2)]
    assert result == {"completed": 0, "chunks": 1, "failed": 1}


@pytest.mark.parametrize("bound", [0, -1, 1.5, "1", True])
def test_invalid_bound_is_refused_before_any_claim(monkeypatch, bound):
    with pytest.raises(ValueError, match="chunk bound"):
        run(monkeypatch, ["BTCUSDT"], max_chunks=bound)


def test_cli_passes_one_chunk_per_requested_symbol():
    import inspect

    from market_data import cli

    source = inspect.getsource(cli._backfill)
    assert "max_chunks=len(symbols)" in source
