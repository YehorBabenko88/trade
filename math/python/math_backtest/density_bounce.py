"""Bounce from densities (large resting orders) on recorded order books.

Input is one day of Bybit's public order book archive: a snapshot and then the
changes of the 200-500 best levels about every 100 ms. A *density* is one price
level worth at least 500,000 USD that has rested for a while within 5 bp of the
best price and is large against everything else on its side within 5 bp. The
simulation puts a limit order one tick in front of it, takes profit with a
limit order, and leaves when the density is gone (less than half is left), when
price is 5 bp beyond it, or after 30 minutes.

Every variant and every density is judged separately, once per density:

* ``R025/R050``: the density is at least 25 % or 50 % of the other volume there. In
  sample days of 2023-2026 the largest level passes these for roughly 10 % and 1 %
  of the time; the thresholds were chosen from sizes alone, not from results;
* ``A05/A60``: it has rested for at least 5 or 60 seconds;
* ``TP05/TP10/TP20``: take profit in bp;
* ``HOLD_*``: does not leave when the density disappears;
* ``CONTROL_*``: the same order at the same moment and distance on the *other*
  side, where no density rests. ``HOLD`` against ``CONTROL`` shows whether the
  density itself matters.

The queue is unknown, so a limit order counts as filled only when the opposite
best price has reached it, i.e. everything at that price was consumed. Orders,
cancellations and market exits take effect 100 ms after the decision. A day is
closed on its own: nothing stays open overnight. Funding and market impact are
not modelled. Only what the archive shows is known: the recorded levels reach
about 100 bp from the price in early 2023 and 5-12 bp later.
"""
from __future__ import annotations

import csv
import io
import json
import math
import zipfile
import zlib
from pathlib import Path

from .journal import AUTHORITY, HOUR_MS, TRADE_COLUMNS, JournalError, _Context
from .volatility_harvest import MAKER_FEE, POSITION_USD, close
from .scalp_costs import target_price

STRATEGY = ('density_bounce', '2.0')
DAY_SCHEMA = 'math.journal.density-day.v1'
DAY_RESULT_SCHEMA = 'math.journal.density-day.result.v1'
DAY_MS = 24 * HOUR_MS
FLOOR_USD = 500_000.0
NEAR, STOP = .0005, .0005
LEFT = .5
LATENCY_MS, LIFE_MS, GAP_MS, LOOK_MS = 100, 1_800_000, 5_000, 1_000
MAX_LINE = 4_000_000


def variants(strict=False):
    """{name: (minimum ratio, minimum age ms, take profit, kind)}"""
    out = {}
    targets = (100, 150, 200) if strict else (5, 10, 20)
    for r in (.25, .5):
        for a in (5, 60):
            for tp in targets:
                out[f'R{int(100 * r):03d}_A{a:02d}_TP{tp:02d}'] = (r, a * 1000, tp / 1e4, 'WALL')
    for tp in targets:
        out[f'HOLD_TP{tp:02d}'] = (.25, 5000, tp / 1e4, 'HOLD')
        out[f'CONTROL_TP{tp:02d}'] = (.25, 5000, tp / 1e4, 'CONTROL')
    return out


def _bucket(usd):
    return '3M+' if usd >= 3e6 else '1-3M' if usd >= 1e6 else '0.5-1M'


class _Wall:
    __slots__ = ('side', 'price', 'since', 'size', 'armed', 'gone', 'filled')

    def __init__(self, side, price, since, size):
        self.side, self.price, self.since, self.size = side, price, since, size
        self.armed, self.gone, self.filled = set(), None, False


class _Order:
    __slots__ = ('variant', 'kind', 'side', 'price', 'wall', 'active', 'tp', 'sl', 'trade', 'leave', 'reason')

    def __init__(self, variant, kind, side, price, wall, active, tp, sl):
        self.variant, self.kind, self.side, self.price, self.wall = variant, kind, side, price, wall
        self.active, self.tp, self.sl = active, tp, sl
        self.trade = self.leave = self.reason = None


