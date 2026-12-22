"""The companion reads market data only from Grid: REST overview/instruments/
candles/footprint and the /market/v1/live WebSocket."""
import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal as D

import httpx
import pytest

from terminan.companion.flow_history import read_flow_history, to_orderflow_records
from terminan.companion.grid_live import GridLiveSession, live_url, parse_book, parse_execution
from terminan.companion.grid_market import GridMarket, GridUnavailable
from terminan.companion.sync_journal import SyncJournal
from terminan.companion.terminal_pipeline import build_terminal_pipeline

MIN = 60_000


def grid(handler):
    seen = []

    def wrap(request):
        seen.append(request)
        body = handler(request.url.path.removeprefix("/market/v1/"), dict(request.url.params))
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, json={"api": "grid.market.v1", **body})

    client = httpx.AsyncClient(base_url="http://grid", transport=httpx.MockTransport(wrap))
    return GridMarket("http://grid", "tok", client=client), seen


@pytest.mark.asyncio
async def test_market_reads_instruments_overview_and_closed_candles_with_token():
    def handler(path, q):
        if path == "instruments":
            return {"instruments": [{"symbol": "BTCUSDT", "status": "Trading", "tick_size": "0.1"},
                                    {"symbol": "ETHUSDT", "status": "Closed", "tick_size": "0.01"},
                                    {"symbol": "XUSDT", "status": "Trading", "tick_size": "0"}]}
        if path == "overview":
            return {"symbols": [{"symbol": "BTCUSDT", "change_24h": "0.05", "turnover_24h": "5000000", "oi": "7"},
                                {"symbol": "ETHUSDT", "change_24h": "-0.10", "turnover_24h": "9000000", "oi": None},
                                {"symbol": "DUSTUSDT", "change_24h": "0.90", "turnover_24h": "10", "oi": "1"},
                                {"symbol": "NOUSDT", "change_24h": None, "turnover_24h": "1"}]}
        if path == "candles":
            assert q["timeframe"] == "1h"
            return {"candles": [{"t": 0, "o": "1", "h": "3", "l": "0.5", "c": "2", "v": "9", "complete": True},
                                {"t": 3_600_000, "o": "2", "h": "4", "l": "1", "c": "3", "v": "1", "complete": False}]}
    market, seen = grid(handler)
    assert list(await market.instruments()) == ["BTCUSDT"]
    overview = await market.market_overview()
    assert overview["BTCUSDT"] == (D("5.00"), D("5000000"), D("7"))
    assert overview["ETHUSDT"][2] == 0 and "NOUSDT" not in overview
    assert await market.top_volatile(5) == ["ETHUSDT", "BTCUSDT"]
    candles = await market.candles("BTCUSDT", "H1")
    assert len(candles) == 1 and candles[0].high == D("3")
    assert all(r.headers["x-grid-token"] == "tok" for r in seen)
    with pytest.raises(ValueError):
        await market.candles("BTCUSDT", "M5")
    await market.close()


@pytest.mark.asyncio
async def test_market_fails_closed_on_status_or_contract():
    market, _ = grid(lambda path, q: None)
    with pytest.raises(GridUnavailable):
        await market.instruments()
    client = httpx.AsyncClient(base_url="http://grid", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"api": "other"})))
    with pytest.raises(GridUnavailable):
        await GridMarket("http://grid", "", client=client).instruments()
    unconfigured = GridMarket("", "")
    with pytest.raises(GridUnavailable):
        await unconfigured.instruments()
    await unconfigured.close()


@pytest.mark.asyncio
async def test_flow_history_turns_footprint_cells_into_side_records_day_by_day():
    calls = []

    class Grid:
        async def footprint_window(self, symbol, start_ms, end_ms):
            calls.append((start_ms, end_ms))
            return [{"t": start_ms, "price": "100.5", "buy_v": "2", "sell_v": "0"},
                    {"t": start_ms + MIN, "price": "100", "buy_v": "1", "sell_v": "3"}]

    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
    snap = await read_flow_history(Grid(), symbol="BTCUSDT", start=start, end=end)
    assert [b - a for a, b in calls] == [86_400_000, 43_200_000]
    assert snap.status == "UNVERIFIED" and not snap.truncated
    first = snap.trades[0]
    assert (first.trade_id, first.side, first.price, first.quantity) == (
        f"fp:{calls[0][0]}:100.5:buy", "buy", D("100.5"), D("2"))
    assert [t.side for t in snap.trades[:3]] == ["buy", "buy", "sell"]
    assert len(to_orderflow_records(snap)) == 6
    limited = await read_flow_history(Grid(), symbol="BTCUSDT", start=start, end=end, limit=2)
    assert limited.truncated and len(limited.trades) == 2
    with pytest.raises(ValueError):
        await read_flow_history(Grid(), symbol="BTCUSDT", start=end, end=start)


