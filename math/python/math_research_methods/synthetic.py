"""Deterministic synthetic inputs for the qualification gate."""
from __future__ import annotations

import math
import random

from . import typesys as T


def _walk(rng, n, start=100.0, vol=0.002, shift_at=None):
    p = start
    out = []
    for i in range(n):
        drift = 0.0005 if shift_at is not None and i >= shift_at else 0.0
        p *= math.exp(rng.gauss(drift, vol) + 0.0008 * math.sin(i / 5))
        out.append(p)
    return out


def series(type_name, unit, n, seed=0, kind="normal"):
    """One synthetic series of ``type_name``/``unit``. ``kind`` is normal,
    flat (constant), or noise (an independent draw used to overwrite futures)."""
    rng = random.Random(f"{type_name}/{unit}/{n}/{seed}/{kind}")
    flat = kind == "flat"
    closes = [100.0] * (n + 1) if flat else _walk(rng, n + 1, shift_at=(n + 1) // 2)
    if type_name == T.PRICE_SERIES:
        return closes[1:]
    if type_name == T.RETURN_SERIES:
        return [(math.log(b) - math.log(a)) * 1e4 for a, b in zip(closes, closes[1:])]
    if type_name == T.VOLUME_SERIES:
        return [0.0 if flat else 1 + rng.random() * 10 for _ in range(n)]
    if type_name == T.OHLC_SERIES:
        out = []
        for a, b in zip(closes, closes[1:]):
            spread = 0.0 if flat else abs(rng.gauss(0, 0.001))
            out.append((a, max(a, b) * (1 + spread), min(a, b) * (1 - spread), b))
        return out
    if type_name == T.TRADE_TAPE:
        return [(0.0, 0.0, 0) if flat else (rng.random() * 5, rng.random() * 5, rng.randint(1, 50))
                for _ in range(n)]
    if type_name == T.BOOK_SNAPSHOT_SERIES:
        out = []
        for c in closes[1:]:
            half = 0.0 if flat else c * 0.0001 * (1 + rng.random())
            out.append({"bid": c - half, "ask": c + half,
                        "bid_size": 1.0 if flat else rng.random() * 10 + 0.1,
                        "ask_size": 1.0 if flat else rng.random() * 10 + 0.1})
        return out
    if type_name == T.MULTI_SERIES:
        peer = [100.0] * n if flat else [p * math.exp(rng.gauss(0, 0.001)) * 0.5 for p in closes[1:]]
        return list(zip(closes[1:], peer))
    if type_name == T.DERIVATIVES_SERIES:
        out, oi, fr, ls = [], 1e6, 1e-4, 1.0
        for i in range(n):
            if not flat:
                oi *= math.exp(rng.gauss(0, 0.004))
                fr = 0.9 * fr + rng.gauss(0, 5e-5) if i % 8 == 0 else fr
                ls *= math.exp(rng.gauss(0, 0.01))
            out.append({"funding_rate": fr, "open_interest": oi, "long_short_ratio": ls,
                        "premium_index": 0.0 if flat else rng.gauss(0, 2e-4)})
        return out
    if type_name == T.REGIME_LABEL:
        labels = ("calm_down", "calm_up", "volatile_down", "volatile_up")
        return [labels[0] if flat else labels[(i // 7 + rng.randint(0, 1)) % 4] for i in range(n)]
    # Derived numeric features: AR(1) noise mapped into the unit's natural range.
    x, out = 0.0, []
    for _ in range(n):
        x = 0.0 if flat else 0.6 * x + rng.gauss(0, 1)
        if unit == "probability":
            out.append(1 / (1 + math.exp(-x)))
        elif unit in ("bars", "volume", "price"):
            out.append(abs(x) * 5 + 1)
        elif unit == "log_price":
            out.append(x * 0.001)
        elif unit == "bps":
            out.append(x * 10)
        else:
            out.append(x)
    return out


def port_inputs(spec, n, seed=0, kind="normal"):
    """Synthetic inputs for every port of ``spec`` (first type, first unit)."""
    out = []
    for j, port in enumerate(spec.inputs):
        type_name = port.types[0]
        unit = T.SOURCE_UNITS.get(type_name)
        if unit is None or unit not in port.units:
            unit = sorted(port.units)[0]
        out.append(series(type_name, unit, n, seed=seed * 31 + j, kind=kind))
    return out
