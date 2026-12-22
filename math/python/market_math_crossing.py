"""Never confuse a price jump across a data gap with a verified level crossing."""
from __future__ import annotations
from dataclasses import dataclass
from decimal import Decimal
from market_math import _positive_finite_decimal

@dataclass(frozen=True)
class CrossingObservation:
    previous: Decimal
    current: Decimal
    contiguous: bool
    source: str

def crossed_prices(observation: CrossingObservation, level: Decimal) -> bool:
    if not observation.contiguous:
        return False
    if observation.source != "exchange_execution":
        return False
    # Geometric observation only: the source label is not authentication.
    # Reuse the canonical Math positive finite Decimal domain. Invalid inputs
    # cannot count as a crossing, regardless of the Decimal trap settings.
    try:
        previous = _positive_finite_decimal(observation.previous)
        current = _positive_finite_decimal(observation.current)
        level = _positive_finite_decimal(level)
    except ValueError:
        return False
    return min(previous,current) <= level <= max(previous,current)
