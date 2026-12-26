"""Per-minute order-book features (the ``BookFeatures`` source) and their as-of join.

Three producers, one row format ``{"t": ms, <typesys.BOOK_FEATURE_FIELDS>...}``
where ``t`` is the time of the last book message the row reflects:

* :class:`BookTracker` replays a level-resolved book: Bybit's public archive
  (``{"type": "snapshot"|"delta", "ts", "data": {"b", "a"}}`` lines, the format
  ``math_backtest.density_bounce`` reads) via :func:`rows_from_archive_lines`,
  or full snapshots ``{"t", "bids", "asks"}`` (Grid ``market_events``
  ``orderbook_snapshot`` payloads / the experiment request ``books``) via
  :func:`rows_from_snapshots`. One row per UTC minute that saw a message: the
  state after the minute's last message.
* :func:`rows_from_orderbook_minute`: Grid ``orderbook_minute_1m`` rows (one
  per minute, aggregated from the stored ``orderbook_snapshot`` events by
  ``grid.orderbook_aggregates``): the close book ``top_levels`` (up to 20
  exact levels per side) is replayed once per minute. Wall age continues only
  across consecutive minutes; a missing minute starts a new wall history.
  The stored book is the top 50 levels only, so wide bands are None when the
  levels do not reach them (``reach_bps``).
* :func:`rows_from_binance_book_depth`: Binance USD-M ``bookDepth`` daily files
  (cumulative notional within +-0.2/1/2/3/4/5 % of mid every ~30 s, official
  ``data.binance.vision``). Band-only: ``resolved = 0`` and every wall field
  is None (the file has no individual levels).

Walls (densities): on each side, among the levels within
``typesys.WALL_BAND_BPS`` of mid, the largest by notional when it is at least
``typesys.WALL_MULT`` times the median level there (and at least
``min_wall_usd``). Its age is sampled once a minute: a wall at the same price
in consecutive samples keeps its first time. ``left`` = notional now / peak
notional since it appeared; ``prev_price``/``prev_left`` = the previous sample's
wall price and the share of its size resting at that price now (0 = gone).

:func:`book_features_asof` joins rows to a bar grid causally: for each bar the
latest row with ``t`` strictly before the bar close (and before ``as_of_ms``)
and no older than ``typesys.BOOK_FEATURE_MAX_AGE_MS``; else None.
"""
from __future__ import annotations

import bisect
import csv
import io
import json
import math
from datetime import datetime, timezone

from . import typesys as T

MINUTE_MS = 60_000
MAX_ROWS = 400_000
_FIELDS = frozenset(T.BOOK_FEATURE_FIELDS)


def _median(xs):
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


