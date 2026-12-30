"""One day of Bybit's order book archive -> one row of features per UTC minute.

Reading a day's ZIP (100-300 MB) takes long, so it is replayed once and only
these rows are kept. A row has two parts:

* the ``BookFeatures`` row of :mod:`.book_features` (state after the minute's
  last message; bands, walls), computed by the same :class:`BookTracker`;
* ``EXTRA``: what happened inside the minute, from a sample every ten seconds.
  ``near_*``: notional within ``NEAR_BPS`` of mid (mean, least). A wall that
  lost more than half of its largest size between two samples was ``eaten`` when
  the best price of its side had come to it or passed it, else ``pulled`` (the
  tape is not consulted). Sums in USD of the lost notional.

The book is kept as the archive's own strings and only converted when sampled:
applying a message is one ``dict.update``. After a gap of more than ``GAP_MS``
nothing is sampled until the next snapshot, unless the number of the update
(``u``) follows the last one: then nothing was missed and the book is right.
"""
from __future__ import annotations

import io
import math
import zipfile

from math_backtest.book_json import loads
from math_backtest.density_bounce import DAY_MS, GAP_MS, MAX_LINE

from . import typesys as T
from .book_features import MINUTE_MS, BookTracker, _median

SAMPLE_MS = 10_000
NEAR_BPS = 10.0
EXTRA = ("samples", "near_bid_avg", "near_bid_min", "near_ask_avg", "near_ask_min", "spread_avg", "spread_max",
         "eaten_bid", "eaten_ask", "pulled_bid", "pulled_ask")
COLUMNS = ("t", *T.BOOK_FEATURE_FIELDS, *EXTRA)


def _floats(raw):
    """The book of one side with float keys; emptied levels are dropped from ``raw`` as well."""
    out = {float(p): float(q) for p, q in raw.items() if q != "0"}
    if len(out) != len(raw) or 0.0 in out.values():
        out = {p: q for p, q in out.items() if q > 0}
        for p in [p for p, q in raw.items() if q == "0" or float(q) == 0]:
            del raw[p]
    return out


class _Walls:
    """Large levels near the price and how they disappeared."""

    def __init__(self):
        self.known = ({}, {})                 # price -> largest notional
        self.lost = [0.0] * 4                 # eaten bid, eaten ask, pulled bid, pulled ask

    def reset(self):
        self.known = ({}, {})

    def sample(self, books, best, mid):
        for k in (0, 1):
            book, known = books[k], self.known[k]
            far = min(book) if k == 0 else max(book)
            for p, peak in list(known.items()):
                usd = p * book.get(p, 0.0)
                if usd > peak:
                    known[p] = usd
                elif usd < .5 * peak:
                    del known[p]
                    reached = best[k] <= p if k == 0 else best[k] >= p
                    # A price beyond the recorded levels is unknown, not gone.
                    if reached or (p >= far if k == 0 else p <= far):
                        self.lost[k if reached else 2 + k] += peak - usd
            lim = mid * (1 - T.WALL_BAND_BPS / 1e4) if k == 0 else mid * (1 + T.WALL_BAND_BPS / 1e4)
            near = [(p, p * q) for p, q in book.items() if (p >= lim if k == 0 else p <= lim)]
            if len(near) >= 3:
                p, usd = max(near, key=lambda x: x[1])
                if usd >= T.WALL_MULT * _median([u for _, u in near]):
                    known[p] = max(usd, known.get(p, 0.0))


def minute_rows(lines, day_ms):
    """Rows as tuples in the order of ``COLUMNS`` (None = unknown), at most one per minute of the day."""
    raw = ({}, {})
    tracker, walls = BookTracker(), _Walls()
    out, extra = [], []
    last = sampled = update = None
    valid = False

    def look(minute_end):
        books = _floats(raw[0]), _floats(raw[1])
        best = (max(books[0]), min(books[1])) if books[0] and books[1] else (1, 0)
        if not best[0] < best[1]:            # one side empty or crossed: nothing to say about it
            if minute_end:
                extra.clear()
                walls.lost = [0.0] * 4
            return
        mid = (best[0] + best[1]) / 2
        lo, hi = mid * (1 - NEAR_BPS / 1e4), mid * (1 + NEAR_BPS / 1e4)
        extra.append((sum(p * q for p, q in books[0].items() if p >= lo),
                      sum(p * q for p, q in books[1].items() if p <= hi), (best[1] - best[0]) / mid * 1e4))
        walls.sample(books, best, mid)
        if minute_end:
            tracker.books, tracker.last_ts = books, last
            before = len(tracker.rows)
            tracker._sample()
            if len(tracker.rows) > before:
                row = tracker.rows[-1]
                bids, asks, spreads = zip(*extra)
                n = len(extra)
                out.append((row["t"], *(row.get(f) for f in T.BOOK_FEATURE_FIELDS), n, sum(bids) / n, min(bids),
                            sum(asks) / n, min(asks), sum(spreads) / n, max(spreads), *walls.lost))
            extra.clear()
            walls.lost = [0.0] * 4

    for line in lines:
        if len(line) > MAX_LINE:
            raise ValueError("BOOK_ARCHIVE_LINE_TOO_LONG")
        d = loads(line)
        ts, kind, x = d["ts"], d["type"], d["data"]
        if type(ts) is not int or kind not in ("snapshot", "delta"):
            raise ValueError("BOOK_ARCHIVE_MESSAGE")
        if last is not None and ts < last:
            continue
        if ts >= day_ms + DAY_MS:
            break
        if last is not None and valid and ts >= day_ms:
            if ts // MINUTE_MS != last // MINUTE_MS and last >= day_ms:
                look(True)
                sampled = ts // SAMPLE_MS
            elif sampled != ts // SAMPLE_MS:
                look(False)
                sampled = ts // SAMPLE_MS
        before, update = update, x.get("u")
        if last is not None and ts - last > GAP_MS and kind != "snapshot" and (before is None or update != before + 1):
            valid = False
            tracker.walls, tracker.prev = [None, None], [None, None]
            walls.reset()
            extra.clear()
        last = ts
        if kind == "snapshot":
            raw = dict(x["b"]), dict(x["a"])
            valid = True
        elif valid:
            raw[0].update(x["b"])
            raw[1].update(x["a"])
    if last is None:
        raise ValueError("BOOK_ARCHIVE_EMPTY")
    if valid and last >= day_ms:
        look(True)
    if any(isinstance(v, float) and not math.isfinite(v) for row in out for v in row):
        raise ValueError("BOOK_ARCHIVE_NOT_FINITE")
    return out


def archive_minutes(path, day_ms):
    """``minute_rows`` of a day's ZIP; its checksum is verified by reading it to the end."""
    with zipfile.ZipFile(path) as z:
        name, = z.namelist()
        with z.open(name) as f:
            stream = io.BufferedReader(f, 1 << 20)
            rows = minute_rows(stream, day_ms)
            while stream.read(1 << 20):
                pass
    return rows
