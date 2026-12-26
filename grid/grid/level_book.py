"""Levels across timeframes merged into zones, and a level's touch seen in the order book.

Confluence. Levels come from four sources, each known only from its
``available`` time on:

* ``historical_levels`` (the HIGH/LOW of closed 1H/4H/1D/1W/1M/1Y periods,
  owned by ``level_pipeline``; read here, never changed);
* confirmed swing highs/lows of 5m/15m/1h/4h/1d bars (``pattern_events``,
  written by ``grid.pattern_events``);
* the POC, VAH and VAL of closed UTC days (``volume_profile_1d``);
* round numbers near the price.

``merge_zones`` clusters them by price (tolerance in bps) into zones scored by
the number of distinct timeframes plus a bonus for POC/VA, swing and round
number membership.

Touch connector. For a touch of a level at ``touch_ts`` it takes the stored
order book snapshots before the touch (``market_events`` ``orderbook_snapshot``,
the live collector's 1 s book with top-50 levels), the minute bars and their
delta around it, and returns the book features known before the touch
(depth by side near the level, walls near it and their lifetime, imbalance,
how depth changed while price came) together with the outcome that followed:
BOUNCE, BREAKOUT, FALSE_BREAKOUT (back across within a few bars) or
RETEST (back to the level after an accepted breakout, holding). The outcome is
a label from later bars; the features are causal (``<= touch_ts``).

History. Bybit's daily order book archives are kept by the archive service
(``grid.orderbook_archive_store.archive_path``: ``<archive_root>/orderbook-history/
SYMBOL/DAY.zip``, 500/200 levels every 100 ms). Where that file is on the
machine running the job, ``archive_book_windows`` replays it once per day and
samples the top of the book around each touch; ``book_source`` says which
source the book came from, None when neither exists (then only bars and delta).
"""
from __future__ import annotations

import io
import json
import math
import zipfile
from datetime import timedelta, timezone

from . import pattern_library as pl

# --- confluence ------------------------------------------------------------

SOURCE_BONUS = {"poc": 1.0, "vah": 0.5, "val": 0.5, "swing": 0.5, "round": 0.5, "htf": 0.0}


def round_levels(price, *, count=2):
    """Round numbers around ``price``: multiples of 10^(digits-2) and half of it."""
    price = float(price)
    if price <= 0:
        return []
    step = 10 ** (math.floor(math.log10(price)) - 1)
    base = math.floor(price / step) * step
    out = []
    for i in range(-count + 1, count + 1):
        out.append({"price": round(base + i * step, 12), "source": "round", "tf": "round"})
        out.append({"price": round(base + (i - 0.5) * step, 12), "source": "round", "tf": "round"})
    return out


def merge_zones(levels, *, tolerance_bps=10.0):
    """Cluster levels (dicts with price, source, tf) into zones.

    A level joins the current zone while it is within ``tolerance_bps`` of the
    zone's mean price. Score = distinct non-round timeframes + source bonuses.
    """
    rows = sorted(((float(x["price"]), x) for x in levels if x.get("price") is not None and float(x["price"]) > 0),
                  key=lambda r: r[0])
    zones, cur = [], []
    for p, x in rows:
        if cur:
            mean = sum(q for q, _ in cur) / len(cur)
            if abs(p - mean) / mean * 10_000 > tolerance_bps:
                zones.append(_zone(cur))
                cur = []
        cur.append((p, x))
    if cur:
        zones.append(_zone(cur))
    return sorted(zones, key=lambda z: -z["score"])


def _zone(items):
    prices = [p for p, _ in items]
    tfs = sorted({x.get("tf") for _, x in items if x.get("source") != "round" and x.get("tf")})
    sources = sorted({x.get("source") for _, x in items})
    score = len(tfs) + sum(SOURCE_BONUS.get(s, 0.0) for s in sources)
    return {"low": min(prices), "high": max(prices), "price": sum(prices) / len(prices),
            "timeframes": tfs, "sources": sources, "levels": len(items), "score": score}


