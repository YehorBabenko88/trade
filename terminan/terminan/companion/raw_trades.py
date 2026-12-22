"""Exchange executions as delivered by Grid's live feed. Never manufacture missing ticks."""
from __future__ import annotations
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class RawExecution:
    symbol: str
    execution_id: str
    timestamp_ms: int
    price: Decimal
    quantity: Decimal
    taker_side: str
