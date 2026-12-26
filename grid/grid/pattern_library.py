"""Candle, cluster (footprint) and order book patterns, and rolling statistics.

Pure functions: they read the bars, footprints and book snapshots they are given
and nothing else (no database, no clock). Every detector looks at the bar or
snapshot it is evaluating and at earlier ones only, so a result for a closed bar
never changes when later data arrives (``tests/test_pattern_library.py``
changes the future and checks the past).

Units. Thresholds are in ATR (the mean true range of the previous ``n`` closed
bars of the same timeframe), in price ticks, or in multiples of a rolling median.
A bar is a mapping with ``ts``, ``open``, ``high``, ``low``, ``close`` and,
when known, ``buy_volume``, ``sell_volume`` (aggressor volumes) and ``delta``.
A footprint is a list of ``{"price", "buy_volume", "sell_volume"}`` for one bar.
A book snapshot is ``{"ts_ms", "bids": [(price, qty)...], "asks": [...]}``.

``direction`` of a pattern: +1 bullish (expect up), -1 bearish, 0 neutral.
Research only: nothing here creates orders or permissions.
"""
from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections import deque
from dataclasses import dataclass, field
from statistics import median

# Raise when any threshold or rule below changes: stored events carry it.
RULES_VERSION = 1


@dataclass(frozen=True)
class Pattern:
    pattern: str
    direction: int
    strength: float
    price: float = 0.0          # anchor price (level of the pattern), 0 when none
    features: dict = field(default_factory=dict)


def _f(x, default=0.0):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def bar_volume(b):
    if b.get("volume") is not None:
        return _f(b.get("volume"))
    return _f(b.get("buy_volume")) + _f(b.get("sell_volume"))


def bar_delta(b):
    if b.get("delta") is not None:
        return _f(b.get("delta"))
    return _f(b.get("buy_volume")) - _f(b.get("sell_volume"))


# --------------------------------------------------------------------------
# Rolling statistics
# --------------------------------------------------------------------------

def window_stats(values):
    """mean, median, population sigma of a sequence (None for an empty one)."""
    xs = [_f(v) for v in values]
    if not xs:
        return {"n": 0, "mean": None, "median": None, "std": None}
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))
    return {"n": len(xs), "mean": m, "median": median(xs), "std": sd}


def zscore(value, history, min_n=10):
    """z of ``value`` against the earlier values only (``value`` not included)."""
    s = window_stats(history)
    if s["n"] < min_n or not s["std"]:
        return None
    return (_f(value) - s["mean"]) / s["std"]


class RollingStats:
    """Causal rolling window: ``update(x)`` scores x against the window *before* it."""

    def __init__(self, window=50, min_n=10):
        self.window = int(window)
        self.min_n = int(min_n)
        self.values = deque(maxlen=self.window)

    def update(self, x):
        s = window_stats(self.values)
        z = (_f(x) - s["mean"]) / s["std"] if s["n"] >= self.min_n and s["std"] else None
        out = {"value": _f(x), "mean": s["mean"], "median": s["median"], "std": s["std"], "z": z}
        self.values.append(_f(x))
        return out


def atr(bars, n=14):
    """Mean true range of the last ``n`` bars of ``bars`` (all closed)."""
    if not bars:
        return None
    trs = []
    for i in range(max(0, len(bars) - n), len(bars)):
        b = bars[i]
        h, l = _f(b["high"]), _f(b["low"])
        if i > 0:
            pc = _f(bars[i - 1]["close"])
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        else:
            trs.append(h - l)
    return sum(trs) / len(trs) if trs else None


