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
    if type_name == T.BOOK_FEATURES:
        out = []
        for i, c in enumerate(closes[1:]):
            row = {f: None for f in T.BOOK_FEATURE_FIELDS}
            row.update(mid=c, spread_bps=0.0 if flat else 0.5 + rng.random(), reach_bps=600.0, resolved=1.0)
            for b in T.BOOK_BANDS_BPS:
                row[f"bid_{b}"] = 1e5 * b if flat else 1e5 * b * (0.5 + rng.random())
                row[f"ask_{b}"] = 1e5 * b if flat else 1e5 * b * (0.5 + rng.random())
            for side in ("bid", "ask"):
                if flat or rng.random() < 0.75:
                    bps = 10.0 if flat else 1 + rng.random() * 40
                    row.update({f"wall_{side}_bps": bps, f"wall_{side}_usd": 1e6 if flat else 1e6 * (1 + rng.random()),
                                f"wall_{side}_age_s": 60.0 if flat else 60.0 * rng.randint(0, 30),
                                f"wall_{side}_left": 1.0 if flat else 0.3 + 0.7 * rng.random()})
                if flat or rng.random() < 0.8:
                    d = (10.0 if flat else 1 + rng.random() * 40) / 1e4
                    row[f"wall_{side}_prev_price"] = c * (1 - d if side == "bid" else 1 + d)
                    row[f"wall_{side}_prev_left"] = 1.0 if flat else rng.random() * 1.2
            out.append(row)
        return out
    if type_name == T.LEVEL_SET:
        out = []
        for c in closes[1:]:
            base = 100.0 if flat else c
            lv = tuple(sorted([(base * (1 + k * 0.0015 + (0 if flat else rng.gauss(0, 0.0004))), kind)
                              for k, kind in ((-3, "swing_low"), (-1, "val"), (0, "poc"), (1, "vah"),
                                              (2, "swing_high"), (4, "day_high"))]
                       + [(base * 0.7, "day_low"), (base * 1.3, "stored:far")]))
            out.append({"levels": lv, "poc": base, "vah": base * 1.0015, "val": base * 0.9985})
        return out
    if type_name == T.FOOTPRINT_SERIES:
        out = []
        for a, b in zip(closes, closes[1:]):
            lo, hi = min(a, b) * 0.999, max(a, b) * 1.001
            bins = 1 if flat else rng.randint(2, 8)
            out.append(tuple((lo + (hi - lo) * k / max(1, bins - 1), 1.0 if flat else rng.random() * 3,
                              1.0 if flat else rng.random() * 3) for k in range(bins)))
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
