"""Passive downstream relay for collector-owned live trades and order book.

The production relay never connects to Bybit; a literal loopback-only
compatibility mode retains the existing socket regression contract. Readiness follows an admitted collector
epoch, not the presence of UI subscribers. The collector adapter is responsible
for authentication, durable raw capture, decoding and validation.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from decimal import Decimal

log = logging.getLogger(__name__)
DEPTH = 50
QUEUE_SIZE = 5000


@dataclass
class OrderBook:
    """Bybit snapshot/delta book with fail-closed sequence validation (from Meta)."""
    symbol: str
    bids: dict = field(default_factory=dict)
    asks: dict = field(default_factory=dict)
    update_id: int | None = None
    sequence: int | None = None
    valid: bool = False

    def reset(self):
        self.bids.clear()
        self.asks.clear()
        self.update_id = self.sequence = None
        self.valid = False

    def apply(self, message):
        data = message.get("data") if isinstance(message, dict) else None
        if not isinstance(data, dict) or data.get("s") != self.symbol:
            self.reset()
            return False
        kind, uid, seq = message.get("type"), data.get("u"), data.get("seq")
        if type(uid) is not int or type(seq) is not int or uid < 0 or seq < 0:
            self.reset()
            return False
        if kind == "snapshot":
            self.reset()
        elif kind != "delta" or not self.valid or uid <= self.update_id or seq <= self.sequence:
            # Bybit may skip update ids; require strictly increasing ids and sequence.
            self.reset()
            return False
        try:
            for key, book in (("b", self.bids), ("a", self.asks)):
                for price_text, size_text in data.get(key, []):
                    price, size = Decimal(str(price_text)), Decimal(str(size_text))
                    if not price.is_finite() or not size.is_finite() or price <= 0 or size < 0:
                        raise ValueError("invalid level")
                    if size == 0:
                        book.pop(price, None)
                    else:
                        book[price] = size
        except (ValueError, TypeError, ArithmeticError):
            self.reset()
            return False
        self.update_id, self.sequence = uid, seq
        self.valid = bool(self.bids and self.asks and max(self.bids) < min(self.asks))
        if not self.valid:
            self.reset()
        return self.valid

    def top(self, depth=DEPTH):
        return ([[str(p), str(self.bids[p])] for p in sorted(self.bids, reverse=True)[:depth]],
                [[str(p), str(self.asks[p])] for p in sorted(self.asks)[:depth]])


def parse_trades(message, symbol):
    """publicTrade message -> trade events; malformed rows raise ValueError."""
    if message.get("topic") != f"publicTrade.{symbol}":
        return []
    out = []
    for row in message.get("data", []):
        if (row.get("s") != symbol or not isinstance(row.get("i"), str) or not row["i"]
                or type(row.get("T")) is not int or row["T"] <= 0 or row.get("S") not in ("Buy", "Sell")):
            raise ValueError("malformed publicTrade row")
        price, qty = Decimal(str(row["p"])), Decimal(str(row["v"]))
        if not price.is_finite() or not qty.is_finite() or price <= 0 or qty <= 0:
            raise ValueError("malformed publicTrade price/size")
        out.append({"type": "trade", "symbol": symbol, "id": row["i"], "t": row["T"],
                    "p": str(price), "v": str(qty), "side": row["S"]})
    return out


class Subscriber:
    def __init__(self, symbols):
        self.symbols = tuple(symbols)
        if 2 * len(self.symbols) > QUEUE_SIZE:
            raise OverflowError("subscriber gap set exceeds queue capacity")
        self.queue = asyncio.Queue(QUEUE_SIZE)

    def offer(self, event):
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            # A slow client loses continuity explicitly instead of silently.
            while not self.queue.empty():
                self.queue.get_nowait()
            # The queue is shared by all symbols; the discarded events may
            # belong to any of them, including earlier continuity markers.
            for symbol in self.symbols:
                for stream in ("trades", "orderbook"):
                    self.queue.put_nowait({"type": "gap", "symbol": symbol,
                                           "stream": stream, "reason": "client_backlog"})


class LiveHub:
    """Passive, process-local relay; only a collector adapter may call producer methods.

    The adapter must independently verify assignment, epoch, both subscription
    acknowledgements and durable raw/validation receipts before activation or
    publication. This class does not authenticate producers or own their lifecycle.
    An epoch is a strictly increasing positive integer for each managed symbol.
    """
    def __init__(self, ws_url=None, *, connect=None, book_interval=0.1,
                 max_symbols=60, max_clients=64):
        # Preserve the existing real-socket loopback compatibility contract.
        # Production is passive only: no exchange URL, DNS name or proxy.
        if ws_url is not None:
            parsed = urlsplit(ws_url)
            if (parsed.scheme != 'ws' or parsed.username or parsed.password or
                    not parsed.hostname or not ipaddress.ip_address(parsed.hostname).is_loopback or
                    parsed.port is None or parsed.query or parsed.fragment):
                raise ValueError('only literal loopback websocket compatibility is supported')
            if connect is not None:
                raise ValueError('custom connector is not supported in loopback compatibility mode')
        elif connect is not None:
            raise ValueError('passive relay cannot dial')
        self.ws_url = ws_url
        self.book_interval = book_interval
        self.tasks = {}
        self._closing = {}
        if type(max_symbols) is not int or not 1 <= max_symbols <= 60:
            raise ValueError("invalid live symbol limit")
        if type(max_clients) is not int or not 1 <= max_clients <= 64:
            raise ValueError("invalid live client limit")
        self.max_symbols = max_symbols
        self.max_clients = max_clients
        self.subscribers = {}
        self._clients = set()
        self._epochs = {}
        self._ready = set()
        self._trade_only = set()
        self._capture_tasks = {}

    def subscribe(self, symbols):
        symbols = tuple(dict.fromkeys(symbols))
        if not symbols:
            raise ValueError("live symbols required")
        if (len(self._clients) >= self.max_clients or
                len(set(self.subscribers) | set(symbols) | set(self._closing)) > self.max_symbols):
            raise OverflowError("live admission limit reached")
        sub = Subscriber(symbols)
        self._clients.add(sub)
        for symbol in symbols:
            self.subscribers.setdefault(symbol, set()).add(sub)
            if self.ws_url is not None:
                if symbol not in self.tasks and symbol not in self._closing:
                    self.tasks[symbol] = asyncio.create_task(self._loopback_symbol_loop(symbol))
                continue
            if symbol in self._ready:
                sub.offer({"type": "ready", "symbol": symbol})
            elif symbol in self._trade_only:
                sub.offer({"type": "gap", "symbol": symbol, "stream": "orderbook",
                           "reason": "collector_trade_only"})
            else:
                for stream in ("trades", "orderbook"):
                    sub.offer({"type": "gap", "symbol": symbol, "stream": stream,
                               "reason": "collector_unavailable"})
        return sub

    async def unsubscribe(self, sub):
        self._clients.discard(sub)
        stopped = []
        for symbol in sub.symbols:
            watchers = self.subscribers.get(symbol)
            if watchers is not None:
                watchers.discard(sub)
                if not watchers:
                    self.subscribers.pop(symbol, None)
                    if self.ws_url is not None and symbol in self.tasks:
                        task = self.tasks.pop(symbol)
                        self._closing[symbol] = task
                        # Install every completion callback before any await:
                        # cancellation of a multi-symbol unsubscribe must not
                        # strand the close fence for the remaining symbols.
                        task.add_done_callback(lambda t, s=symbol: self._finish_loopback_close(s, t))
                        task.cancel()
                        stopped.append(task)
        if stopped:
            await asyncio.shield(asyncio.gather(*stopped, return_exceptions=True))

    def _finish_loopback_close(self, symbol, task):
        if self._closing.get(symbol) is not task:
            return
        self._closing.pop(symbol)
        if self.subscribers.get(symbol) and symbol not in self.tasks:
            self.tasks[symbol] = asyncio.create_task(self._loopback_symbol_loop(symbol))

    def _emit(self, symbol, event):
        for sub in tuple(self.subscribers.get(symbol, ())):
            sub.offer(event)

    def _gap(self, symbol, reason, streams=("trades", "orderbook")):
        for stream in streams:
            self._emit(symbol, {"type": "gap", "symbol": symbol,
                                "stream": stream, "reason": reason})

    def activate(self, symbol, epoch):
        if type(symbol) is not str or not symbol or type(epoch) is not int or epoch <= 0:
            raise ValueError("invalid collector epoch")
        if self.ws_url is not None or symbol in self._capture_tasks or epoch <= self._epochs.get(symbol, 0):
            return False
        if symbol not in self._epochs and len(self._epochs) >= self.max_symbols:
            raise OverflowError("collector epoch inventory limit")
        if symbol in self._ready or symbol in self._trade_only:
            self._gap(symbol, "collector_epoch_changed")
        self._trade_only.discard(symbol)
        self._epochs[symbol] = epoch
        self._ready.add(symbol)
        self._emit(symbol, {"type": "ready", "symbol": symbol})
        return True

    def invalidate(self, symbol, epoch):
        if type(epoch) is not int or epoch <= 0 or self.ws_url is not None:
            return False
        if ((symbol not in self._ready and symbol not in self._trade_only) or
                self._epochs.get(symbol) != epoch):
            return False
        self._ready.discard(symbol)
        self._trade_only.discard(symbol)
        self._gap(symbol, "collector_unavailable")
        return True

    def publish(self, symbol, epoch, event):
        if type(epoch) is not int or epoch <= 0 or self.ws_url is not None:
            return False
        if self._epochs.get(symbol) != epoch:
            return False
        if symbol not in self._ready and (symbol not in self._trade_only or
                type(event) is not dict or event.get("type") != "trade"):
            return False
        if (type(event) is not dict or event.get("symbol") != symbol or
                event.get("type") not in ("trade", "book")):
            raise ValueError("invalid collector event")
        self._emit(symbol, event)
        return True

    async def run_trade_capture(self, collector, *, epoch):
        """Own one already-configured bounded PublicTradeCollector in this loop.

        Explicit capture entrypoint, not a worker/coordinator production cutover.
        No second connector or execution writer. L2 is explicitly unavailable;
        do not emit the legacy both-topics ready event for a trade-only ACK.
        """
        from market_data.collector import PublicTradeCollector

        if self.ws_url is not None:
            raise RuntimeError('loopback compatibility cannot own a collector')
        if type(collector) is not PublicTradeCollector:
            raise TypeError("canonical collector required")
        symbol = collector.symbol
        if type(epoch) is not int or epoch <= self._epochs.get(symbol, 0):
            raise ValueError("stale collector epoch")
        if (symbol in self._capture_tasks or symbol in self._ready or
                symbol in self._trade_only):
            raise RuntimeError("collector already owned")
        if collector.on_subscription_ready is not None or collector.on_validated_observation is not None:
            raise ValueError("collector observer already configured")
        if symbol not in self._epochs and len(self._epochs) >= self.max_symbols:
            raise OverflowError("collector epoch inventory limit")
        self._epochs[symbol] = epoch
        self._capture_tasks[symbol] = asyncio.current_task()
        ack = False

        async def ready(name, receipt):
            nonlocal ack
            if (name != symbol or receipt.get("symbol") != symbol or
                    receipt.get("readiness_scope") != "SUBSCRIPTION_ACK_CAPTURED_NOT_MARKET_COVERAGE"):
                raise ValueError("collector ACK required")
            ack = True
            self._trade_only.add(symbol)
            self._emit(symbol, {"type": "gap", "symbol": symbol,
                                "stream": "orderbook", "reason": "collector_trade_only"})

        async def observe(trades, reference, validation_sha256):
            if not ack or not reference.metadata_sha256 or not validation_sha256:
                raise ValueError("validated collector observation required")
            for trade in trades:
                if trade.symbol != symbol:
                    raise ValueError("collector symbol mismatch")
                if not self.publish(symbol, epoch, {
                    "type": "trade", "symbol": symbol, "id": trade.trade_id,
                    "t": trade.ts_ms, "p": str(trade.price), "v": str(trade.qty),
                    "side": trade.side,
                }):
                    raise RuntimeError("collector epoch no longer current")

        collector.on_subscription_ready = ready
        collector.on_validated_observation = observe
        try:
            return await collector.run()
        finally:
            self.invalidate(symbol, epoch)
            self._capture_tasks.pop(symbol, None)
            collector.on_subscription_ready = None
            collector.on_validated_observation = None

    async def _loopback_symbol_loop(self, symbol):
        # Only the existing literal-loopback compatibility transport. No
        # provider URL can be supplied and proxying is disabled.
        from websockets.asyncio.client import connect

        class LoopbackConnect(connect):
            def process_redirect(self, exc):
                # Refuse redirects, including a loopback-to-exchange redirect.
                return exc

        delay = 1
        while True:
            try:
                async with LoopbackConnect(self.ws_url, ping_interval=20,
                        ping_timeout=20, max_queue=10000, close_timeout=5,
                        proxy=None) as ws:
                    await self._stream(ws, symbol)
                    reason = "upstream_closed"
                delay = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = type(exc).__name__
                log.warning("loopback live feed %s failed: %s", symbol, reason)
            self._gap(symbol, reason)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _stream(self, ws, symbol):
        topics = [f"publicTrade.{symbol}", f"orderbook.{DEPTH}.{symbol}"]
        await ws.send(json.dumps({"op": "subscribe", "args": topics}))
        book = OrderBook(symbol)
        last_book = 0.0
        pending_book = None
        acked = False
        while True:
            timeout = 45
            if pending_book is not None:
                timeout = max(0.0, last_book + self.book_interval - time.monotonic())
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
            except asyncio.TimeoutError:
                if pending_book is None:
                    raise
                raw = None
            if raw is not None:
                message = json.loads(raw)
                if message.get("op") == "subscribe":
                    if message.get("success") is not True:
                        raise RuntimeError("Bybit rejected live subscription")
                    if not acked:
                        acked = True
                        self._emit(symbol, {"type": "ready", "symbol": symbol})
                    continue
                if not acked:
                    continue
                topic = message.get("topic", "")
                if topic.startswith("publicTrade."):
                    for event in parse_trades(message, symbol):
                        self._emit(symbol, event)
                elif topic.startswith("orderbook."):
                    was_valid = book.valid
                    if book.apply(message):
                        bids, asks = book.top()
                        pending_book = {"type": "book", "symbol": symbol, "t": message.get("ts"),
                                        "u": book.update_id, "seq": book.sequence, "bids": bids, "asks": asks}
                    elif was_valid or message.get("type") == "snapshot":
                        pending_book = None
                        self._gap(symbol, "orderbook_sequence", ("orderbook",))
            if pending_book is not None and time.monotonic() - last_book >= self.book_interval:
                self._emit(symbol, pending_book)
                pending_book = None
                last_book = time.monotonic()