def bar_statistics(bars, window=50):
    """Statistics of the last bar against the ``window`` bars before it.

    Volume, delta, delta ratio and mean trade size (volume / trade_count):
    value, mean, median, sigma, z. Uses bars[:-1] as the baseline.
    """
    if not bars:
        return {}
    last, prev = bars[-1], bars[-window - 1:-1]
    out = {}
    series = {
        "volume": bar_volume,
        "delta": bar_delta,
        "delta_ratio": lambda b: bar_delta(b) / bar_volume(b) if bar_volume(b) else 0.0,
        "trade_size": lambda b: bar_volume(b) / _f(b.get("trade_count")) if _f(b.get("trade_count")) else None,
    }
    for name, fn in series.items():
        v = fn(last)
        hist = [x for x in (fn(b) for b in prev) if x is not None]
        s = window_stats(hist)
        out[name] = {"value": v, "mean": s["mean"], "median": s["median"], "std": s["std"],
                     "z": zscore(v, hist) if v is not None else None}
    return out


class SessionVWAP:
    """Volume-weighted average price and sigma bands, reset at each session start.

    ``update(bar, session_key)`` uses the bar's typical price (h+l+c)/3 and
    volume; returns vwap, sigma, the close's distance in sigmas (the
    mean-reversion anchor) and the 1/2-sigma bands.
    """

    def __init__(self):
        self.key = None
        self.v = self.pv = self.pv2 = 0.0

    def update(self, bar, session_key):
        if session_key != self.key:
            self.key, self.v, self.pv, self.pv2 = session_key, 0.0, 0.0, 0.0
        tp = (_f(bar["high"]) + _f(bar["low"]) + _f(bar["close"])) / 3
        vol = bar_volume(bar)
        self.v += vol
        self.pv += tp * vol
        self.pv2 += tp * tp * vol
        if self.v <= 0:
            return {"vwap": None, "sigma": None, "close_sigma": None}
        vwap = self.pv / self.v
        sigma = math.sqrt(max(self.pv2 / self.v - vwap * vwap, 0.0))
        close = _f(bar["close"])
        return {"vwap": vwap, "sigma": sigma,
                "close_sigma": (close - vwap) / sigma if sigma > 0 else None,
                "upper_1": vwap + sigma, "lower_1": vwap - sigma,
                "upper_2": vwap + 2 * sigma, "lower_2": vwap - 2 * sigma}


# --------------------------------------------------------------------------
# Candle patterns. ``bars`` ends with the closed bar being evaluated; ``a`` is
# the ATR of the bars before it.
# --------------------------------------------------------------------------

def _ohlc(b):
    return _f(b["open"]), _f(b["high"]), _f(b["low"]), _f(b["close"])


def pin_bar(bar, a, *, wick_body=2.0, wick_share=0.6, min_range_atr=0.5):
    """Rejection wick: one wick >= ``wick_body`` x body and >= ``wick_share`` of the range."""
    o, h, l, c = _ohlc(bar)
    rng = h - l
    if not a or rng < min_range_atr * a or rng <= 0:
        return None
    body = abs(c - o)
    upper, lower = h - max(o, c), min(o, c) - l
    for wick, direction, price in ((lower, 1, l), (upper, -1, h)):
        if wick >= wick_body * max(body, 1e-12) and wick >= wick_share * rng:
            return Pattern("pin_bar", direction, wick / a, price,
                           {"wick_share": wick / rng, "range_atr": rng / a, "body_share": body / rng})
    return None


def engulfing(prev, bar, a, *, min_body_atr=0.3):
    """The bar's body covers the previous opposite-coloured body."""
    po, _, _, pc = _ohlc(prev)
    o, _, _, c = _ohlc(bar)
    if not a or abs(c - o) < min_body_atr * a or (pc - po) * (c - o) >= 0:
        return None
    if max(o, c) >= max(po, pc) and min(o, c) <= min(po, pc):
        direction = 1 if c > o else -1
        return Pattern("engulfing", direction, abs(c - o) / a, c,
                       {"body_atr": abs(c - o) / a, "prev_body_atr": abs(pc - po) / a})
    return None


def inside_bar(prev, bar, a):
    _, ph, pl, _ = _ohlc(prev)
    _, h, l, _ = _ohlc(bar)
    if h <= ph and l >= pl and (h - l) < (ph - pl):
        return Pattern("inside_bar", 0, (ph - pl) / max(h - l, 1e-12) if a else 0.0, (h + l) / 2,
                       {"mother_high": ph, "mother_low": pl, "range_ratio": (h - l) / max(ph - pl, 1e-12)})
    return None


