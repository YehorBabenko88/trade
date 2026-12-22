"""Flow History from Grid's stored footprint (executed volume per minute and price).

Never infer completeness from imported rows. All public values are immutable,
Decimal-preserving, and scoped to one instrument and a half-open UTC interval.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class HistoricalTrade:
    trade_id: str
    timestamp: datetime
    price: Decimal
    quantity: Decimal
    side: str


@dataclass(frozen=True)
class FlowHistorySnapshot:
    symbol: str
    start: datetime
    end: datetime
    trades: tuple[HistoricalTrade, ...]
    status: str = "UNVERIFIED"
    truncated: bool = False


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("timezone-aware datetime required")
    return value.astimezone(timezone.utc)


DAY_MS = 86_400_000


def _ms(value: datetime) -> int:
    delta = _utc(value) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


async def read_flow_history(grid, *, symbol: str, start: datetime, end: datetime,
                            limit: int = 5000) -> FlowHistorySnapshot:
    """Executed volume per (minute, price, aggressor side) from Grid's footprint.

    Each footprint cell becomes one aggregated record (trade_id
    ``fp:<minute_ms>:<price>:<side>``), so per-minute order-flow buckets are
    exact while individual prints are not reconstructed. Requests longer
    than 24h are fetched day by day. No silent truncation: ``limit`` caps
    the records and sets ``truncated``.
    """
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("explicit symbol required")
    if type(limit) is not int or not 1 <= limit <= 100000:
        raise ValueError("limit must be between 1 and 100000")
    start, end = _utc(start), _utc(end)
    if start >= end:
        raise ValueError("start must precede end")
    trades = []
    cursor, stop = _ms(start), _ms(end)
    while cursor < stop and len(trades) <= limit:
        chunk_end = min(stop, cursor + DAY_MS)
        for row in await grid.footprint_window(symbol, cursor, chunk_end):
            when = datetime.fromtimestamp(int(row["t"]) / 1000, timezone.utc)
            price = Decimal(str(row["price"]))
            for side, key in (("buy", "buy_v"), ("sell", "sell_v")):
                quantity = Decimal(str(row.get(key) or 0))
                if quantity > 0:
                    trades.append(HistoricalTrade(f"fp:{row['t']}:{price}:{side}", when, price, quantity, side))
        cursor = chunk_end
    truncated = len(trades) > limit
    return FlowHistorySnapshot(symbol, start, end, tuple(trades[:limit]), truncated=truncated)


def to_orderflow_records(snapshot: FlowHistorySnapshot) -> tuple[Mapping[str, object], ...]:
    """Bridge Grid footprint history to the Order Flow adapter's record contract.

    Milliseconds are derived by integer timedelta arithmetic, never floating
    point. The source snapshot remains UNVERIFIED and is not modified.
    """
    if not isinstance(snapshot, FlowHistorySnapshot):
        raise TypeError("FlowHistorySnapshot required")
    if snapshot.status != "UNVERIFIED":
        raise ValueError("unsupported historical verification status")
    if not isinstance(snapshot.trades, tuple):
        raise TypeError("immutable tuple of historical trades required")
    if type(snapshot.truncated) is not bool:
        raise TypeError("boolean truncation flag required")
    if not isinstance(snapshot.symbol, str) or not snapshot.symbol.strip():
        raise ValueError("explicit snapshot symbol required")
    start, end = _utc(snapshot.start), _utc(snapshot.end)
    if start >= end:
        raise ValueError("invalid snapshot interval")
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    records = []
    for trade in snapshot.trades:
        if not isinstance(trade, HistoricalTrade):
            raise TypeError("HistoricalTrade required")
        if not isinstance(trade.price, Decimal) or not isinstance(trade.quantity, Decimal):
            raise TypeError("Decimal price and quantity required")
        if not isinstance(trade.side, str) or trade.side.lower() not in ("buy", "sell"):
            raise ValueError("unsupported historical aggressor side")
        if not trade.price.is_finite() or trade.price <= 0:
            raise ValueError('invalid historical trade price')
        if not trade.quantity.is_finite() or trade.quantity < 0:
            raise ValueError('invalid historical trade quantity')
        timestamp = _utc(trade.timestamp)
        if not start <= timestamp < end:
            raise ValueError("historical trade outside requested interval")
        delta = timestamp - epoch
        timestamp_ms = ((delta.days * 86400 + delta.seconds) * 1000
                        + delta.microseconds // 1000)
        records.append(MappingProxyType({
            "timestamp_ms": timestamp_ms,
            "price": trade.price,
            "volume": trade.quantity,
            "side": trade.side.lower(),
        }))
    return tuple(records)