async def levels_known_at(pool, symbol, ts, price, *, band_pct=0.03, swing_days=14):
    """Every level known at ``ts`` within ``band_pct`` of ``price``."""
    lo, hi = price * (1 - band_pct), price * (1 + band_pct)
    out = []
    for r in await pool.fetch("""SELECT timeframe,level_kind,price FROM historical_levels
        WHERE symbol=$1 AND available_ts<=$2 AND price BETWEEN $3 AND $4
          AND (first_cross_ts IS NULL OR first_cross_ts>$2 OR active)""", symbol, ts, lo, hi):
        out.append({"price": float(r["price"]), "source": "htf", "tf": r["timeframe"], "kind": r["level_kind"]})
    for r in await pool.fetch("""SELECT DISTINCT ON (tf,price) tf,pattern,price FROM pattern_events
        WHERE symbol=$1 AND pattern IN ('swing_high','swing_low') AND known_at<=$2
          AND known_at>$2-$5::int*interval '1 day' AND price BETWEEN $3 AND $4""",
                              symbol, ts, lo, hi, int(swing_days)):
        out.append({"price": float(r["price"]), "source": "swing", "tf": r["tf"], "kind": r["pattern"]})
    day = ts.astimezone(timezone.utc).date()
    for r in await pool.fetch("""SELECT day,poc,vah,val FROM volume_profile_1d
        WHERE symbol=$1 AND day<$2 AND NOT stale ORDER BY day DESC LIMIT 5""", symbol, day):
        for k in ("poc", "vah", "val"):
            if r[k] is not None and lo <= float(r[k]) <= hi:
                out.append({"price": float(r[k]), "source": k, "tf": "1d_profile"})
    out += [x for x in round_levels(price) if lo <= x["price"] <= hi]
    return out


async def confluence_zones(pool, symbol, ts, price, *, tolerance_bps=10.0, band_pct=0.03):
    return merge_zones(await levels_known_at(pool, symbol, ts, price, band_pct=band_pct),
                       tolerance_bps=tolerance_bps)


# --- outcome of a touch ------------------------------------------------------

BOUNCE, BREAKOUT, FALSE_BREAKOUT, RETEST, UNDECIDED = "BOUNCE", "BREAKOUT", "FALSE_BREAKOUT", "RETEST", "UNDECIDED"


def classify_touch(level, from_side, bars, *, buffer, bounce_distance, accept_bars=2, false_break_bars=3):
    """Outcome of a touch from the minute bars that follow it (oldest first).

    ``from_side``: +1 price came from above (a support test), -1 from below.
    A close beyond ``level`` by more than ``buffer`` is a cross. Returns
    (outcome, bars_to_decision, direction) where direction is the way price
    went: BOUNCE back to ``from_side``; BREAKOUT through it, held
    ``accept_bars`` closes; FALSE_BREAKOUT crossed and back within
    ``false_break_bars``; RETEST after a BREAKOUT, a bar touched the level
    and closed on the broken side.
    """
    level = float(level)
    crossed_at = accepted_at = None
    accept, away = 0, False
    for i, b in enumerate(bars):
        h, l, c = pl._f(b["high"]), pl._f(b["low"]), pl._f(b["close"])
        side = 1 if c > level + buffer else -1 if c < level - buffer else 0
        if crossed_at is None:
            if side == -from_side:
                crossed_at, accept = i, 1
                if accept >= accept_bars:
                    accepted_at = i
                continue
            if from_side * (c - level) >= bounce_distance:
                return BOUNCE, i + 1, from_side
            continue
        if accepted_at is None:
            if side == from_side:
                return FALSE_BREAKOUT, i + 1, from_side
            accept = accept + 1 if side == -from_side else 0
            if accept >= accept_bars:
                accepted_at = i
            continue
        if -from_side * (c - level) >= bounce_distance:
            away = True
        touched = l - buffer <= level <= h + buffer
        if away and touched and side == -from_side:
            return RETEST, i + 1, -from_side
        if side == from_side:
            # Accepted, then lost: the breakout failed after all.
            return FALSE_BREAKOUT, i + 1, from_side
    if accepted_at is not None:
        return BREAKOUT, accepted_at + 1, -from_side
    return UNDECIDED, len(bars), 0