def outside_bar(prev, bar, a, *, min_range_atr=1.0):
    _, ph, pl, _ = _ohlc(prev)
    o, h, l, c = _ohlc(bar)
    if not a or h - l < min_range_atr * a:
        return None
    if h > ph and l < pl:
        return Pattern("outside_bar", 1 if c > o else -1 if c < o else 0, (h - l) / a, c,
                       {"range_atr": (h - l) / a})
    return None


def three_bar_reversal(b1, b2, b3, a, *, min_close_atr=0.0):
    """b2 makes the extreme of the three; b3 closes beyond b1's opposite extreme."""
    _, h1, l1, _ = _ohlc(b1)
    _, h2, l2, _ = _ohlc(b2)
    o3, h3, l3, c3 = _ohlc(b3)
    if not a:
        return None
    if l2 < l1 and l2 < l3 and c3 > h1 + min_close_atr * a and c3 > o3:
        return Pattern("three_bar_reversal", 1, (c3 - l2) / a, l2, {"extreme": l2, "trigger": h1})
    if h2 > h1 and h2 > h3 and c3 < l1 - min_close_atr * a and c3 < o3:
        return Pattern("three_bar_reversal", -1, (h2 - c3) / a, h2, {"extreme": h2, "trigger": l1})
    return None


def range_expansion(bar, a, *, k=2.0, close_share=0.7):
    """Range >= k x ATR closing in the outer (1 - close_share) part of the bar."""
    o, h, l, c = _ohlc(bar)
    rng = h - l
    if not a or rng < k * a:
        return None
    pos = (c - l) / rng
    if pos >= close_share:
        return Pattern("range_expansion", 1, rng / a, c, {"range_atr": rng / a, "close_position": pos})
    if pos <= 1 - close_share:
        return Pattern("range_expansion", -1, rng / a, c, {"range_atr": rng / a, "close_position": pos})
    return None


def candle_patterns(bars, *, atr_n=14):
    """Every candle pattern of the last bar of ``bars``."""
    if len(bars) < 2:
        return []
    a = atr(bars[:-1], atr_n)
    bar, prev = bars[-1], bars[-2]
    out = [pin_bar(bar, a), engulfing(prev, bar, a), inside_bar(prev, bar, a), outside_bar(prev, bar, a),
           range_expansion(bar, a)]
    if len(bars) >= 3:
        out.append(three_bar_reversal(bars[-3], prev, bar, a))
    return [p for p in out if p is not None]


# --------------------------------------------------------------------------
# Cluster (footprint) patterns
# --------------------------------------------------------------------------

def merge_footprints(footprints):
    """Sum several footprints (e.g. the minutes of a 5-minute bar) by price."""
    acc = {}
    for fp in footprints:
        for x in fp or ():
            p = _f(x["price"])
            b, s = acc.get(p, (0.0, 0.0))
            acc[p] = (b + _f(x.get("buy_volume")), s + _f(x.get("sell_volume")))
    return [{"price": p, "buy_volume": b, "sell_volume": s} for p, (b, s) in sorted(acc.items())]


def tick_of(prices):
    ps = sorted(set(prices))
    diffs = [b - a for a, b in zip(ps, ps[1:]) if b - a > 0]
    return min(diffs) if diffs else None


def _ladder(footprint, tick):
    return {round(_f(x["price"]) / tick): (_f(x.get("buy_volume")), _f(x.get("sell_volume"))) for x in footprint}