class BookTracker:
    """Replays book messages; ``rows`` holds one feature row per minute."""

    def __init__(self, wall_band_bps=T.WALL_BAND_BPS, wall_mult=T.WALL_MULT, min_wall_usd=0.0):
        self.books = ({}, {})            # bids, asks: price -> size
        self.band, self.mult, self.floor = float(wall_band_bps), float(wall_mult), float(min_wall_usd)
        self.walls = [None, None]        # per side: [price, since_ms, peak_usd]
        self.prev = [None, None]         # per side: (price, size) of the previous sample's wall
        self.rows = []
        self.last_ts = None
        self.valid = True                # False while an archive replay waits for a snapshot

    # -------------------------------------------------------------- messages
    def _boundary(self, ts):
        if self.last_ts is not None and ts // MINUTE_MS > self.last_ts // MINUTE_MS:
            self._sample()

    def _apply(self, k, levels):
        book = self.books[k]
        for p, q in levels:
            p, q = float(p), float(q)
            if not (math.isfinite(p) and math.isfinite(q)) or p <= 0:
                continue
            if q > 0:
                book[p] = q
            else:
                book.pop(p, None)

    def snapshot(self, ts, bids, asks):
        if self.last_ts is not None and ts < self.last_ts:
            return                       # an older message changes nothing now
        self._boundary(ts)
        for b in self.books:
            b.clear()
        self._apply(0, bids)
        self._apply(1, asks)
        self.last_ts = ts

    def delta(self, ts, bids, asks):
        if self.last_ts is None or ts < self.last_ts:
            return                       # a delta before any snapshot has no base
        self._boundary(ts)
        self._apply(0, bids)
        self._apply(1, asks)
        self.last_ts = ts

    def finish(self):
        if self.last_ts is not None and (not self.rows or self.rows[-1]["t"] != self.last_ts):
            self._sample()
        return self.rows

    # -------------------------------------------------------------- sampling
    def _sample(self):
        bids, asks = self.books
        if not bids or not asks:
            return
        bb, ba = max(bids), min(asks)
        if not bb < ba:
            return                       # crossed book (inconsistent replay): no row
        ts = self.last_ts
        mid = (bb + ba) / 2
        row = {"t": ts, "mid": mid, "spread_bps": (ba - bb) / mid * 1e4, "resolved": 1.0}
        reach_b = (mid - min(bids)) / mid * 1e4
        reach_a = (max(asks) - mid) / mid * 1e4
        row["reach_bps"] = min(reach_b, reach_a)
        for b in T.BOOK_BANDS_BPS:
            lo, hi = mid * (1 - b / 1e4), mid * (1 + b / 1e4)
            row[f"bid_{b}"] = math.fsum(p * q for p, q in bids.items() if p >= lo) if reach_b >= b else None
            row[f"ask_{b}"] = math.fsum(p * q for p, q in asks.items() if p <= hi) if reach_a >= b else None
        for k, side in ((0, "bid"), (1, "ask")):
            book = self.books[k]
            lim = mid * (1 - self.band / 1e4) if k == 0 else mid * (1 + self.band / 1e4)
            near = [(p, p * q) for p, q in book.items() if (p >= lim if k == 0 else p <= lim)]
            wall = None
            if len(near) >= 3:
                p, usd = max(near, key=lambda x: (x[1], -abs(x[0] - mid)))
                if usd >= self.mult * _median([u for _, u in near]) and usd >= self.floor:
                    wall = (p, usd)
            prev = self.prev[k]
            row[f"wall_{side}_prev_price"] = None if prev is None else prev[0]
            row[f"wall_{side}_prev_left"] = None if prev is None else min(10.0, book.get(prev[0], 0.0) / prev[1])
            if wall is None:
                self.walls[k] = None
                self.prev[k] = None
                for f in ("bps", "usd", "age_s", "left"):
                    row[f"wall_{side}_{f}"] = None
                continue
            p, usd = wall
            w = self.walls[k]
            if w is None or w[0] != p:
                w = self.walls[k] = [p, ts, usd]
            w[2] = max(w[2], usd)
            row[f"wall_{side}_bps"] = abs(p - mid) / mid * 1e4
            row[f"wall_{side}_usd"] = usd
            row[f"wall_{side}_age_s"] = (ts - w[1]) / 1000.0
            row[f"wall_{side}_left"] = usd / w[2]
            self.prev[k] = (p, book[p])
        self.rows.append(row)
        if len(self.rows) > MAX_ROWS:
            raise ValueError("BOOK_FEATURES_TOO_MANY_ROWS")


def rows_from_archive_lines(lines, **kw):
    """Bybit order-book archive lines (bytes or str JSON) -> feature rows.

    The book itself is maintained by the shared archive reader
    ``math_backtest.density_bounce.DensityDay`` (strict mode: after a gap of
    more than ``GAP_MS`` nothing is sampled until the next snapshot), the same
    reader ``tape_scalp`` replays; this module only samples it once a minute."""
    from math_backtest.density_bounce import DensityDay
    day = DensityDay(strict=True)
    day.specs = {}                       # a reader only: no simulated orders
    tr = BookTracker(**kw)
    tr.books = day.books                 # the reader mutates these dicts in place
    for line in lines:
        if not line or not line.strip():
            continue
        d = json.loads(line)
        x = d.get("data") or {}
        ts = d.get("ts")
        if type(ts) is not int or d.get("type") not in ("snapshot", "delta"):
            raise ValueError("BOOK_ARCHIVE_MESSAGE")
        if tr.last_ts is not None and ts < tr.last_ts:
            continue
        if tr.last_ts is not None and ts // MINUTE_MS > tr.last_ts // MINUTE_MS and tr.valid:
            tr._sample()
        day.message(d["type"], ts, x.get("b") or [], x.get("a") or [])
        bid, ask = day.best
        tr.valid = not day.needs_snapshot and bid is not None and ask is not None and bid < ask
        tr.last_ts = ts
    if tr.valid:
        tr.finish()
    return tr.rows


def rows_from_snapshots(snapshots, **kw):
    """Full snapshots ``{"t", "bids": [[p, q]], "asks": [[p, q]]}`` (any order) -> rows."""
    tr = BookTracker(**kw)
    for s in sorted(snapshots, key=lambda s: s["t"]):
        tr.snapshot(int(s["t"]), s.get("bids") or [], s.get("asks") or [])
    return tr.finish()