def book_context(snaps, level, *, band_bps=15.0, wall_k=5.0):
    """Book features before a touch from snapshots (ascending, all <= touch).

    depth on each side within ``band_bps`` of the level (last snapshot and its
    change from the first), walls within the band (from the wall tracker,
    with lifetime and how they ended so far), top-10 imbalance (last, mean).
    """
    if not snaps:
        return None
    level = float(level)
    band = level * band_bps / 10_000
    first, last = snaps[0], snaps[-1]
    b0, a0 = pl.depth_within(first, level, band)
    b1, a1 = pl.depth_within(last, level, band)
    walls = [ep for ep in pl.track_walls(snaps, None, k=wall_k) if abs(ep["price"] - level) <= band]
    imbs = [x for x in (pl.book_imbalance(s) for s in snaps) if x is not None]
    return {
        "snapshots": len(snaps), "from_ms": int(first["ts_ms"]), "to_ms": int(last["ts_ms"]),
        "bid_depth": b1, "ask_depth": a1, "bid_depth_change": b1 - b0, "ask_depth_change": a1 - a0,
        "near_imbalance": (b1 - a1) / (b1 + a1) if b1 + a1 > 0 else None,
        "imbalance_last": imbs[-1] if imbs else None,
        "imbalance_mean": sum(imbs) / len(imbs) if imbs else None,
        "walls": [{"side": w["side"], "price": w["price"], "peak_qty": w["peak_qty"],
                   "lifetime_ms": w["lifetime_ms"], "end": w["end"], "max_ratio": w["max_ratio"]} for w in walls],
        "wall_bid_qty": sum(w["last_qty"] for w in walls if w["side"] == "bid" and w["end"] == "active"),
        "wall_ask_qty": sum(w["last_qty"] for w in walls if w["side"] == "ask" and w["end"] == "active"),
        "walls_gone_before_touch": sum(1 for w in walls if w["end"] == "unknown"),
    }


def level_touch_reaction(level, from_side, touch_ts, bars, snaps, *, window_minutes=5, horizon_minutes=60,
                         buffer_pct=0.0002, bounce_atr=1.0, book_source="market_events.orderbook_snapshot"):
    """The connector, on data already loaded.

    ``bars``: minute bars (dicts with ts, open, high, low, close, delta,
    buy/sell volume), any order, covering [touch - window, touch + horizon].
    ``snaps``: book snapshots, only those <= touch are used.
    The touch minute itself is "before" (its close is when the touch is known).
    """
    bars = sorted(bars, key=lambda b: b["ts"])
    before = [b for b in bars if touch_ts - timedelta(minutes=window_minutes) < b["ts"] <= touch_ts]
    after = [b for b in bars if touch_ts < b["ts"] <= touch_ts + timedelta(minutes=horizon_minutes)]
    hist = [b for b in bars if b["ts"] <= touch_ts]
    a = pl.atr(hist[-15:-1] or hist, 14) or 0.0
    buffer = abs(float(level)) * buffer_pct
    outcome, n, direction = classify_touch(level, from_side, after, buffer=buffer,
                                           bounce_distance=max(bounce_atr * a, 3 * buffer))
    post = after[:window_minutes]
    touch_ms = int(touch_ts.timestamp() * 1000)
    known = [s for s in snaps if int(s["ts_ms"]) <= touch_ms]
    return {
        "outcome": outcome, "direction": direction, "bars_to_outcome": n,
        "decided_at": (after[n - 1]["ts"] + timedelta(minutes=1)).isoformat() if outcome != UNDECIDED and n else None,
        "atr_1m": a,
        "delta_before": sum(pl.bar_delta(b) for b in before),
        "volume_before": sum(pl.bar_volume(b) for b in before),
        "delta_after": sum(pl.bar_delta(b) for b in post),
        "volume_after": sum(pl.bar_volume(b) for b in post),
        "book": book_context(known, level),
        "book_source": book_source if known else None,
    }