def stacked_imbalances(footprint, *, ratio=3.0, min_run=3, min_volume=0.0, tick=None):
    """Diagonal imbalances in a row.

    A buy imbalance at price p: ask-side (buy aggressor) volume at p >= ``ratio``
    x bid-side (sell aggressor) volume at p - tick. A sell imbalance at p:
    sell volume at p >= ``ratio`` x buy volume at p + tick. A price inside the
    bar without trades counts as zero volume; the bar's extreme price, with no
    neighbour beyond it, is not compared. ``min_volume`` keeps thin levels out.
    ``min_run`` consecutive levels of the same side make one pattern.
    """
    if not footprint:
        return []
    tick = tick or tick_of([_f(x["price"]) for x in footprint])
    if not tick:
        return []
    lad = _ladder(footprint, tick)
    keys = sorted(lad)
    lo, hi = keys[0], keys[-1]
    out = []
    for side in (1, -1):
        run = []
        for k in range(lo, hi + 2):
            b, s = lad.get(k, (0.0, 0.0))
            if side == 1:
                own, other = b, lad.get(k - 1, (0.0, 0.0))[1]
            else:
                own, other = s, lad.get(k + 1, (0.0, 0.0))[0]
            # The bar's lowest (highest) price has no bid (ask) neighbour to compare with.
            edge = k - 1 < lo if side == 1 else k + 1 > hi
            hit = k <= hi and not edge and own > min_volume and own >= ratio * other and own > 0
            if hit:
                run.append((k, own / other if other > 0 else float("inf")))
                continue
            if len(run) >= min_run:
                out.append(_stack(side, run, tick))
            run = []
    return out


def _stack(side, run, tick):
    ratios = [r for _, r in run]
    finite = [r for r in ratios if math.isfinite(r)]
    lo, hi = run[0][0] * tick, run[-1][0] * tick
    return Pattern("stacked_imbalance", side, float(len(run)), lo if side == 1 else hi,
                   {"levels": len(run), "low": lo, "high": hi,
                    "max_ratio": max(finite) if finite else None, "one_sided_levels": len(ratios) - len(finite)})


def footprint_poc(footprint):
    if not footprint:
        return None
    return max(footprint, key=lambda x: (_f(x.get("buy_volume")) + _f(x.get("sell_volume")), -_f(x["price"])))["price"]


def absorption(bar, footprint, volume_z, *, zone_share=0.25, min_zone_volume=0.3, min_z=2.0,
               min_reject=0.5):
    """Large volume and delta at an extreme, without continuation.

    The bar's volume is unusual (``volume_z >= min_z`` against earlier bars);
    at least ``min_zone_volume`` of it traded in the outer ``zone_share`` of the
    range at one end, with delta pushing into that end (sellers at the low,
    buyers at the high); yet the bar closed at least ``min_reject`` of the range
    away from it. Sellers absorbed at the low: +1; buyers at the high: -1.
    """
    if volume_z is None or volume_z < min_z or not footprint:
        return None
    o, h, l, c = _ohlc(bar)
    rng = h - l
    total = sum(_f(x.get("buy_volume")) + _f(x.get("sell_volume")) for x in footprint)
    if rng <= 0 or total <= 0:
        return None
    for direction, edge in ((1, l), (-1, h)):
        zone = [x for x in footprint
                if (_f(x["price"]) <= l + zone_share * rng if direction == 1 else _f(x["price"]) >= h - zone_share * rng)]
        zv = sum(_f(x.get("buy_volume")) + _f(x.get("sell_volume")) for x in zone)
        zd = sum(_f(x.get("buy_volume")) - _f(x.get("sell_volume")) for x in zone)
        away = (c - l) / rng if direction == 1 else (h - c) / rng
        pushing = zd < 0 if direction == 1 else zd > 0
        if zv / total >= min_zone_volume and pushing and away >= min_reject:
            return Pattern("absorption", direction, volume_z * zv / total, edge,
                           {"zone_volume_share": zv / total, "zone_delta": zd, "volume_z": volume_z,
                            "close_away_share": away})
    return None


