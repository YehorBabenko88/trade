"""Faster reading of Bybit's order book archive for the replays, same results.

Profiling one synthetic day (864,000 messages, 200 levels, ~1 GB of JSON lines)
showed that a quarter of ``density_bounce.run_day`` is ``json.loads``. ``loads``
here is ``orjson.loads`` when that optional package is installed and
``json.loads`` otherwise. Both return the same objects for the archive: prices
and sizes stay strings, ``ts`` an ``int``, so every float the strategies compute
is bit-for-bit the same (tested on a whole synthetic day).

``run_day`` and ``replay`` have the interface and the validation of
``density_bounce.run_day`` and ``tape_scalp.replay``; only the line parser
differs. ``run_both`` replays both strategies in one pass over the file: the
ZIP is inflated, every line parsed and the book updated once, and the result of
each strategy equals its own pass.

The archive is read as a stream from the ZIP (``zipfile.ZipFile.open``); nothing
is unpacked to disk.
"""
from __future__ import annotations

import json
import math

from . import density_bounce as density
from . import tape_scalp as scalp
from .journal import JournalError

try:  # optional: pure Python fallback below
    import orjson as _orjson
except ImportError:  # pragma: no cover - depends on the installation
    _orjson = None

PARSER = 'orjson' if _orjson is not None else 'json'
loads = _orjson.loads if _orjson is not None else json.loads


def _check(d, day_ms, first):
    ts, kind = d['ts'], d['type']
    if type(ts) is not int or not day_ms - density.HOUR_MS <= ts <= day_ms + density.DAY_MS + density.HOUR_MS:
        raise JournalError(f'message outside the day: {ts!r}')
    if kind not in ('snapshot', 'delta'):
        raise JournalError(f'unknown message type {kind!r}')
    if first is None and kind != 'snapshot':
        raise JournalError('the day does not start with a snapshot')
    return ts, kind


def _density_result(day, first, last):
    if first is None:
        raise JournalError('empty order book file')
    trades = day.finish()
    if any(not math.isfinite(t['net_pnl']) for t in trades):
        raise JournalError('non-finite result')
    return trades, {**day.counts, 'first_ms': first, 'last_ms': last, 'tick': day.tick}


def run_day(lines, day_ms, hourly=(), *, strict=False, parse=None):
    """``density_bounce.run_day`` with the faster parser."""
    parse = parse or loads
    day = density.DensityDay(day_ms // density.DAY_MS * 1_000_000 + 1,
                             density.day_context(hourly, day_ms), strict=strict)
    first = last = None
    max_line, message = density.MAX_LINE, day.message
    for line in lines:
        if len(line) > max_line:
            raise JournalError('order book line too long')
        d = parse(line)
        x = d['data']
        ts, kind = _check(d, day_ms, first)
        if first is None:
            first = ts
        last = ts
        message(kind, ts, x['b'], x['a'])
    return _density_result(day, first, last)


class _ScalpPass:
    """``tape_scalp.replay``'s loop body over a book that someone else updates."""

    def __init__(self, ticks, levels, day_ms):
        self.flow = scalp.Flow(ticks)
        self.engine = scalp.Scalper(levels, self.flow)
        self.day_ms, self.first, self.last, self.sample = day_ms, None, None, None

    def before(self, ts, kind):
        """Whether the message counts for the scalp; detects its own gaps."""
        if not self.day_ms - 3_600_000 <= ts <= self.day_ms + scalp.DAY_MS + 3_600_000:
            raise JournalError('book message outside archive day')
        if self.last is not None and ts < self.last:
            return False
        if ts >= self.day_ms + scalp.DAY_MS:
            return False
        if self.first is None and kind != 'snapshot':
            raise JournalError('book starts without a snapshot')
        if self.last is not None and ts - self.last > scalp.GAP_MS:
            self.engine.book_gap()
        self.first = ts if self.first is None else self.first
        self.last = ts
        self.engine.counts['messages'] += 1
        return True

    def after(self, ts, book):
        engine = self.engine
        bid, ask = book.best
        if book.needs_snapshot or bid is None or ask is None or bid >= ask:
            engine.book_gap()
            return
        if ts >= self.day_ms and (self.sample is None or ts - self.sample >= 250 or engine.gapped):
            self.sample = ts
            engine.quote_at(ts, book)

    def finish(self):
        for _ in self.flow.ticks:
            pass
        if self.first is None or self.flow.first is None:
            raise JournalError('empty book or trade archive')
        return self.engine.finish(), {**self.engine.counts, 'first_ms': self.first, 'last_ms': self.last}


def replay(lines, ticks, levels, day_ms, *, parse=None):
    """``tape_scalp.replay`` with the faster parser."""
    parse = parse or loads
    book = density.DensityDay(strict=True)
    book.specs = {}
    run = _ScalpPass(ticks, levels, day_ms)
    for line in lines:
        if len(line) > scalp.MAX_LINE:
            raise JournalError('order book line too long')
        row = parse(line)
        ts, kind, data = row['ts'], row['type'], row['data']
        if type(ts) is not int or kind not in ('snapshot', 'delta'):
            raise JournalError('invalid book message')
        if not run.before(ts, kind):
            continue
        book.message(kind, ts, data['b'], data['a'])
        run.after(ts, book)
    return run.finish()


class NotShared(JournalError):
    """The file is out of order in a way that one shared book cannot replay; run the passes separately."""


def run_both(lines, day_ms, hourly, ticks, levels, *, parse=None):
    """Density bounce and book/tape scalp over one read of the day.

    A strict density day keeps the same book (levels, best prices, tick,
    ``needs_snapshot``) as the scalp's own ``DensityDay(strict=True)`` without
    variants: variants change orders, never the book. So the scalp can read the
    density's book as long as both books received the same messages. The scalp
    skips messages that are older than its last one or after the day; when such
    a message would still change the shared book and the scalp later needs the
    book again, ``NotShared`` is raised and the caller replays each strategy on
    its own. Any refusal means the same: run them separately to learn which
    input is unusable. Returns ``((density trades, counts), (scalp trades, counts))``.
    """
    parse = parse or loads
    day = density.DensityDay(day_ms // density.DAY_MS * 1_000_000 + 1,
                             density.day_context(hourly, day_ms), strict=True)
    run = _ScalpPass(ticks, levels, day_ms)
    first = last = None
    diverged = False
    for line in lines:
        if len(line) > density.MAX_LINE:
            raise JournalError('order book line too long')
        d = parse(line)
        x = d['data']
        ts, kind = _check(d, day_ms, first)
        if first is None:
            first = ts
        last = ts
        ignored = day.last is not None and ts < day.last      # the book will not change
        counted = run.before(ts, kind)
        if counted and diverged:
            raise NotShared('the scalp needs a book the shared pass has changed')
        if not counted and not ignored:
            diverged = True
        day.message(kind, ts, x['b'], x['a'])
        if counted:
            run.after(ts, day)
    return _density_result(day, first, last), run.finish()
