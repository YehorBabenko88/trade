"""Price levels known at each bar close (the ``LevelSet`` source) and the
per-bar ``FootprintSeries``.

Levels come from the bars themselves, so every history has them, plus
optional stored levels (Grid ``historical_levels``):

* swing pivots: bar ``j`` is a swing high (low) when its high (low) is the
  extreme of bars ``j - k .. j + k``; it becomes known at the close of
  ``j + k`` (never earlier) and stays a level for ``lookback`` bars;
* the previous UTC day's high, low and close, known from the first bar of
  the next day on;
* a rolling volume profile over the last ``profile_bars`` bars (each bar's
  volume spread evenly over its high-low range, ``bins`` equal bins): POC
  and the 70 % value area (VAH/VAL), recomputed every ``refresh`` bars from
  bars up to that close and kept until the next refresh;
* stored rows ``{"t": available ms, "price", "kind", "until": ms|None}``: a
  level is present at a bar when ``t`` < close and (``until`` is None or
  ``until`` >= close).

Value per bar: ``{"levels": ((price, kind), ...) sorted by price, "poc",
"vah", "val"}`` with at most ``max_levels`` levels nearest the close; None
before any level exists.

Footprint: rows ``{"t": minute ms, "price", "buy", "sell"}`` (Grid
``footprint_1m`` or :func:`footprint_rows_from_trades`) summed into bars; a
bar's value is ``((price, buy, sell), ...)`` sorted by price. A minute row
belongs to the bar that contains its minute; it is complete at the bar close.
"""
from __future__ import annotations

import bisect
import math

DAY_MS = 86_400_000
MAX_LEVEL_ROWS = 50_000
MAX_FOOTPRINT_ROWS = 2_000_000


def _profile(h, l, v, lo, hi, bins, value_area):
    top, bot = max(h[lo:hi + 1]), min(l[lo:hi + 1])
    if not top > bot:
        return None
    width = (top - bot) / bins
    hist = [0.0] * bins
    for j in range(lo, hi + 1):
        if not v[j] > 0:
            continue
        a = min(bins - 1, int((l[j] - bot) / width))
        b = min(bins - 1, int((h[j] - bot) / width))
        share = v[j] / (b - a + 1)
        for k in range(a, b + 1):
            hist[k] += share
    total = math.fsum(hist)
    if not total > 0:
        return None
    poc = max(range(bins), key=lambda k: (hist[k], -k))
    a = b = poc
    acc = hist[poc]
    while acc < value_area * total and (a > 0 or b < bins - 1):
        up = hist[b + 1] if b < bins - 1 else -1.0
        dn = hist[a - 1] if a > 0 else -1.0
        if up >= dn:
            b += 1
            acc += up
        else:
            a -= 1
            acc += dn
    center = lambda k: bot + (k + 0.5) * width  # noqa: E731
    return center(poc), bot + (b + 1) * width, bot + a * width