def auction_extremes(bar, footprint, *, thin_share=0.2):
    """Unfinished auction / exhaustion at the bar's high and low.

    Unfinished: both buyers and sellers traded at the extreme price (the
    auction did not end with one side alone); such an extreme tends to be
    revisited (high: +1, low: -1). Exhaustion: the extreme printed only one
    side with volume <= ``thin_share`` x the mean per-price volume of the bar
    (the move ran out of participants; high: -1, low: +1).
    """
    if not footprint:
        return []
    by = {}
    for x in footprint:
        by[_f(x["price"])] = (_f(x.get("buy_volume")), _f(x.get("sell_volume")))
    prices = sorted(by)
    mean = sum(b + s for b, s in by.values()) / len(by)
    out = []
    for name, p, revisit in (("high", prices[-1], 1), ("low", prices[0], -1)):
        b, s = by[p]
        if b > 0 and s > 0:
            out.append(Pattern("unfinished_auction_" + name, revisit, min(b, s) / max(b, s), p,
                               {"buy_volume": b, "sell_volume": s}))
        elif (b + s) <= thin_share * mean and len(prices) >= 3:
            out.append(Pattern("exhaustion_" + name, -revisit, 1 - (b + s) / mean if mean else 0.0, p,
                               {"volume": b + s, "mean_level_volume": mean}))
    return out


def delta_divergence(bars, *, lookback=10):
    """The last bar makes a new ``lookback`` high (low) while CVD does not.

    CVD is the running sum of bar delta over the window. Bearish: price high
    above every earlier high in the window and CVD below its earlier maximum,
    with a negative bar delta. Bullish mirrors it.
    """
    if len(bars) < lookback + 1:
        return None
    win = bars[-lookback - 1:]
    cvd, run = [], 0.0
    for b in win:
        run += bar_delta(b)
        cvd.append(run)
    last = win[-1]
    _, h, l, _ = _ohlc(last)
    prev_h = max(_f(b["high"]) for b in win[:-1])
    prev_l = min(_f(b["low"]) for b in win[:-1])
    d = bar_delta(last)
    if h > prev_h and cvd[-1] < max(cvd[:-1]) and d < 0:
        return Pattern("delta_divergence", -1, (max(cvd[:-1]) - cvd[-1]) / max(abs(max(cvd[:-1])), 1e-12), h,
                       {"cvd": cvd[-1], "cvd_peak": max(cvd[:-1]), "bar_delta": d})
    if l < prev_l and cvd[-1] > min(cvd[:-1]) and d > 0:
        return Pattern("delta_divergence", 1, (cvd[-1] - min(cvd[:-1])) / max(abs(min(cvd[:-1])), 1e-12), l,
                       {"cvd": cvd[-1], "cvd_trough": min(cvd[:-1]), "bar_delta": d})
    return None


def poc_at_extreme(bar, footprint, *, share=0.2):
    """The bar's POC in its outer ``share`` of the range: at the low +1, at the high -1."""
    poc = footprint_poc(footprint)
    if poc is None:
        return None
    _, h, l, _ = _ohlc(bar)
    rng = h - l
    if rng <= 0:
        return None
    pos = (_f(poc) - l) / rng
    if pos <= share:
        return Pattern("poc_at_extreme", 1, 1 - pos, _f(poc), {"poc_position": pos})
    if pos >= 1 - share:
        return Pattern("poc_at_extreme", -1, pos, _f(poc), {"poc_position": pos})
    return None


def poc_migration(pocs, *, bars=3):
    """``bars`` POCs in a row, each strictly above (below) the one before."""
    xs = [_f(p) for p in pocs if p is not None][-bars:]
    if len(xs) < bars:
        return None
    up = all(b > a for a, b in zip(xs, xs[1:]))
    down = all(b < a for a, b in zip(xs, xs[1:]))
    if up or down:
        return Pattern("poc_migration", 1 if up else -1, abs(xs[-1] - xs[0]), xs[-1], {"pocs": xs})
    return None


