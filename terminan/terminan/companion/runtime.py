"""Non-trading WebSocket ingestion and bounded dynamic watchlist."""
from __future__ import annotations
import asyncio
import json
import logging
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
import websockets
from ..data import _decode_response
from .core import Trade, new_minute, floor_minute, RollingFlow
from terminan.paper import PaperEngine, ClosedMinute, ExecutionTrade

LOG = logging.getLogger(__name__)

class DurableSinksRequired(RuntimeError):
    def __init__(self):
        super().__init__("GRID_TERMINAN_DURABLE_SINKS_REQUIRED")


class Runtime:
    def __init__(self, metascalp, exchange, store=None, tick_size=D("0.00000001"), *, on_status=None):
        self.on_status = on_status
        self.api = metascalp
        self.exchange = exchange
        self.store = store
        self.tick_size = tick_size
        self.paper = PaperEngine()
        self.minutes = {}
        self.flow = {}
        self.symbols = []
        self.connection_id = None
        self.quality = "metascalp_aggregated"
        self.running = False

    async def refresh_watchlist(self):
        self.symbols = await self.exchange.top_volatile(20)
        return self.symbols

    def _require_safe_feed_mode(self):
        # Offline parity callers consume returned fills directly. The live
        # monitor discards returned events and has no approved durable sink.
        if self.store is not None or (self.running and self.paper.enabled):
            raise DurableSinksRequired()

    def receive(self, msg):
        if msg.get("Type", "").lower() != "trade_update":
            return []
        data = msg.get("Data") or {}
        symbol = data.get("ticker")
        if symbol not in self.symbols:
            return []
        # Legacy Meta has no approved Grid market-data writer and no
        # Terminan durable paper receipt sink. Refuse *before* processing any
        # selected-symbol trade when the old PostgreSQL store was configured:
        # silently accepting it could lose both market profiles and paper
        # fills after their competing Meta writer calls were removed.
        self._require_safe_feed_mode()
        outputs = []
        for raw in data.get("trades", []):
            try:
                ts = datetime.fromisoformat(raw["time"].replace("Z", "+00:00"))
                t = Trade(symbol, ts, D(str(raw["price"])), D(str(raw["size"])), str(raw["side"]),
                          D(str(raw.get("highPrice", raw["price"]))),
                          D(str(raw.get("lowPrice", raw["price"]))))
                if t.size <= 0 or t.price <= 0:
                    continue
            except (KeyError, ValueError, TypeError):
                continue
            current = self.minutes.get(symbol)
            slot = floor_minute(ts)
            if current and slot < current.start:
                LOG.warning("Out-of-order trade discarded %s", symbol)
                continue
            if current and slot > current.start:
                current.complete = (slot - current.start == timedelta(minutes=1))
                # Grid owns persisted market profiles; this retired Meta
                # runtime must not create a competing PostgreSQL market writer.
                # Only Terminan owns paper strategy/execution. Math owns POC.
                # A gap must never establish an executable closed-minute signal.
                if current.complete:
                    self.paper.on_closed_minute(
                        symbol, ClosedMinute(current.start, current.poc, True,
                                             "CALLER_SUPPLIED_UNATTESTED"))
                else:
                    self.paper.on_gap(symbol)
                outputs.append(("closed_minute", symbol, current))
                current = None
            if current is None:
                current = new_minute(t, self.tick_size, complete=True)
                self.minutes[symbol] = current
            else:
                current.add(t)
            self.flow.setdefault(symbol, RollingFlow()).add(t)
            fill = self.paper.on_trade(ExecutionTrade(t.symbol, t.time, t.price))
            if fill:
                # A legacy Meta DB writer is not a Terminan result ledger.
                # Preserve the in-memory paper fill for parity/migration only;
                # Terminan owns durable receipts after an accepted ledger cutover.
                outputs.append(("paper_fill", symbol, fill))
        return outputs

    def _status(self, text):
        if self.on_status:
            self.on_status(text)

    async def run(self):
        if self.running:
            raise RuntimeError("monitor already running")
        self.running = True
        try:
            self._require_safe_feed_mode()
            await self._run()
        finally:
            self.running = False

    async def _run(self):
        delay = 1
        while self.running:
            try:
                await self.api.discover()
                connections = await self.api.connections()
                if isinstance(connections, dict):
                    connections = connections.get("connections", connections.get("data", []))
                eligible = [c for c in connections if str(c.get("exchange", "")).lower() == "bybit"
                            and c.get("state") == 2]
                if not eligible:
                    raise ConnectionError("Connect a Bybit account in MetaScalp first")
                self.connection_id = eligible[0]["id"]
                await self.refresh_watchlist()
                port = int(self.api.base.rsplit(":", 1)[1])
                async with websockets.connect(f"ws://127.0.0.1:{port}/", max_size=4_194_304, close_timeout=2) as socket:
                    for symbol in self.symbols:
                        await socket.send(json.dumps({"Type":"trade_subscribe", "Data":{
                            "connectionId":self.connection_id,"ticker":symbol,"zoomIndex":1}}))
                        await socket.send(json.dumps({"Type":"orderbook_subscribe", "Data":{
                            "connectionId":self.connection_id,"ticker":symbol,"fetchSnapshot":False,"depthLevels":50}}))
                    self._status("MetaScalp connected; aggregated feed remains UNVERIFIED")
                    delay = 1
                    next_refresh = asyncio.get_running_loop().time() + 300
                    while self.running:
                        if asyncio.get_running_loop().time() > next_refresh:
                            new = await self.exchange.top_volatile(20)
                            old = set(self.symbols)
                            for symbol in old - set(new):
                                for typ in ("trade_unsubscribe", "orderbook_unsubscribe"):
                                    await socket.send(json.dumps({"Type":typ,"Data":{"connectionId":self.connection_id,"ticker":symbol}}))
                                self.paper.on_gap(symbol)
                            for symbol in set(new) - old:
                                for typ in ("trade_subscribe", "orderbook_subscribe"):
                                    await socket.send(json.dumps({"Type":typ,"Data":{"connectionId":self.connection_id,"ticker":symbol,
                                                                                        "fetchSnapshot":False}}))
                            self.symbols = new
                            next_refresh = asyncio.get_running_loop().time() + 300
                        try:
                            raw = await asyncio.wait_for(socket.recv(), timeout=1)
                            if not self.running:
                                return
                            event = _decode_response(raw.encode("utf-8") if isinstance(raw, str) else raw)
                            if type(event) is not dict:
                                raise ValueError("MetaScalp live message is not a JSON object")
                            self.receive(event)
                        except asyncio.TimeoutError:
                            continue
            except DurableSinksRequired:
                raise
            except (ConnectionError, OSError, websockets.WebSocketException, ValueError) as exc:
                self._status(f"Monitor disconnected ({type(exc).__name__}); retrying; data UNVERIFIED")
                LOG.warning("Market stream reconnect (%s)", type(exc).__name__)
            except Exception as exc:
                self._status(f"Monitor failed ({type(exc).__name__}); retrying; data UNVERIFIED")
                LOG.warning("Market stream failure (%s)", type(exc).__name__)
            if self.running:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    def stop(self):
        self.running = False