class DensityDay:
    """Feed messages in order with ``message``; then call ``finish``."""

    def __init__(self, first_id=1, context=lambda ts: (None, None), *, strict=False):
        self.books = ({}, {})                       # bids, asks: price -> size
        self.best = [None, None]
        self.big = ({}, {})                         # price -> resting since
        self.walls = ({}, {})                       # price -> _Wall that was traded
        self.orders, self.trades = [], []
        self.next_id, self.context = first_id, context
        self.tick = None
        self.last = self.looked = None
        self.counts = {'messages': 0, 'snapshots': 0, 'gaps': 0, 'densities': 0, 'reached': 0, 'pulled': 0}
        self.specs = variants(strict)
        self.strict = strict
        self.needs_snapshot = False

    # ------------------------------------------------------------- the book
    def _apply(self, k, levels, ts):
        book, big, best = self.books[k], self.big[k], self.best[k]
        stale = False
        for p, q in levels:
            p, q = float(p), float(q)
            if q:
                book[p] = q
                if p * q >= FLOOR_USD:
                    big.setdefault(p, ts)
                elif p in big:
                    del big[p]
                if best is None or (p > best if k == 0 else p < best):
                    best = p
            else:
                book.pop(p, None)
                big.pop(p, None)
                if p == best:
                    stale = True
        if stale and best not in book:
            best = (max if k == 0 else min)(book) if book else None
        self.best[k] = best

    def message(self, kind, ts, bids, asks):
        c = self.counts
        c['messages'] += 1
        if self.last is not None and ts < self.last:
            return                                  # an older message changes nothing now
        gap = self.last is not None and ts - self.last > GAP_MS
        if self.strict and gap and not self.needs_snapshot:
            c['gaps'] += 1
            self.needs_snapshot = True
            self.orders = [o for o in self.orders if o.trade is not None]
        if self.needs_snapshot and kind != 'snapshot':
            return
        if kind == 'snapshot':
            c['snapshots'] += 1
            kept = [dict(b) for b in self.big]
            for k in (0, 1):
                self.books[k].clear(); self.big[k].clear()
            self.best = [None, None]
            self._apply(0, bids, ts); self._apply(1, asks, ts)
            if not gap and not self.needs_snapshot:
                for k in (0, 1):
                    for p in self.big[k]:
                        self.big[k][p] = min(ts, kept[k].get(p, ts))
            prices = sorted(self.books[0])
            steps = [b - a for a, b in zip(prices, prices[1:])]
            if steps:
                self.tick = round(min(steps), 6)
        else:
            self._apply(0, bids, ts); self._apply(1, asks, ts)
        self.last = ts
        bid, ask = self.best
        if bid is None or ask is None or bid >= ask or self.tick is None:
            return
        if gap or self.needs_snapshot:
            if not self.strict:
                c['gaps'] += 1
            self._close_all(ts, bid, ask, 'GAP')
            self.needs_snapshot = False
            for k in (0, 1):
                self.walls[k].clear()
                for p in self.big[k]:
                    self.big[k][p] = ts
        for k in (0, 1):
            if self.walls[k]:
                self._watch(k, ts)
        if self.orders:
            self._trade(ts, bid, ask)
        if self.looked is None or ts - self.looked >= LOOK_MS:
            self.looked = ts
            for k in (0, 1):
                if self.big[k]:
                    self._look(k, ts, bid, ask)

    def _watch(self, k, ts):
        book, edge = self.books[k], None
        for p, w in list(self.walls[k].items()):
            if book.get(p, 0.0) >= LEFT * w.size:
                continue
            if p not in book:
                # Beyond the recorded levels nothing is known about it.
                if edge is None:
                    edge = min(book) if k == 0 else max(book)
                if (p < edge) if k == 0 else (p > edge):
                    continue
            w.gone = ts
            if not w.filled:
                self.counts['pulled'] += 1
            del self.walls[k][p]

    def _look(self, k, ts, bid, ask):
        """Densities near the best price: arm the variants whose conditions hold."""
        best, book, near = self.best[k], self.books[k], None
        for p, since in self.big[k].items():
            if abs(best - p) > NEAR * best or ts - since < 5000:
                continue
            if near is None:
                near = sum(q for x, q in book.items() if abs(best - x) <= NEAR * best)
            size, wall = book[p], self.walls[k].get(p)
            ratio = size / max(near - size, 1e-9)
            for name, (least, age, tp, kind) in self.specs.items():
                if ratio < least or ts - since < age or wall is not None and name in wall.armed:
                    continue
                if self.strict and any(o.variant == name for o in self.orders):
                    continue
                if wall is None:
                    wall = self.walls[k][p] = _Wall(1 if k == 0 else -1, p, since, size)
                    self.counts['densities'] += 1
                wall.armed.add(name)
                side = wall.side
                price = p + side * self.tick
                if (price >= ask) if side > 0 else (price <= bid):
                    continue
                if kind == 'CONTROL':
                    side = -side
                    price = ask + (bid - price) if k == 0 else bid - (price - ask)
                    if any(abs(x - price) <= .0002 * price for x in self.big[1 - k]):
                        continue
                    stop = (price + side * -self.tick) * (1 - side * STOP)
                else:
                    stop = p * (1 - side * STOP)
                target = (target_price(price, side, MAKER_FEE, MAKER_FEE, tp)
                          if self.strict else price * (1 + side * tp))
                if self.strict:
                    ticks = target / self.tick
                    target = (math.ceil(ticks) if side > 0 else math.floor(ticks)) * self.tick
                self.orders.append(_Order(name, kind, side, price, wall, ts + LATENCY_MS, target, stop))

    # ------------------------------------------------------------- trading
    def _trade(self, ts, bid, ask):
        done = False
        for o in self.orders:
            t, side = o.trade, o.side
            if t is None:
                expired = o.wall.gone is not None and ts >= o.wall.gone + LATENCY_MS or ts - o.active > LIFE_MS
                if self.strict and expired:
                    o.reason, done = 'CANCEL', True
                elif ts >= o.active and ((ask <= o.price) if side > 0 else (bid >= o.price)):
                    self._enter(o, ts)
                elif expired:
                    o.reason, done = 'CANCEL', True
                continue
            out = bid if side > 0 else ask
            if o.leave is not None:
                if ts >= o.leave:
                    self.trades.append(close(t, ts, out, o.reason, False)); done = True
                    t['done'] = True
                continue
            if (out >= o.tp) if side > 0 else (out <= o.tp):
                self.trades.append(close(t, ts, o.tp, 'TP', True)); done = True
                o.reason = 'TP'; t['done'] = True
            elif (out <= o.sl) if side > 0 else (out >= o.sl):
                o.leave, o.reason = ts + LATENCY_MS, 'SL'
            elif o.kind == 'WALL' and o.wall.gone is not None:
                o.leave, o.reason = ts + LATENCY_MS, 'WALL_GONE'
            elif ts - t['entry_time'] >= LIFE_MS:
                o.leave, o.reason = ts + LATENCY_MS, 'TIME'
        if done:
            self.orders = [o for o in self.orders
                           if o.reason != 'CANCEL' and not (o.trade is not None and o.trade.get('done'))]

    def _enter(self, o, ts):
        w = o.wall
        if o.kind != 'CONTROL' and not w.filled:
            w.filled = True
            self.counts['reached'] += 1
        vol, trend = self.context(ts)
        o.trade = {'variant': o.variant, 'level_id': self.next_id, 'timeframe': _bucket(w.price * w.size),
                   'level_type': 'BID' if w.side > 0 else 'ASK', 'level_price': w.price, 'level_start': w.since,
                   'direction': 'LONG' if o.side > 0 else 'SHORT', 'entry_time': ts, 'entry_price': o.price,
                   'notional': POSITION_USD, 'take_profit': o.tp, 'stop_loss': o.sl, 'vol_24h': vol, 'trend_7d': trend}
        self.next_id += 1

    def _close_all(self, ts, bid, ask, reason):
        for o in self.orders:
            if o.trade is not None:
                self.trades.append(close(o.trade, ts, bid if o.side > 0 else ask, reason, False))
        self.orders = []

    def finish(self):
        bid, ask = self.best
        if self.last is not None and bid is not None and ask is not None:
            self._close_all(self.last, bid, ask, 'GAP_LAST_QUOTE' if self.needs_snapshot else 'DAY_END')
        return self.trades


