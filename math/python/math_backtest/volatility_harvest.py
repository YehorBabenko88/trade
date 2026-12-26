"""Volatility harvesting over the whole minute history (simulation only).

Two ways of earning from movement without a view on direction:

* ``GRID_*``: around an anchor price ``n`` buy orders below and ``n`` sell
  orders above, one ``step`` apart. Each fill is closed one step back towards
  the anchor, or further where one step does not leave 1 % net. A level whose
  target lies beyond the other end of the grid can never earn that and is left
  out; without any such level no grid starts. When price leaves the grid by one more step, everything is closed
  at a loss and a new grid starts; a grid also ends after 24 hours. The step is
  a multiple of the hourly volatility of the last 24 closed hours. ``CALM``
  grids start only when the last 24 hours moved less than half of what a random
  walk of that volatility moves.
* ``SPIKE_*``: buys a fall (sells a rise) of ``k`` hourly volatilities within
  one minute and waits for half or all of the move to come back, for an hour at
  most. The stop is as far away as the entry was from the previous close. A move
  whose return would not leave 1 % net is not traded.

One-minute candles do not tell the order of events inside a minute, so every
doubt is decided against the trade: a limit order fills only when price went
beyond it, a trade never takes profit in the minute it was entered, and a stop
wins over a profit in the same minute. Limit orders pay the maker fee, stops
and forced exits the taker fee and slippage. Every funding settlement passed is
a cost (``scalp_costs``), whatever the direction.
"""
from __future__ import annotations

import math

from .scalp_costs import FUNDING_BPS_PER_8H, SLIPPAGE_BPS, funding_paid, target_price

MINUTE_MS = 60_000
DAY_MS = 86_400_000
STRATEGY = ('volatility_harvest', '2.0')
POSITION_USD = 100.0
MAKER_FEE, TAKER_FEE = .0002, .00055      # Bybit linear perpetuals, no VIP level
MIN_STEP = .001                           # below 10 bp fees decide the result
GRID_LIFE_MS = DAY_MS
SPIKE_LIFE_MS = 3_600_000


def variants():
    out = {}
    for k, name in ((.25, '025'), (.5, '050'), (1.0, '100')):
        for n in (3, 6):
            out[f'GRID_S{name}_N{n}'] = ('grid', k, n, False)
            out[f'GRID_S{name}_N{n}_CALM'] = ('grid', k, n, True)
    for k, name in ((.75, '075'), (1.0, '100'), (1.5, '150')):
        out[f'SPIKE_K{name}_HALF'] = ('spike', k, .5, False)
        out[f'SPIKE_K{name}_FULL'] = ('spike', k, 1.0, False)
    return out


def close(trade, ts, price, reason, maker, *, entry_fee=MAKER_FEE, funding_bps=0.0):
    """``fees`` holds the fees of both sides and the funding."""
    qty = trade['notional'] / trade['entry_price']
    side = 1 if trade['direction'] == 'LONG' else -1
    gross = side * qty * (price - trade['entry_price'])
    fees = trade['notional'] * entry_fee + qty * price * (MAKER_FEE if maker else TAKER_FEE)
    fees += funding_paid(trade['entry_time'], ts, trade['notional'], funding_bps)
    trade.update(exit_time=ts, exit_price=price, exit_reason=reason, gross_pnl=gross, fees=fees, net_pnl=gross - fees)
    return trade


class _Book:
    """Numbering and closed trades shared by both kinds."""

    def __init__(self, name, raw):
        self.name, self.next_id, self.closed = name, raw.get('next_id', 1), []

    def open(self, rank, side, ts, price, tp, sl, start, context):
        t = {'variant': self.name, 'level_id': self.next_id, 'timeframe': rank,
             'level_type': 'BUY' if side > 0 else 'SELL', 'level_price': price, 'level_start': start,
             'direction': 'LONG' if side > 0 else 'SHORT', 'entry_time': ts, 'entry_price': price,
             'notional': POSITION_USD, 'take_profit': tp, 'stop_loss': sl, 'exit_time': None, 'exit_price': None,
             'exit_reason': None, 'gross_pnl': None, 'fees': None, 'net_pnl': None,
             'vol_24h': context[0], 'trend_7d': context[1]}
        self.next_id += 1
        return t

    def end(self, trade, ts, price, reason, maker):
        if not maker:
            price *= 1 - (1 if trade['direction'] == 'LONG' else -1) * SLIPPAGE_BPS / 1e4
        self.closed.append(close(trade, ts, price, reason, maker, funding_bps=FUNDING_BPS_PER_8H))


def least_target(entry, side, stop, life_ms):
    """The nearest take profit that leaves 1 % after fees, slippage and funding."""
    return target_price(entry, side, MAKER_FEE, MAKER_FEE, exit_adverse_bps=SLIPPAGE_BPS,
                        funding_bps_per_8h=FUNDING_BPS_PER_8H, holding_ms=life_ms, stop=stop)


