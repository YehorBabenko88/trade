"""Checks what the minute-by-minute trackers cannot see: touches in minutes that arrived late.

The live trackers (``poc_lifecycle``, ``historical_levels``) look at every minute
once, when it closes. A minute the PC missed (it was off, Grid restarted) comes
later from the exchange's archive and no tracker looks at it, so a POC or a level
that price passed meanwhile stayed "untouched" for ever.

``reconcile`` sweeps the stored minutes in time order against everything still
untouched. Both sides are kept sorted by price, so a minute costs two binary
searches. The first pass covers the whole history; later ones repeat the last
``OVERLAP`` days, within which an archive day arrives. The rules are those of the
trackers: a POC is touched when ``low*..high`` reaches it within its tolerance, a
level is crossed by a close beyond its buffer and leaves the active ones after
``accept_bars`` closes in a row. Only later minutes count, and only rows that are
still untouched are written, so nothing a tracker found is replaced.
"""
from __future__ import annotations

import asyncio
import logging
from bisect import bisect_left, bisect_right, insort
from datetime import datetime, timedelta, timezone

from .background_guard import background_work_allowed
from .historical_levels import HistoricalLevelTracker
from .minute_source import minutes_sql
from .poc_lifecycle import CROSSED, TOUCHED, PocLifecycleTracker

log = logging.getLogger("untouched")

OVERLAP = timedelta(days=10)
SETTLED = timedelta(minutes=3)          # newer minutes belong to the live trackers
CHUNK = timedelta(days=30)
MINUTE = timedelta(minutes=1)
SCHEMA = ["""CREATE TABLE IF NOT EXISTS untouched_state(
    symbol text PRIMARY KEY, through timestamptz NOT NULL, pocs_fixed bigint NOT NULL DEFAULT 0,
    levels_fixed bigint NOT NULL DEFAULT 0, updated_at timestamptz NOT NULL DEFAULT now())"""]
MINUTES_SQL = f"SELECT ts,open::float8,high::float8,low::float8,close::float8 FROM {minutes_sql()} d ORDER BY ts"
POC_SQL = """UPDATE poc_lifecycle SET status=$3,first_touch_ts=$4,first_touch_minutes=$5,first_touch_kind=$6,
  cross_ts=$7,touch_count=GREATEST(touch_count,1),last_checked_ts=$4
  WHERE symbol=$1 AND source_ts=$2 AND first_touch_ts IS NULL"""
LEVEL_SQL = """UPDATE historical_levels SET first_cross_ts=$5,test_count=test_count+1,active=active AND $6::timestamptz IS NULL
  WHERE symbol=$1 AND timeframe=$2 AND level_kind=$3 AND source_ts=$4 AND first_cross_ts IS NULL"""


