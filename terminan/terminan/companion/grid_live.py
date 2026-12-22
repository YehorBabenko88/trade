"""Live trades and order book for the companion, from Grid's /market/v1/live.

Replaces the companion's former direct Bybit WebSocket collectors (raw
trade stream, order-book stream, open-interest polling) and their
PostgreSQL writers. Grid relays sequence-checked data and announces every
continuity loss with a ``gap`` event; this session turns them into the
callbacks the analysis layer already understands:

- ``on_execution(RawExecution, contiguous=bool)``
- ``on_closed(symbol, minute, status)`` for minutes closed with continuity
- ``on_book(symbol, OrderBook, exchange_ms)``
- ``on_gap(stream, symbols, reason)`` with stream ``"trades"`` or ``"orderbook"``

The session reconnects with backoff; a reconnect is a gap for both streams.
"""
from __future__ import annotations

import asyncio
import logging
import os
from decimal import Decimal, InvalidOperation

from ..data import _decode_response
from .health import HealthTracker
from .integrity import ExecutionAggregator
from .market_telemetry import MarketTelemetry
from .orderbook import OrderBook
from .raw_trades import RawExecution

LOG = logging.getLogger(__name__)
MAX_SYMBOLS = 20


def live_url(base):
    base = base.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[len("https://"):] + "/market/v1/live"
    if base.startswith("http://"):
        return "ws://" + base[len("http://"):] + "/market/v1/live"
    raise ValueError("TERMINAN_GRID_URL must be http(s)")


def parse_execution(event):
    try:
        price, qty = Decimal(event["p"]), Decimal(event["v"])
        if (not isinstance(event["id"], str) or not event["id"] or type(event["t"]) is not int
                or event["side"] not in ("Buy", "Sell") or not price.is_finite() or price <= 0
                or not qty.is_finite() or qty <= 0):
            raise ValueError
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    return RawExecution(event["symbol"], event["id"], event["t"], price, qty, event["side"])


def parse_book(event):
    book = OrderBook(event["symbol"])
    try:
        for key, side in (("bids", book.bids), ("asks", book.asks)):
            for price, size in event[key]:
                price, size = Decimal(price), Decimal(size)
                if not price.is_finite() or not size.is_finite() or price <= 0 or size <= 0:
                    raise ValueError
                side[price] = size
        book.update_id, book.sequence = int(event["u"]), int(event["seq"])
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    book.valid = bool(book.bids and book.asks and max(book.bids) < min(book.asks))
    return book if book.valid else None


class GridLiveSession:
    def __init__(self, tick_sizes, *, on_execution=None, on_closed=None, on_book=None, on_gap=None,
                 url=None, token=None, connect=None, telemetry=None):
        if not tick_sizes or len(tick_sizes) > MAX_SYMBOLS:
            raise ValueError(f"1..{MAX_SYMBOLS} symbols required")
        self.symbols = tuple(tick_sizes)
        self.aggregators = {s: ExecutionAggregator(t) for s, t in tick_sizes.items()}
        self.on_execution, self.on_closed = on_execution, on_closed
        self.on_book, self.on_gap = on_book, on_gap
        self.url = url or os.environ.get("TERMINAN_GRID_URL", "")
        self.token = token if token is not None else os.environ.get("TERMINAN_GRID_TOKEN", "")
        self.connect = connect
        self.telemetry = telemetry if telemetry is not None else MarketTelemetry()
        self.health = HealthTracker()
        self.stop_event = asyncio.Event()
        self.tasks = []

    async def start(self):
        if self.tasks:
            raise RuntimeError("live session already started")
        if not self.url and self.connect is None:
            raise ValueError("TERMINAN_GRID_URL is not set")
        self.stop_event.clear()
        self.tasks.append(asyncio.create_task(self._run()))
        return self.tasks

    async def stop(self):
        self.stop_event.set()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()

    def _open(self):
        if self.connect is not None:
            return self.connect(self.symbols)
        import websockets
        target = live_url(self.url) + "?symbols=" + ",".join(self.symbols)
        return websockets.connect(target, additional_headers={"x-grid-token": self.token},
                                  max_size=8 * 2**20, close_timeout=2)

    async def _run(self):
        delay = 1
        while not self.stop_event.is_set():
            try:
                async with self._open() as socket:
                    delay = 1
                    async for raw in socket:
                        event = _decode_response(raw.encode("utf-8") if isinstance(raw, str) else raw)
                        if type(event) is not dict:
                            raise ValueError("Grid live message is not a JSON object")
                        await self.handle(event)
                reason = "grid_closed"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = type(exc).__name__
                LOG.warning("Grid live feed failed (%s)", reason)
            await self.gap("trades", self.symbols, reason)
            await self.gap("orderbook", self.symbols, reason)
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, 30)

    async def handle(self, event):
        kind, symbol = event.get("type"), event.get("symbol")
        if symbol not in self.aggregators:
            return
        if kind == "trade":
            execution = parse_execution(event)
            if execution is None:
                self.health.reject(symbol)
                await self.gap("trades", (symbol,), "invalid_trade")
                return
            await self._execution(execution)
        elif kind == "book":
            book = parse_book(event)
            if book is None:
                await self.gap("orderbook", (symbol,), "invalid_book")
                return
            self.telemetry.observe("orderbook", symbol)
            if self.on_book:
                await self.on_book(symbol, book, event.get("t"))
        elif kind == "gap" and event.get("stream") in ("trades", "orderbook"):
            await self.gap(event["stream"], (symbol,), str(event.get("reason", "grid_gap")))

    async def _execution(self, event):
        aggregator = self.aggregators[event.symbol]
        before = len(aggregator.closed)
        if aggregator.accept(event) is None:
            return
        self.health.record(event)
        self.telemetry.observe("trades", event.symbol)
        quality = aggregator.quality.get(event.symbol)
        contiguous = bool(quality and quality.contiguous)
        if self.on_execution:
            await self.on_execution(event, contiguous=contiguous)
        for symbol, minute, status in aggregator.closed[before:]:
            if status == "observed_contiguous" and self.on_closed:
                await self.on_closed(symbol, minute, status)

    async def gap(self, stream, symbols, reason):
        symbols = [s for s in symbols if s in self.aggregators]
        for symbol in symbols:
            self.telemetry.gap(stream, symbol)
            if stream == "trades":
                self.aggregators[symbol].gap([symbol], reason)
                self.health.gap(symbol)
        if symbols and self.on_gap:
            await self.on_gap(stream, symbols, reason)