def _minute_ms(ts):
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            raise ValueError("ORDERBOOK_MINUTE_NAIVE_TS")
        return int(round(ts.timestamp() * 1000))
    if type(ts) is int:
        return ts
    raise ValueError("ORDERBOOK_MINUTE_TS")


def rows_from_orderbook_minute(rows, **kw):
    """Grid ``orderbook_minute_1m`` rows ``{"ts": minute start (aware datetime
    or epoch ms), "top_levels": {"bids": [[p, q]], "asks": [[p, q]]}}`` ->
    feature rows. Each row is the book at the END of its minute, so its ``t``
    is ``ts + 59_999`` ms: every snapshot it aggregates is before that, and a
    bar that closes at the minute end sees it (the as-of join takes t < close)."""
    tr = BookTracker(**kw)
    last = None
    for r in sorted(rows, key=lambda r: _minute_ms(r["ts"])):
        start = _minute_ms(r["ts"])
        if start % MINUTE_MS:
            raise ValueError("ORDERBOOK_MINUTE_NOT_ALIGNED")
        if last is not None and start == last:
            continue
        top = r.get("top_levels") or {}
        if isinstance(top, (str, bytes)):
            top = json.loads(top)
        if last is not None and start - last > MINUTE_MS:
            tr.finish()
            tr.walls, tr.prev, tr.last_ts = [None, None], [None, None], None   # a gap: no wall continuity
        tr.snapshot(start + MINUTE_MS - 1, top.get("bids") or [], top.get("asks") or [])
        last = start
    return tr.finish()


_BINANCE_BANDS = {0.2: 20, 1.0: 100, 5.0: 500}


def rows_from_binance_book_depth(text):
    """Binance USD-M ``bookDepth`` CSV text -> band-only feature rows (one per
    minute: the minute's last record). ``percentage`` < 0 is the bid side."""
    groups = {}
    for r in csv.DictReader(io.StringIO(text)):
        ts = datetime.strptime(r["timestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        t = int(ts.timestamp() * 1000)
        pct = float(r["percentage"])
        band = _BINANCE_BANDS.get(abs(pct))
        if band is None:
            continue
        notional = float(r["notional"])
        if not math.isfinite(notional) or notional < 0:
            continue
        groups.setdefault(t, {})[f"{'bid' if pct < 0 else 'ask'}_{band}"] = notional
    by_minute = {}
    for t in sorted(groups):
        by_minute[t // MINUTE_MS] = t
    rows = []
    for t in sorted(by_minute.values()):
        row = {f: None for f in T.BOOK_FEATURE_FIELDS}
        row.update(groups[t], t=t, resolved=0.0, reach_bps=500.0)
        rows.append(row)
    return rows


def check_rows(rows, max_rows=MAX_ROWS):
    """Validated, time-sorted copies (closed keys, finite numbers or None)."""
    if type(rows) is not list or len(rows) > max_rows:
        raise ValueError("BOOK_FEATURES")
    out = []
    for r in rows:
        if type(r) is not dict or type(r.get("t")) is not int or not set(r) - {"t"} <= _FIELDS:
            raise ValueError("BOOK_FEATURE_ROW")
        row = {"t": r["t"]}
        for f in T.BOOK_FEATURE_FIELDS:
            v = r.get(f)
            if v is not None and (type(v) not in (int, float) or isinstance(v, bool) or not math.isfinite(v)):
                raise ValueError("BOOK_FEATURE_ROW")
            row[f] = None if v is None else float(v)
        out.append(row)
    out.sort(key=lambda r: r["t"])
    return out


def book_features_asof(times, step, rows, as_of_ms=None, max_age_ms=T.BOOK_FEATURE_MAX_AGE_MS):
    """BookFeatures over bar open ``times``: the latest row strictly before
    each bar close (and ``as_of_ms``), at most ``max_age_ms`` old; else None.
    A row stamped exactly at the close belongs to the next bar."""
    out = [None] * len(times)
    if not rows:
        return out
    keys = [r["t"] for r in rows]
    for i, t in enumerate(times):
        close = t + step if as_of_ms is None else min(t + step, as_of_ms)
        k = bisect.bisect_left(keys, close) - 1
        if k >= 0 and close - keys[k] <= max_age_ms:
            r = rows[k]
            out[i] = {f: r.get(f) for f in T.BOOK_FEATURE_FIELDS}
    return out


def coverage(series):
    """Share of bars with a book observation."""
    return (sum(1 for v in series if v is not None) / len(series)) if series else 0.0