def volume_nodes(profile, *, smooth=2, hvn=1.5, lvn=0.5):
    """High- and low-volume nodes of a session profile.

    The profile (price -> volume) is smoothed by a centred moving average of
    ``2*smooth+1`` levels; an HVN is a local maximum >= ``hvn`` x the mean, an
    LVN a local minimum <= ``lvn`` x the mean lying between two HVNs.
    """
    if not profile:
        return []
    rows = sorted((_f(x["price"]), _f(x.get("buy_volume")) + _f(x.get("sell_volume"))) for x in profile)
    if len(rows) < 2 * smooth + 3:
        return []
    vols = [v for _, v in rows]
    sm = []
    for i in range(len(vols)):
        w = vols[max(0, i - smooth): i + smooth + 1]
        sm.append(sum(w) / len(w))
    mean = sum(sm) / len(sm)
    if mean <= 0:
        return []
    out = []
    peaks = [i for i in range(1, len(sm) - 1) if sm[i] >= sm[i - 1] and sm[i] > sm[i + 1] and sm[i] >= hvn * mean]
    for i in peaks:
        out.append(Pattern("hvn", 0, sm[i] / mean, rows[i][0], {"volume_ratio": sm[i] / mean}))
    for a, b in zip(peaks, peaks[1:]):
        j = min(range(a + 1, b), key=lambda k: sm[k], default=None)
        if j is not None and sm[j] <= lvn * mean:
            out.append(Pattern("lvn", 0, mean / max(sm[j], 1e-12), rows[j][0], {"volume_ratio": sm[j] / mean}))
    return out


def footprint_patterns(bars, footprint, *, volume_z=None):
    """Every footprint pattern of the last bar (``footprint`` belongs to it)."""
    if not footprint:
        return []
    bar = bars[-1]
    out = list(stacked_imbalances(footprint))
    out += auction_extremes(bar, footprint)
    for p in (absorption(bar, footprint, volume_z), poc_at_extreme(bar, footprint)):
        if p is not None:
            out.append(p)
    return out


# --------------------------------------------------------------------------
# Order book patterns
# --------------------------------------------------------------------------

def _side(snap, side):
    rows = snap.get("bids" if side == "bid" else "asks") or []
    rows = [(_f(p), _f(q)) for p, q in rows]
    return sorted(rows, key=lambda x: -x[0]) if side == "bid" else sorted(rows)


def find_walls(snap, *, k=5.0, neighbours=10, min_neighbours=4):
    """Levels whose size is >= ``k`` x the median size of the ``neighbours``
    levels on each side of them (same book side, the level itself excluded)."""
    out = []
    for side in ("bid", "ask"):
        rows = _side(snap, side)
        for i, (p, q) in enumerate(rows):
            around = [x[1] for x in rows[max(0, i - neighbours): i] + rows[i + 1: i + 1 + neighbours]]
            if len(around) < min_neighbours:
                continue
            med = median(around)
            if med > 0 and q >= k * med:
                out.append({"side": side, "price": p, "qty": q, "ratio": q / med, "rank": i})
    return out


def book_imbalance(snap, *, levels=10):
    b = sum(q for _, q in _side(snap, "bid")[:levels])
    a = sum(q for _, q in _side(snap, "ask")[:levels])
    return (b - a) / (b + a) if b + a > 0 else None


def mid_price(snap):
    bids, asks = _side(snap, "bid"), _side(snap, "ask")
    if not bids or not asks:
        return None
    return (bids[0][0] + asks[0][0]) / 2


def depth_within(snap, centre, band):
    """(bid depth, ask depth) at prices within ``band`` of ``centre``."""
    b = sum(q for p, q in _side(snap, "bid") if abs(p - centre) <= band)
    a = sum(q for p, q in _side(snap, "ask") if abs(p - centre) <= band)
    return b, a