def day_context(hourly, day_ms):
    """Volatility and trend by hour from ``[hour start, close]`` rows of closed hours."""
    c = _Context()
    known, rows = {}, {int(h): float(v) for h, v in hourly}
    for hour in range(day_ms - 169 * HOUR_MS, day_ms + DAY_MS, HOUR_MS):
        # ``closes`` holds the hours before ``hour``; one missing hour leaves the context unknown.
        known[hour] = tuple(c._values())
        if hour not in rows:
            c.closes.clear()
        else:
            c.closes.append(rows[hour])
    return lambda ts: known.get(ts - ts % HOUR_MS, (None, None))


def run_day(lines, day_ms, hourly=(), *, strict=False):
    """Simulate one UTC day of archive lines; returns (trades, counts)."""
    day = DensityDay(day_ms // DAY_MS * 1_000_000 + 1, day_context(hourly, day_ms), strict=strict)
    first = last = None
    for line in lines:
        if len(line) > MAX_LINE:
            raise JournalError('order book line too long')
        d = json.loads(line)
        ts, x = d['ts'], d['data']
        if type(ts) is not int or not day_ms - HOUR_MS <= ts <= day_ms + DAY_MS + HOUR_MS:
            raise JournalError(f'message outside the day: {ts!r}')
        if d['type'] not in ('snapshot', 'delta'):
            raise JournalError(f'unknown message type {d["type"]!r}')
        if first is None:
            if d['type'] != 'snapshot':
                raise JournalError('the day does not start with a snapshot')
            first = ts
        last = ts
        day.message(d['type'], ts, x['b'], x['a'])
    if first is None:
        raise JournalError('empty order book file')
    trades = day.finish()
    if any(not math.isfinite(t['net_pnl']) for t in trades):
        raise JournalError('non-finite result')
    return trades, {**day.counts, 'first_ms': first, 'last_ms': last, 'tick': day.tick}


def day_files(directory):
    """``journal-density-day``: ``day.json`` (schema, symbol, day_ms), ``book.zip`` and ``hourly.csv``
    in; ``trades.csv`` (``TRADE_COLUMNS``) and ``result.json`` out. The zip's CRC is checked on reading."""
    root = Path(directory)
    request = json.loads((root / 'day.json').read_bytes())
    if request.get('schema') != DAY_SCHEMA:
        raise JournalError('unsupported schema')
    symbol, day_ms = request.get('symbol'), request.get('day_ms')
    if type(symbol) is not str or type(day_ms) is not int or day_ms % DAY_MS:
        raise JournalError('symbol and day_ms required')
    with open(root / 'hourly.csv', newline='', encoding='ascii') as f:
        hourly = list(csv.reader(f))
    try:
        with zipfile.ZipFile(root / 'book.zip') as z:
            names = z.namelist()
            if len(names) != 1 or f'_{symbol}_ob' not in names[0]:
                raise JournalError(f'unexpected archive content {names[:3]!r}')
            with z.open(names[0]) as f:
                trades, counts = run_day(io.BufferedReader(f, 1 << 20), day_ms, hourly, strict=True)
    except (zipfile.BadZipFile, zlib.error, EOFError, KeyError, TypeError, ValueError) as exc:
        raise JournalError(f'unreadable order book file: {type(exc).__name__}: {str(exc)[:200]}') from exc
    with open(root / 'trades.csv', 'w', newline='', encoding='ascii') as f:
        csv.writer(f).writerows([['' if t[c] is None else t[c] for c in TRADE_COLUMNS] for t in trades])
    result = {'schema': DAY_RESULT_SCHEMA, 'symbol': symbol, 'day_ms': day_ms, 'strategy_id': STRATEGY[0],
              'strategy_version': STRATEGY[1], 'trades': len(trades), **counts, **AUTHORITY}
    (root / 'result.json').write_text(json.dumps(result, allow_nan=False), encoding='ascii')