class Grid(_Book):
    def __init__(self, name, spec, raw=None):
        raw = raw or {}
        super().__init__(name, raw)
        _, self.k, self.n, self.calm = spec
        self.anchor, self.start, self.step = raw.get('anchor'), raw.get('start'), raw.get('step')
        self.trades = {int(i): t for i, t in raw.get('trades', {}).items()}   # -n..-1 bought, 1..n sold
        self._plan()
        self._bounds()

    def dump(self):
        return {'next_id': self.next_id, 'anchor': self.anchor, 'start': self.start, 'step': self.step,
                'trades': {str(i): t for i, t in self.trades.items()}}

    def price(self, i):
        return self.anchor * (1 + i * self.step)

    def _plan(self):
        """Take profit by level, only for levels that can earn enough inside the grid."""
        self.targets = {}
        if self.anchor is None:
            return
        bottom, top = self.price(-self.n - 1), self.price(self.n + 1)
        for i in range(1, self.n + 1):
            up = max(self.price(1 - i), least_target(self.price(-i), 1, bottom, GRID_LIFE_MS))
            down = min(self.price(i - 1), least_target(self.price(i), -1, top, GRID_LIFE_MS))
            if up < top:
                self.targets[-i] = up
            if down > bottom:
                self.targets[i] = down

    def _bounds(self):
        """Nothing can happen while a minute stays inside [low, high]."""
        if self.anchor is None:
            return
        n, t = self.n, self.trades
        self.low = max([self.price(-n - 1), *(self.price(i) for i in self.targets if i < 0 and i not in t),
                        *(t[i]['take_profit'] for i in t if i > 0)])
        self.high = min([self.price(n + 1), *(self.price(i) for i in self.targets if i > 0 and i not in t),
                         *(t[i]['take_profit'] for i in t if i < 0)])

    def minute(self, c, previous, context):
        ts, o, high, low, last = c
        if self.anchor is not None and ts - self.start >= GRID_LIFE_MS:
            for t in self.trades.values():
                self.end(t, ts, o, 'TIME', False)
            self.trades, self.anchor = {}, None
        if self.anchor is None:
            sigma, _, day = context
            if sigma is None or self.calm and abs(day) > .5 * sigma * math.sqrt(24):
                return
            self.anchor, self.start, self.step = o, ts, max(self.k * sigma, MIN_STEP)
            self._plan()
            if not self.targets:
                self.anchor = None
                return
            self._bounds()
        if low >= self.low and high <= self.high:
            return
        n, before = self.n, dict(self.trades)
        bottom, top = self.price(-n - 1), self.price(n + 1)
        for i in range(1, n + 1):
            # An order placed again after its take profit cannot rest where the market is already beyond its price.
            near = (o, o if previous is None else previous)
            for j, hit in ((-i, low < self.price(-i) <= max(near)), (i, high > self.price(i) >= min(near))):
                if hit and j in self.targets and j not in before:
                    self.trades[j] = self.open(f'L{i}', -j, ts, self.price(j), self.targets[j],
                                               bottom if j < 0 else top, self.start, context)
        fell, rose = low <= bottom, high >= top
        for i, t in list(self.trades.items()):
            if i < 0 and fell:
                self.end(t, ts, min(bottom, o), 'SL', False)
            elif i > 0 and rose:
                self.end(t, ts, max(top, o), 'SL', False)
            elif i in before and (high > t['take_profit'] if i < 0 else low < t['take_profit']):
                self.end(t, ts, t['take_profit'], 'TP', True)
            elif fell or rose:
                self.end(t, ts, last, 'END', False)
            else:
                continue
            del self.trades[i]
        if fell or rose:
            self.anchor = None
        else:
            self._bounds()


class Spike(_Book):
    def __init__(self, name, spec, raw=None):
        raw = raw or {}
        super().__init__(name, raw)
        _, self.k, self.back, _ = spec
        self.trades = {int(i): t for i, t in raw.get('trades', {}).items()}

    def dump(self):
        return {'next_id': self.next_id, 'trades': {str(i): t for i, t in self.trades.items()}}

    def minute(self, c, previous, context):
        ts, o, high, low, _ = c
        for side, t in list(self.trades.items()):
            if (low <= t['stop_loss']) if side > 0 else (high >= t['stop_loss']):
                self.end(t, ts, min(t['stop_loss'], o) if side > 0 else max(t['stop_loss'], o), 'SL', False)
            elif ts - t['entry_time'] >= SPIKE_LIFE_MS:
                self.end(t, ts, o, 'TIME', False)
            elif (high > t['take_profit']) if side > 0 else (low < t['take_profit']):
                self.end(t, ts, t['take_profit'], 'TP', True)
            else:
                continue
            del self.trades[side]
        sigma = context[0]
        if previous is None or sigma is None:
            return
        far = max(self.k * sigma, 2 * MIN_STEP)
        if low >= previous * (1 - far) and high <= previous * (1 + far):
            return
        for side in (1, -1):
            price = previous * (1 - side * far)
            if side in self.trades or not (low < price if side > 0 else high > price):
                continue
            stop = previous * (1 - side * 2 * far)
            target = price + self.back * (previous - price)
            if side * (target - least_target(price, side, stop, SPIKE_LIFE_MS)) < 0:
                continue
            t = self.open('1m', side, ts, price, target, stop, ts, context)
            if (low <= stop) if side > 0 else (high >= stop):
                self.end(t, ts, stop, 'SL', False)
            else:
                self.trades[side] = t


def machines(raw=None):
    raw = raw or {}
    return {n: (Grid if s[0] == 'grid' else Spike)(n, s, raw.get(n)) for n, s in variants().items()}
