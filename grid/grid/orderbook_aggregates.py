"""Per-minute order book aggregates computed from stored book snapshots.

Input: the ``orderbook_snapshot`` payloads one minute of ``market_events`` holds
(``microstructure.MicrostructureCollector``: ``analyze_book`` top 50 levels per
side, walls enriched by ``WallTracker``), as ``(ts_us, payload)`` in time order.
Output: one row per minute for ``orderbook_minute_1m``. Pure functions, no I/O.

Definitions (all depths in base-asset quantity, as the book reports them):

- depth: sum of the stored levels of one side (``bid_depth``/``ask_depth`` of
  the payload when present, otherwise summed from ``book``);
- open/close: first/last snapshot of the minute; max/avg over its snapshots;
- imbalance at d (0.1 %, 0.5 %, 1 %): ``(B-A)/(B+A)`` where B is the bid
  quantity priced at or above ``mid*(1-d)`` and A the ask quantity at or below
  ``mid*(1+d)``; None when the book is one-sided or empty within d;
- depth buckets: levels grouped into price buckets of ``bucket_ticks`` ticks;
  per bucket open/close/max/avg quantity (a missing bucket counts as 0 in the
  average). The tick is inferred from the books of the block (smallest gap
  between adjacent stored prices) and the bucket width is stored with the row;
- walls: every wall (``payload["walls"]``) seen in the minute with its largest
  quantity, ``lifetime_ms`` and outcome: ``alive`` when it is in the last
  snapshot of the minute; otherwise ``eaten`` when, in the first snapshot without
  it, the touch on its side had reached its price (bid wall: best bid <= price;
  ask wall: best ask >= price), else ``pulled``. The trade tape is not matched
  here (``WallTracker`` makes the same disclaimer), so ``eaten`` means "price
  reached the wall when it vanished", not a proven execution.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_FLOOR

IMBALANCE_DEPTHS = ((0.001, "01"), (0.005, "05"), (0.01, "10"))
TOP_LEVELS = 20
MINUTE_US = 60_000_000


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _side(book, name):
    out = []
    for level in (book or {}).get(name) or ():
        if isinstance(level, (list, tuple)) and len(level) == 2:
            p, q = _num(level[0]), _num(level[1])
            if p is not None and q is not None and p > 0 and q >= 0:
                out.append((p, q))
    return out


def _sig(x):
    return float(f"{x:.10g}")


def infer_tick(payloads):
    """Smallest positive gap between adjacent stored prices, rounded to 10 digits."""
    best = None
    for payload in payloads:
        book = payload.get("book") if isinstance(payload, dict) else None
        for name in ("bids", "asks"):
            prices = sorted({p for p, _ in _side(book, name)})
            for a, b in zip(prices, prices[1:]):
                gap = _sig(b - a)
                if gap > 0 and (best is None or gap < best):
                    best = gap
    return best


def bucket_price(price, size):
    d = Decimal(repr(size))
    return float((Decimal(repr(price)) / d).to_integral_value(rounding=ROUND_FLOOR) * d)


def _imbalance(bids, asks, depth):
    if not bids or not asks:
        return None
    mid = (bids[0][0] + asks[0][0]) / 2.0
    b = sum(q for p, q in bids if p >= mid * (1 - depth))
    a = sum(q for p, q in asks if p <= mid * (1 + depth))
    return (b - a) / (b + a) if (a + b) > 0 else None


def _avg(values):
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def _stats(values):
    """open, close, max, avg over the minute (None entries are skipped)."""
    vals = [v for v in values if v is not None]
    if not vals:
        return None, None, None, None
    return vals[0], vals[-1], max(vals), sum(vals) / len(vals)


def minute_aggregates(snapshots, *, bucket_ticks=10, tick=None):
    """``snapshots``: ``[(ts_us, payload)]`` sorted by time. Returns rows by minute."""
    if type(bucket_ticks) is not int or bucket_ticks < 1:
        raise ValueError("bucket_ticks must be a positive integer")
    snapshots = [(int(t), p) for t, p in snapshots if isinstance(p, dict)]
    if tick is None:
        tick = infer_tick(p for _, p in snapshots)
    size = _sig(tick * bucket_ticks) if tick else None
    minutes = {}
    for ts_us, payload in snapshots:
        minutes.setdefault(ts_us - ts_us % MINUTE_US, []).append((ts_us, payload))
    return [_minute(start, rows, size) for start, rows in sorted(minutes.items())]


def _minute(start_us, rows, size):
    parsed = []
    for ts_us, payload in rows:
        book = payload.get("book") if isinstance(payload.get("book"), dict) else {}
        bids = sorted(_side(book, "bids"), key=lambda x: -x[0])
        asks = sorted(_side(book, "asks"), key=lambda x: x[0])
        bid_depth = _num(payload.get("bid_depth"))
        ask_depth = _num(payload.get("ask_depth"))
        if bid_depth is None and bids:
            bid_depth = sum(q for _, q in bids)
        if ask_depth is None and asks:
            ask_depth = sum(q for _, q in asks)
        best_bid = bids[0][0] if bids else _num(payload.get("best_bid"))
        best_ask = asks[0][0] if asks else _num(payload.get("best_ask"))
        spread = _num(payload.get("spread"))
        if spread is None and best_bid is not None and best_ask is not None:
            spread = best_ask - best_bid
        parsed.append({"ts": ts_us, "bids": bids, "asks": asks, "bid_depth": bid_depth,
                       "ask_depth": ask_depth, "best_bid": best_bid, "best_ask": best_ask,
                       "spread": spread, "walls": payload.get("walls") or []})
    last = parsed[-1]
    row = {"ts_us": start_us, "snapshots": len(parsed), "bucket_size": size,
           "best_bid_close": last["best_bid"], "best_ask_close": last["best_ask"]}
    spreads = [p["spread"] for p in parsed if p["spread"] is not None]
    row["spread_avg"] = _avg(spreads)
    row["spread_max"] = max(spreads) if spreads else None
    row["spread_close"] = last["spread"]
    for side in ("bid", "ask"):
        o, c, mx, avg = _stats([p[f"{side}_depth"] for p in parsed])
        row.update({f"{side}_depth_open": o, f"{side}_depth_close": c,
                    f"{side}_depth_max": mx, f"{side}_depth_avg": avg})
    for depth, suffix in IMBALANCE_DEPTHS:
        values = [_imbalance(p["bids"], p["asks"], depth) for p in parsed]
        row[f"imb_{suffix}_avg"] = _avg(values)
        row[f"imb_{suffix}_close"] = values[-1]
    row["depth_buckets"] = _buckets(parsed, size)
    row["top_levels"] = {"bids": [list(x) for x in last["bids"][:TOP_LEVELS]],
                         "asks": [list(x) for x in last["asks"][:TOP_LEVELS]]}
    row["walls"] = _walls(parsed)
    return row


def _buckets(parsed, size):
    if not size:
        return {"size": None, "bids": [], "asks": []}
    out = {"size": size}
    n = len(parsed)
    for side in ("bids", "asks"):
        series = {}
        for i, p in enumerate(parsed):
            per = {}
            for price, qty in p[side]:
                b = bucket_price(price, size)
                per[b] = per.get(b, 0.0) + qty
            for b, qty in per.items():
                series.setdefault(b, [0.0] * n)[i] = qty
        rows = []
        for b in sorted(series, reverse=(side == "bids")):
            vals = series[b]
            rows.append([b, vals[0], vals[-1], max(vals), sum(vals) / n])
        out[side] = rows
    return out


def _walls(parsed):
    seen = {}
    for i, p in enumerate(parsed):
        present = set()
        for wall in p["walls"]:
            if not isinstance(wall, dict):
                continue
            side, price, qty = wall.get("side"), _num(wall.get("price")), _num(wall.get("qty"))
            if side not in ("bid", "ask") or price is None or qty is None:
                continue
            key = (side, price)
            present.add(key)
            item = seen.setdefault(key, {"side": side, "price": price, "first_seen_us": p["ts"],
                                         "max_qty": qty, "lifetime_ms": 0, "outcome": None})
            item["max_qty"] = max(item["max_qty"], qty)
            life = _num(wall.get("lifetime_ms"))
            if life is not None:
                item["lifetime_ms"] = max(item["lifetime_ms"], int(life))
            item["last_seen_us"] = p["ts"]
            item["outcome"] = None  # visible again: a vanish before does not count
        for key, item in seen.items():
            if key in present or item["outcome"] is not None:
                continue
            side, price = key
            if side == "bid":
                eaten = p["best_bid"] is not None and p["best_bid"] <= price
            else:
                eaten = p["best_ask"] is not None and p["best_ask"] >= price
            item["outcome"] = "eaten" if eaten else "pulled"
    out = []
    for item in seen.values():
        item = dict(item)
        if item["outcome"] is None:
            item["outcome"] = "alive"
        out.append(item)
    out.sort(key=lambda w: (w["side"], -w["price"] if w["side"] == "bid" else w["price"]))
    return out