def snapshot_from_payload(event_ts, payload):
    """A ``market_events`` orderbook_snapshot payload as a pattern_library snapshot."""
    p = json.loads(payload) if isinstance(payload, str) else (payload or {})
    book = p.get("book") or {}
    return {"ts_ms": int(event_ts.timestamp() * 1000), "bids": book.get("bids") or [], "asks": book.get("asks") or []}


MAX_LINE = 4_000_000


def archive_book_windows(lines, windows, *, sample_ms=1000, depth=50):
    """Snapshots of an archived day inside the given windows.

    ``lines``: the archive's JSON lines (``{"type": "snapshot"|"delta", "ts",
    "data": {"b": [[p, q]...], "a": [...]}}``), in order. ``windows``: list of
    (t0_ms, t1_ms). Returns one list of snapshots (top ``depth`` levels per
    side, at most one per ``sample_ms``, the book as it stood after the
    message) per window. A message never changes snapshots before it.
    """
    bids, asks = {}, {}
    out = [[] for _ in windows]
    last = [None] * len(windows)
    ready = False
    lo = min((w[0] for w in windows), default=0)
    hi = max((w[1] for w in windows), default=-1)
    for line in lines:
        if len(line) > MAX_LINE:
            raise ValueError("order book line too long")
        d = json.loads(line)
        ts, x = int(d["ts"]), d.get("data") or {}
        if d.get("type") == "snapshot":
            bids.clear(); asks.clear(); ready = True
        elif not ready:
            continue
        for book, rows in ((bids, x.get("b") or ()), (asks, x.get("a") or ())):
            for p, q in rows:
                p, q = float(p), float(q)
                if q:
                    book[p] = q
                else:
                    book.pop(p, None)
        if ts > hi:
            break
        if ts < lo:
            continue
        snap = None
        for i, (t0, t1) in enumerate(windows):
            if t0 <= ts <= t1 and (last[i] is None or ts - last[i] >= sample_ms):
                if snap is None:
                    snap = {"ts_ms": ts, "bids": sorted(bids.items(), key=lambda r: -r[0])[:depth],
                            "asks": sorted(asks.items())[:depth]}
                out[i].append(snap)
                last[i] = ts
    return out


def read_archive_windows(path, symbol, windows):
    """``archive_book_windows`` over a retained archive ZIP (read only)."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if len(names) != 1 or f"_{symbol}_ob" not in names[0]:
            raise ValueError(f"unexpected archive content {names[:3]!r}")
        with z.open(names[0]) as f:
            return archive_book_windows(io.TextIOWrapper(io.BufferedReader(f, 1 << 20), encoding="utf-8"), windows)


async def load_book(pool, symbol, t0, t1):
    rows = await pool.fetch("""SELECT event_ts,payload FROM market_events
        WHERE symbol=$1 AND event_type='orderbook_snapshot' AND event_ts>=$2 AND event_ts<=$3
        ORDER BY event_ts""", symbol, t0, t1)
    return [snapshot_from_payload(r["event_ts"], r["payload"]) for r in rows]


async def load_bars(pool, symbol, t0, t1):
    rows = await pool.fetch("""SELECT ts,open,high,low,close,buy_volume,sell_volume,delta,trade_count
        FROM candles_1m WHERE symbol=$1 AND ts>=$2 AND ts<=$3 ORDER BY ts""", symbol, t0, t1)
    return [dict(r) for r in rows]


async def level_book_reaction(pool, symbol, level, from_side, touch_ts, *, window_minutes=5, horizon_minutes=60):
    """Load bars and the stored book around a touch and run the connector."""
    bars = await load_bars(pool, symbol, touch_ts - timedelta(minutes=20),
                           touch_ts + timedelta(minutes=horizon_minutes))
    snaps = await load_book(pool, symbol, touch_ts - timedelta(minutes=window_minutes), touch_ts)
    return level_touch_reaction(level, from_side, touch_ts, bars, snaps,
                                window_minutes=window_minutes, horizon_minutes=horizon_minutes)