class PocSweep:
    """First touch of every POC. ``add`` in any order; ``minute`` in time order."""

    def __init__(self, pocs, tolerance=None):
        self.tol = PocLifecycleTracker().tolerance_pct if tolerance is None else tolerance
        self.wait = sorted(pocs, key=lambda x: x[0])            # (source_ts, price)
        self.next, self.open = 0, []

    def minute(self, ts, o, h, l, c):
        while self.next < len(self.wait) and self.wait[self.next][0] < ts:
            source, price = self.wait[self.next]
            insort(self.open, (price, source))
            self.next += 1
        a = bisect_left(self.open, (l / (1 + self.tol) * (1 - 1e-12),))
        b = bisect_right(self.open, (h / (1 - self.tol) * (1 + 1e-12), datetime.max.replace(tzinfo=timezone.utc)))
        found, keep = [], []
        for x in self.open[a:b]:
            p, source = x
            tol = p * self.tol
            if not l - tol <= p <= h + tol:
                keep.append(x)
                continue
            crossed = o < p < c or o > p > c
            kind = "OPEN_AT_POC" if abs(o - p) <= tol else "BODY_CROSS" if crossed else "WICK_TOUCH"
            found.append((source, CROSSED if crossed else TOUCHED, ts, max(1, int((ts - source).total_seconds() // 60)), kind,
                          ts if crossed else None))
        if found:
            self.open[a:b] = keep
        return found


class LevelSweep:
    """First close beyond every level, and the close that made it final."""

    def __init__(self, levels):
        t = HistoricalLevelTracker()
        self.buffer, self.accept = t.break_buffer_pct, t.accept_bars
        self.wait = sorted(levels, key=lambda x: x[0])          # (available_ts, price, key); key = (timeframe, kind, source_ts)
        self.next, self.up, self.down, self.after = 0, [], [], []

    def minute(self, ts, o, h, l, c):
        while self.next < len(self.wait) and self.wait[self.next][0] <= ts:
            _, price, key = self.wait[self.next]
            insort(self.up if key[1] == "HIGH" else self.down, (price, key))
            self.next += 1
        done, still = [], []
        for item in self.after:
            key, cross, price, side, run = item
            run = run + 1 if (c - price * (1 + side * self.buffer)) * side > 0 else 0
            if run >= self.accept:
                done.append((key, cross, ts))
            elif run == 0:                      # back inside: the level held, the tracker arms it again
                done.append((key, cross, None))
            else:
                still.append((key, cross, price, side, run))
        self.after = still
        n = bisect_left(self.up, (c / (1 + self.buffer),))
        for price, key in self.up[:n]:
            self.after.append((key, ts, price, 1, 1))
        del self.up[:n]
        n = bisect_right(self.down, (c / (1 - self.buffer), ("~",)))
        for price, key in self.down[n:]:
            self.after.append((key, ts, price, -1, 1))
        del self.down[n:]
        return done

    def rest(self):
        """Crossed in the very last minute: accepted or not is not known yet."""
        return [(key, cross, None) for key, cross, *_ in self.after]


async def reconcile(pool, symbol, now=None):
    """One pass for one symbol. Returns (POCs corrected, levels corrected)."""
    now = now or datetime.now(timezone.utc)
    end = now.replace(second=0, microsecond=0) - SETTLED
    pocs = [(r["source_ts"], float(r["poc_price"])) for r in await pool.fetch(
        "SELECT source_ts,poc_price FROM poc_lifecycle WHERE symbol=$1 AND status='NAKED' AND first_touch_ts IS NULL", symbol)]
    levels = [(r["available_ts"], float(r["price"]), (r["timeframe"], r["level_kind"], r["source_ts"])) for r in await pool.fetch(
        """SELECT timeframe,level_kind,source_ts,price,available_ts FROM historical_levels
           WHERE symbol=$1 AND active AND first_cross_ts IS NULL AND available_ts IS NOT NULL""", symbol)]
    through = await pool.fetchval("SELECT through FROM untouched_state WHERE symbol=$1", symbol)
    births = [x[0] for x in pocs] + [x[0] for x in levels]
    if not births:
        return 0, 0
    lo = min(births) if through is None else max(min(births), through - OVERLAP)
    poc_sweep, level_sweep, fixed = PocSweep(pocs), LevelSweep(levels), [0, 0]
    while lo < end:
        hi = min(lo + CHUNK, end)
        rows = await pool.fetch(MINUTES_SQL, symbol, lo, hi)
        found, crossed = [], []
        for k, (ts, *bar) in enumerate(rows):
            found += poc_sweep.minute(ts, *bar)
            crossed += level_sweep.minute(ts, *bar)
            if k % 5000 == 4999:
                await asyncio.sleep(0)
        if hi >= end:
            crossed += level_sweep.rest()
        async with pool.acquire() as con, con.transaction():
            if found:
                await con.executemany(POC_SQL, [(symbol, *x) for x in found])
            if crossed:
                await con.executemany(LEVEL_SQL, [(symbol, *key, cross, final) for key, cross, final in crossed])
        fixed[0] += len(found)
        fixed[1] += len(crossed)
        lo = hi
    await pool.execute("""INSERT INTO untouched_state(symbol,through,pocs_fixed,levels_fixed) VALUES($1,$2,$3,$4)
      ON CONFLICT(symbol) DO UPDATE SET through=EXCLUDED.through,pocs_fixed=untouched_state.pocs_fixed+EXCLUDED.pocs_fixed,
      levels_fixed=untouched_state.levels_fixed+EXCLUDED.levels_fixed,updated_at=now()""", symbol, end, *fixed)
    return tuple(fixed)


async def run(pool, symbols, stop_event, seconds=3600):
    while not stop_event.is_set():
        for symbol in symbols:
            try:
                if (await background_work_allowed(pool))[0]:
                    pocs, levels = await reconcile(pool, symbol)
                    if pocs or levels:
                        log.info("late touches found", extra={"event": "untouched_reconciled",
                                                              "component": f"{symbol} pocs={pocs} levels={levels}"})
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("untouched check failed", extra={"event": "untouched_failed", "component": symbol})
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