class FootprintTape:
    """Traded volume by price from per-minute footprints, for wall matching.

    ``minutes``: {minute_start_ms: footprint}. ``traded(price, t0, t1, tol)``
    sums the volume at ``price`` (+-tol) of the minutes that overlap
    [t0, t1]. Minute resolution: a caller deciding at ``t1`` must only have
    passed minutes that closed by then (``PatternEngine`` emits book patterns
    of a minute after it closed).
    """

    def __init__(self, minutes):
        self.starts = sorted(minutes)
        self.minutes = minutes

    def traded(self, price, t0, t1, tol=0.0):
        i = bisect_right(self.starts, t0) - 1
        i = max(i, 0)
        j = bisect_left(self.starts, t1 + 1)
        vol = 0.0
        for s in self.starts[i:j]:
            if s + 60_000 <= t0:
                continue
            for x in self.minutes[s] or ():
                if abs(_f(x["price"]) - price) <= tol + 1e-12:
                    vol += _f(x.get("buy_volume")) + _f(x.get("sell_volume"))
        return vol


def track_walls(snaps, tape=None, *, k=5.0, neighbours=10, eaten_share=0.5, pulled_share=0.2,
                refill_share=0.8, tol=0.0, min_life_ms=0, include_active=True):
    """Wall episodes through a sequence of snapshots (ascending ``ts_ms``).

    A wall is a level that ``find_walls`` marks. Its episode ends when a later
    snapshot no longer marks it. The end is classified by the volume traded at
    its price from its last sighting to the snapshot where it was gone
    (``tape``): >= ``eaten_share`` x its last size -> ``eaten``; <=
    ``pulled_share`` x -> ``pulled`` (it left without being hit: spoof);
    in between -> ``partial``. Without a tape the end is ``unknown``.
    Iceberg/refill: the visible size fell and came back to >= ``refill_share``
    of the size before the fall at least once, and the volume traded at the
    price during the episode exceeds the wall's peak visible size.
    A wall that stops being >= k x its neighbours but still stands at >= half
    its last size is the same order and is followed further.
    Episodes still present in the last snapshot have ``end='active'``
    (left out with ``include_active=False``: a later window will end them).
    """
    open_, done = {}, []
    for snap in snaps:
        t = int(snap["ts_ms"])
        now = {(w["side"], w["price"]): w for w in find_walls(snap, k=k, neighbours=neighbours)}
        sizes = {"bid": dict(_side(snap, "bid")), "ask": dict(_side(snap, "ask"))}
        for key, ep in list(open_.items()):
            w = now.get(key)
            q = w["qty"] if w is not None else sizes[ep["side"]].get(ep["price"], 0.0)
            # Still a wall, or still standing at >= half its size while the
            # levels around it grew: the same order, followed further.
            if w is not None or q >= 0.5 * ep["last_qty"]:
                if q < ep["last_qty"]:
                    ep["drop_from"] = max(ep.get("drop_from") or 0.0, ep["last_qty"])
                elif q > ep["last_qty"] and ep.get("drop_from") and q >= refill_share * ep["drop_from"]:
                    ep["refills"] += 1
                    ep["drop_from"] = None
                ep["last_qty"], ep["peak_qty"], ep["last_ms"] = q, max(ep["peak_qty"], q), t
                if w is not None:
                    ep["max_ratio"] = max(ep["max_ratio"], w["ratio"])
                continue
            ep["gone_ms"] = t
            ep["lifetime_ms"] = ep["last_ms"] - ep["first_ms"]
            if tape is not None:
                at_end = tape.traded(ep["price"], ep["last_ms"], t, tol)
                ep["traded_at_end"] = at_end
                ep["traded_total"] = tape.traded(ep["price"], ep["first_ms"], t, tol)
                share = at_end / ep["last_qty"] if ep["last_qty"] > 0 else 0.0
                ep["end"] = "eaten" if share >= eaten_share else "pulled" if share <= pulled_share else "partial"
                ep["iceberg"] = ep["refills"] > 0 and ep["traded_total"] > ep["peak_qty"]
            else:
                ep["end"] = "unknown"
                ep["iceberg"] = False
            del open_[key]
            if ep["lifetime_ms"] >= min_life_ms:
                done.append(ep)
        for key, w in now.items():
            if key not in open_:
                open_[key] = {"side": w["side"], "price": w["price"], "first_ms": t, "last_ms": t,
                              "last_qty": w["qty"], "peak_qty": w["qty"], "drop_from": None,
                              "refills": 0, "max_ratio": w["ratio"]}
    for ep in open_.values() if include_active else ():
        ep["end"] = "active"
        ep["lifetime_ms"] = ep["last_ms"] - ep["first_ms"]
        if tape is not None:
            ep["traded_total"] = tape.traded(ep["price"], ep["first_ms"], ep["last_ms"], tol)
            ep["iceberg"] = ep["refills"] > 0 and ep["traded_total"] > ep["peak_qty"]
        else:
            ep["iceberg"] = False
        done.append(ep)
    return done