def test_sync_journal_is_local_sqlite(tmp_path):
    journal = SyncJournal(tmp_path / "j.sqlite3")
    journal.initialize()
    assert journal.get(1, "BTCUSDT") is None
    journal.mark(1, "BTCUSDT", "g1", "pending")
    journal.mark(1, "BTCUSDT", "g1", "verified", "ok")
    record = journal.get(1, "BTCUSDT")
    assert (record.generation, record.state, record.detail) == ("g1", "verified", "ok")
    with pytest.raises(ValueError):
        journal.mark(1, "BTCUSDT", "g2", "unknown")


def test_live_parsers_validate_events():
    assert live_url("https://grid.example/") == "wss://grid.example/market/v1/live"
    assert live_url("http://127.0.0.1:8000") == "ws://127.0.0.1:8000/market/v1/live"
    trade = {"type": "trade", "symbol": "BTCUSDT", "id": "t1", "t": 1, "p": "10", "v": "2", "side": "Buy"}
    assert parse_execution(trade).quantity == D("2")
    assert parse_execution(dict(trade, p="0")) is None
    assert parse_execution(dict(trade, side="X")) is None
    book = {"symbol": "BTCUSDT", "u": 5, "seq": 9, "bids": [["9", "1"]], "asks": [["10", "2"]]}
    assert parse_book(book).sequence == 9
    assert parse_book(dict(book, bids=[["11", "1"]])) is None


class Socket:
    def __init__(self, events, release):
        self.events, self.release = events, release

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        for event in self.events:
            yield json.dumps(event)
        await self.release.wait()


@pytest.mark.asyncio
async def test_live_session_routes_trades_books_and_gaps():
    executions, books, gaps, opened = [], [], [], []
    release = asyncio.Event()
    events = [
        {"type": "ready", "symbol": "BTCUSDT"},
        {"type": "trade", "symbol": "BTCUSDT", "id": "a", "t": 60_000, "p": "10", "v": "1", "side": "Buy"},
        {"type": "trade", "symbol": "OTHER", "id": "b", "t": 60_001, "p": "10", "v": "1", "side": "Buy"},
        {"type": "book", "symbol": "BTCUSDT", "t": 5, "u": 1, "seq": 1, "bids": [["9", "1"]], "asks": [["10", "1"]]},
        {"type": "gap", "symbol": "BTCUSDT", "stream": "orderbook", "reason": "orderbook_sequence"},
        {"type": "trade", "symbol": "BTCUSDT", "id": "c", "t": 60_002, "p": "-1", "v": "1", "side": "Buy"},
    ]

    async def on_execution(event, *, contiguous):
        executions.append(event.execution_id)

    async def on_book(symbol, book, ts):
        books.append((symbol, ts))

    async def on_gap(stream, symbols, reason):
        gaps.append((stream, tuple(symbols), reason))

    def connect(symbols):
        opened.append(symbols)
        return Socket(events, release)

    live = GridLiveSession({"BTCUSDT": D("0.5")}, on_execution=on_execution, on_book=on_book,
                           on_gap=on_gap, connect=connect)
    await live.start()
    for _ in range(100):
        if len(gaps) >= 2:
            break
        await asyncio.sleep(0.01)
    await live.stop()
    assert opened == [("BTCUSDT",)]
    assert executions == ["a"]
    assert books == [("BTCUSDT", 5)]
    assert gaps == [("orderbook", ("BTCUSDT",), "orderbook_sequence"),
                    ("trades", ("BTCUSDT",), "invalid_trade")]
    assert live.telemetry.snapshot().events


@pytest.mark.asyncio
async def test_live_disconnect_is_a_gap_on_both_streams():
    gaps = []

    class Broken:
        async def __aenter__(self):
            raise OSError("refused")

        async def __aexit__(self, *exc):
            return False

    async def on_gap(stream, symbols, reason):
        gaps.append((stream, reason))

    live = GridLiveSession({"BTCUSDT": D("1")}, on_gap=on_gap, connect=lambda s: Broken())
    await live.start()
    for _ in range(100):
        if len(gaps) >= 2:
            break
        await asyncio.sleep(0.01)
    await live.stop()
    assert gaps[:2] == [("trades", "OSError"), ("orderbook", "OSError")]
    with pytest.raises(ValueError):
        GridLiveSession({f"S{i}USDT": D("1") for i in range(21)})


def test_terminal_pipeline_uses_grid_live_feed():
    created = {}

    def factory(ticks, **callbacks):
        created.update(callbacks, ticks=ticks)
        return "live"

    live, crossing = build_terminal_pipeline({"BTCUSDT": D("1")}, object(), {}, live_factory=factory)
    assert live == "live" and crossing is not None
    assert set(created) >= {"on_execution", "on_gap", "on_closed", "ticks"}
