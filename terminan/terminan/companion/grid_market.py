"""Market data for the MetaScalp companion, read from Grid's /market/v1 API.

Replaces the companion's former direct Bybit client (tickers, instruments,
klines). Grid is the only module talking to Bybit.

Configuration: ``TERMINAN_GRID_URL`` and ``TERMINAN_GRID_TOKEN`` (same as the
web terminal).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal as D, InvalidOperation

from ..data import _decode_response
from .core import Candle
from .http_client import ManagedAsyncClient

GRID_API = "grid.market.v1"
TIMEFRAMES = {"M1": "1m", "H1": "1h", "D1": "1d"}


@dataclass(frozen=True)
class Instrument:
    symbol: str
    tick_size: D
    launch_ms: int
    status: str


class GridUnavailable(RuntimeError):
    pass


def _decimal(value):
    try:
        number = D(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() else None


class GridMarket:
    def __init__(self, url=None, token=None, *, client=None):
        self.url = (url or os.environ.get("TERMINAN_GRID_URL", "")).rstrip("/")
        self.token = token if token is not None else os.environ.get("TERMINAN_GRID_TOKEN", "")
        # Constructing never fails: an unconfigured Grid is reported per request,
        # so the companion window still starts and shows the reason.
        self.client = client or (ManagedAsyncClient(base_url=self.url, timeout=20) if self.url else None)

    async def get(self, path, params=None):
        if self.client is None:
            raise GridUnavailable("TERMINAN_GRID_URL is not set")
        response = await self.client.get("/market/v1/" + path, params=params or {},
                                         headers={"x-grid-token": self.token})
        if response.status_code != 200:
            raise GridUnavailable(f"Grid answered HTTP {response.status_code}")
        try:
            body = _decode_response(response.content)
        except (UnicodeError, ValueError, RecursionError):
            raise GridUnavailable("invalid Grid JSON response") from None
        if not isinstance(body, dict) or body.get("api") != GRID_API:
            raise GridUnavailable("unexpected Grid API version")
        return body

    async def instruments(self):
        result = {}
        for row in (await self.get("instruments")).get("instruments", []):
            tick = _decimal(row.get("tick_size"))
            symbol = str(row.get("symbol", ""))
            if tick and tick > 0 and symbol.endswith("USDT") and row.get("status") == "Trading":
                result[symbol] = Instrument(symbol, tick, 0, "Trading")
        return result

    async def market_overview(self, symbols=None):
        """{symbol: (24h change %, 24h turnover, open interest)} for symbols with data."""
        params = {"symbols": ",".join(symbols)} if symbols else {}
        rows = {}
        for row in (await self.get("overview", params)).get("symbols", []):
            change, turnover, oi = (_decimal(row.get(k)) for k in ("change_24h", "turnover_24h", "oi"))
            if change is None or turnover is None:
                continue
            rows[row["symbol"]] = (change * 100, turnover, oi if oi is not None else D(0))
        return rows

    async def top_volatile(self, count=20, min_turnover=D("1000000")):
        ranked = [(abs(change), turnover, symbol)
                  for symbol, (change, turnover, _) in (await self.market_overview()).items()
                  if symbol.endswith("USDT") and turnover >= min_turnover]
        ranked.sort(reverse=True)
        return [symbol for _, _, symbol in ranked[:count]]

    async def candles(self, symbol, timeframe, limit=1000):
        """Closed candles oldest->newest as core.Candle (for levels)."""
        if timeframe not in TIMEFRAMES:
            raise ValueError("unsupported timeframe")
        body = await self.get("candles", {"symbol": symbol, "timeframe": TIMEFRAMES[timeframe], "limit": limit})
        out = []
        for row in body.get("candles", []):
            if not row.get("complete"):
                continue
            o, h, l, c, v = (_decimal(row.get(k)) for k in ("o", "h", "l", "c", "v"))
            if None in (o, h, l, c, v):
                continue
            out.append(Candle(datetime.fromtimestamp(row["t"] / 1000, timezone.utc), h, l, o, c, v))
        return out

    async def footprint_window(self, symbol, start_ms, end_ms):
        body = await self.get("footprint", {"symbol": symbol, "start_ms": start_ms, "end_ms": end_ms})
        return body.get("rows", [])

    async def close(self):
        if self.client is not None:
            await self.client.aclose()