def liquidity_withdrawal(snaps, *, band_bps=20.0, drop=0.5, window_ms=5000):
    """Depth within ``band_bps`` of mid falls by >= ``drop`` against the
    maximum of the previous ``window_ms``. One event per side and episode."""
    hist = deque()
    out, active = [], {"bid": False, "ask": False}
    for snap in snaps:
        t = int(snap["ts_ms"])
        mid = mid_price(snap)
        if mid is None:
            continue
        b, a = depth_within(snap, mid, mid * band_bps / 10_000)
        while hist and hist[0][0] < t - window_ms:
            hist.popleft()
        if hist:
            for side, now_d, idx in (("bid", b, 1), ("ask", a, 2)):
                peak = max(h[idx] for h in hist)
                fell = peak > 0 and now_d <= (1 - drop) * peak
                if fell and not active[side]:
                    out.append({"ts_ms": t, "side": side, "depth": now_d, "peak_depth": peak,
                                "drop": 1 - now_d / peak, "mid": mid})
                active[side] = fell
        hist.append((t, b, a))
    return out


def book_patterns(snaps, tape=None, *, include_active=True, **kw):
    """Book patterns of a sequence of snapshots: Pattern list with ``features.ts_ms``.

    wall (episode that ended or is active; ``end`` says how), pulled_wall,
    eaten_wall, iceberg, liquidity_withdrawal, and book_imbalance (the mean
    top-10 imbalance of the sequence when |mean| >= 0.3).
    """
    out = []
    for ep in track_walls(snaps, tape, include_active=include_active, **{k: v for k, v in kw.items() if k in (
            "k", "neighbours", "eaten_share", "pulled_share", "refill_share", "tol", "min_life_ms")}):
        sign = 1 if ep["side"] == "bid" else -1
        feats = {k: v for k, v in ep.items() if k != "drop_from"}
        feats["ts_ms"] = ep.get("gone_ms", ep["last_ms"])
        out.append(Pattern("wall", sign, ep["max_ratio"], ep["price"], feats))
        if ep["end"] == "pulled":
            # A pulled bid was fake support: bearish; a pulled ask bullish.
            out.append(Pattern("pulled_wall", -sign, ep["last_qty"], ep["price"], feats))
        elif ep["end"] == "eaten":
            # An eaten bid broke support: bearish; an eaten ask bullish.
            out.append(Pattern("eaten_wall", -sign, ep["traded_at_end"], ep["price"], feats))
        if ep["iceberg"]:
            out.append(Pattern("iceberg", sign, ep["traded_total"] / max(ep["peak_qty"], 1e-12), ep["price"], feats))
    for w in liquidity_withdrawal(snaps, **{k: v for k, v in kw.items() if k in ("band_bps", "drop", "window_ms")}):
        out.append(Pattern("liquidity_withdrawal", 1 if w["side"] == "ask" else -1, w["drop"], w["mid"], w))
    imbs = [x for x in (book_imbalance(s) for s in snaps) if x is not None]
    if imbs:
        m = sum(imbs) / len(imbs)
        if abs(m) >= 0.3:
            out.append(Pattern("book_imbalance", 1 if m > 0 else -1, abs(m), mid_price(snaps[-1]) or 0.0,
                               {"mean_imbalance": m, "snapshots": len(imbs), "ts_ms": int(snaps[-1]["ts_ms"])}))
    return out