def warmup_bars(step, *, lookback=288, profile_bars=288, refresh=12):
    """Bars before a bar that its LevelSet depends on: the pivots, the profile
    and the whole previous day."""
    return max(lookback, profile_bars + refresh, 2 * DAY_MS // step) + 8


def levels_asof(times, step, o, h, l, c, v, *, pivot=3, lookback=288, profile_bars=288, refresh=12,
                bins=48, value_area=0.7, stored=None, max_levels=64):
    """LevelSet over the bars (lists aligned to ``times``; a missing bar is
    None in ``c``). Every value uses only bars that closed by that bar's close."""
    n = len(times)
    out = [None] * n
    pivots = []                      # (confirmed index j + k, origin index j, price, kind)
    day = day_hi = day_lo = day_close = None
    prior = []
    profile = None
    stored = sorted(stored or [], key=lambda r: r["t"])
    if len(stored) > MAX_LEVEL_ROWS:
        raise ValueError("TOO_MANY_LEVELS")
    st_times = [r["t"] for r in stored]
    for i in range(n):
        if c[i] is None:
            continue
        # prior UTC day
        d = times[i] // DAY_MS
        if day is not None and d != day:
            prior = [(day_hi, "day_high"), (day_lo, "day_low"), (day_close, "day_close")]
            day_hi = day_lo = None
        if day_hi is None:
            day, day_hi, day_lo = d, h[i], l[i]
        day_hi, day_lo, day_close = max(day_hi, h[i]), min(day_lo, l[i]), c[i]
        # swing pivots confirmed at this close
        j = i - pivot
        if j - pivot >= 0 and all(c[x] is not None for x in range(j - pivot, i + 1)):
            win_h = h[j - pivot:i + 1]
            win_l = l[j - pivot:i + 1]
            if h[j] == max(win_h) and win_h.count(h[j]) == 1:
                pivots.append((i, j, h[j], "swing_high"))
            if l[j] == min(win_l) and win_l.count(l[j]) == 1:
                pivots.append((i, j, l[j], "swing_low"))
        pivots = [p for p in pivots if p[1] >= i - lookback]
        # rolling profile
        # On the clock, not on the position in the list: a run in pieces must agree with one pass.
        if times[i] // step % refresh == 0:
            lo = max(0, i - profile_bars + 1)
            idx = [x for x in range(lo, i + 1) if c[x] is not None]
            if len(idx) >= max(8, profile_bars // 4):
                profile = _profile([h[x] for x in idx], [l[x] for x in idx], [v[x] or 0.0 for x in idx],
                                   0, len(idx) - 1, bins, value_area)
        levels = [(p[2], p[3]) for p in pivots] + list(prior)
        if profile is not None:
            levels += [(profile[0], "poc"), (profile[1], "vah"), (profile[2], "val")]
        close_ms = times[i] + step
        if stored:
            k = bisect.bisect_left(st_times, close_ms)
            for r in stored[:k]:
                if r.get("until") is None or r["until"] >= close_ms:
                    levels.append((float(r["price"]), "stored:" + str(r.get("kind", "level"))[:24]))
        levels = [(float(p), kind) for p, kind in levels if p is not None and math.isfinite(p) and p > 0]
        if not levels:
            continue
        levels = sorted(sorted(levels, key=lambda x: abs(x[0] - c[i]))[:max_levels])
        out[i] = {"levels": tuple(levels), "poc": None if profile is None else profile[0],
                  "vah": None if profile is None else profile[1], "val": None if profile is None else profile[2]}
    return out


def footprint_rows_from_trades(trades, bin_size):
    """Trades ``(t_ms, price, size, side)`` (side 'Buy'/'Sell' aggressor) ->
    footprint rows per minute and price bin (bin = floor(price / bin_size))."""
    if not bin_size > 0:
        raise ValueError("BIN_SIZE")
    acc = {}
    for t, price, size, side in trades:
        key = (int(t) // 60_000 * 60_000, math.floor(price / bin_size) * bin_size)
        a = acc.setdefault(key, [0.0, 0.0])
        a[0 if side in ("Buy", "buy", "BUY", 1) else 1] += float(size)
    return [{"t": t, "price": p, "buy": b, "sell": s} for (t, p), (b, s) in sorted(acc.items())]


def check_footprint_rows(rows):
    if type(rows) is not list or len(rows) > MAX_FOOTPRINT_ROWS:
        raise ValueError("FOOTPRINT")
    for r in rows:
        if (type(r) is not dict or set(r) != {"t", "price", "buy", "sell"} or type(r["t"]) is not int
                or r["t"] % 60_000):
            raise ValueError("FOOTPRINT_ROW")
        for k in ("price", "buy", "sell"):
            x = r[k]
            if type(x) not in (int, float) or isinstance(x, bool) or not math.isfinite(x) or x < 0:
                raise ValueError("FOOTPRINT_ROW")
        if not r["price"] > 0:
            raise ValueError("FOOTPRINT_ROW")
    return rows


def check_level_rows(rows):
    if type(rows) is not list or len(rows) > MAX_LEVEL_ROWS:
        raise ValueError("LEVELS")
    out = []
    for r in rows:
        if type(r) is not dict or not set(r) <= {"t", "price", "kind", "until"} or type(r.get("t")) is not int:
            raise ValueError("LEVEL_ROW")
        p, u = r.get("price"), r.get("until")
        if type(p) not in (int, float) or isinstance(p, bool) or not math.isfinite(p) or not p > 0:
            raise ValueError("LEVEL_ROW")
        if u is not None and type(u) is not int:
            raise ValueError("LEVEL_ROW")
        out.append({"t": r["t"], "price": float(p), "kind": str(r.get("kind", "level"))[:24], "until": u})
    return out


def footprint_asof(times, step, rows):
    """FootprintSeries over bar open ``times`` (rows already validated)."""
    index = {t: i for i, t in enumerate(times)}
    bars = {}
    for r in rows:
        b = r["t"] // step * step
        if b in index:
            cell = bars.setdefault(b, {})
            a = cell.setdefault(float(r["price"]), [0.0, 0.0])
            a[0] += r["buy"]
            a[1] += r["sell"]
    out = [None] * len(times)
    for b, cell in bars.items():
        out[index[b]] = tuple((p, a[0], a[1]) for p, a in sorted(cell.items()))
    return out
