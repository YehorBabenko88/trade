"""Trade journal of the level strategy over a history of any length.

A ``math.backtest.v1`` job is bounded (rows, bytes, one window) and reports
totals only. The journal answers "when did each variant enter and leave, at
which level, and why" for the whole stored history: ``run_step`` advances the
same engine (``strategies.builtin.legacy_grid``) over the next contiguous
minutes and returns every closed trade, the open ones and the complete engine
state. Steps of any size give exactly the trades of one uninterrupted run
(tested), so new minutes only append.

Each trade carries the market context known when it was entered, computed from
hours that had already closed: ``vol_24h`` (standard deviation of the last 24
hourly log returns) and ``trend_7d`` (log return over the last 168 hours).

``find_patterns`` looks for conditions under which a variant made money after
fees. Discovery uses the older part of the history only; what passes there is
checked once on the newer part. Trades of one week share the same market move,
so the test statistic treats a week as one observation, and both stages are
corrected for the number of conditions tried. A result is research evidence,
never permission to trade.

Not modelled: funding payments, order book depth and slippage beyond a gap at
the open of a minute.
"""
from __future__ import annotations

import math
from collections import deque

from .strategies.builtin.legacy_grid import (BacktestEngine, EngineTrade, Level, LegacyGridStrategy,
                                             MinuteCandle, MultiTimeframeAggregator, _AggBar, legacy_variants)

STEP_SCHEMA = 'math.journal.step.v1'
STEP_RESULT_SCHEMA = 'math.journal.step.result.v1'
STATE_SCHEMA = 'math.journal.state.v1'
PATTERNS_SCHEMA = 'math.journal.patterns.v1'
PATTERNS_RESULT_SCHEMA = 'math.journal.patterns.result.v1'
MINUTE_MS = 60_000
HOUR_MS = 3_600_000
WEEK_MS = 7 * 24 * HOUR_MS
MAX_STEP_MINUTES = 200_000
AUTHORITY = {'trading_authorized': False, 'execution_authority': False, 'qualified': False}

_LEVEL = ('id', 'timeframe', 'level_type', 'price', 'trigger', 'available_at', 'source_start',
          'broken', 'broken_at', 'in_position', 'armed', 'entries')
_TRADE = ('level_id', 'timeframe', 'level_type', 'direction', 'level_price', 'trigger_price', 'source_start',
          'entry_time', 'entry_price', 'quantity', 'take_profit', 'stop_loss', 'entry_fee', 'entry_was_intrabar')


class JournalError(ValueError):
    """Refused journal input."""


class _Context:
    """Volatility and trend from closed hours only."""

    def __init__(self, raw=None):
        raw = raw or {}
        self.hour = raw.get('hour')
        self.close = raw.get('close')
        self.closes = deque(raw.get('closes', ()), maxlen=169)
        self.known = {int(k): v for k, v in raw.get('known', {}).items()}

    def push(self, c):
        hour = c.ts - c.ts % HOUR_MS
        if hour != self.hour:
            if self.hour is not None:
                self.closes.append(self.close)
            self.hour = hour
            self.known[hour] = self._values()
        self.close = c.close

    def _values(self):
        x = self.closes
        vol = trend = None
        if len(x) >= 25:
            tail = list(x)[-25:]
            r = [math.log(b / a) for a, b in zip(tail, tail[1:])]
            m = sum(r) / len(r)
            vol = math.sqrt(sum((v - m) ** 2 for v in r) / (len(r) - 1))
        if len(x) == 169:
            trend = math.log(x[-1] / x[0])
        return [vol, trend]

    def day(self):
        """Log return over the last 24 closed hours."""
        x = self.closes
        return math.log(x[-1] / x[-25]) if len(x) >= 25 else None

    def at(self, ts):
        return self.known.get(ts - ts % HOUR_MS, [None, None])

    def dump(self, entry_times):
        keep = {t - t % HOUR_MS for t in entry_times} | {self.hour}
        return {'hour': self.hour, 'close': self.close, 'closes': list(self.closes),
                'known': {str(k): v for k, v in self.known.items() if k in keep}}


def _dump_engine(e):
    # A level that is neither armed nor in a position never trades again.
    levels = [[getattr(x, f) for f in _LEVEL] for x in e.levels.values()
              if x.in_position or (x.armed and not x.broken)]
    return {'next_id': e._next_level_id, 'levels': levels,
            'open': [[getattr(t, f) for f in _TRADE] for t in e.open_positions.values()]}


def _load_engine(symbol, config, raw):
    import heapq
    e = BacktestEngine(symbol, config)
    if raw is None:
        return e
    e._next_level_id = raw['next_id']
    for values in raw['levels']:
        x = Level(symbol=symbol, **dict(zip(_LEVEL, values, strict=True)))
        e.levels[x.id] = x
        high = x.level_type == 'HIGH'
        if not x.broken:
            heapq.heappush(e._high_break_heap if high else e._low_break_heap,
                           (x.price if high else -x.price, x.id))
            if x.armed and not x.in_position:
                heapq.heappush(e._high_entry_heap if high else e._low_entry_heap,
                               (x.trigger if high else -x.trigger, x.id))
    for values in raw['open']:
        t = EngineTrade(symbol=symbol, **dict(zip(_TRADE, values, strict=True)))
        e.open_positions[t.level_id] = t
        if t.direction == 'LONG':
            heapq.heappush(e._long_tp_heap, (t.take_profit, t.level_id))
            heapq.heappush(e._long_sl_heap, (-t.stop_loss, t.level_id))
        else:
            heapq.heappush(e._short_sl_heap, (t.stop_loss, t.level_id))
            heapq.heappush(e._short_tp_heap, (-t.take_profit, t.level_id))
    return e


def _row(variant, t, context):
    vol, trend = context.at(t.entry_time)
    closed = t.exit_time is not None
    return {'variant': variant, 'level_id': t.level_id, 'timeframe': t.timeframe, 'level_type': t.level_type,
            'level_price': t.level_price, 'level_start': t.source_start, 'direction': t.direction,
            'entry_time': t.entry_time, 'entry_price': t.entry_price, 'notional': t.quantity * t.entry_price,
            'take_profit': t.take_profit,
            'stop_loss': t.stop_loss, 'exit_time': t.exit_time, 'exit_price': t.exit_price,
            'exit_reason': t.exit_reason, 'gross_pnl': t.gross_pnl if closed else None,
            'fees': t.entry_fee + t.exit_fee if closed else None, 'net_pnl': t.net_pnl if closed else None,
            'vol_24h': vol, 'trend_7d': trend}


def _candles(raw, last):
    if type(raw) is not list or not 1 <= len(raw) <= MAX_STEP_MINUTES:
        raise JournalError(f'candles: 1..{MAX_STEP_MINUTES} rows')
    for r in raw:
        t, o, h, l, c = r[0], *(float(v) for v in r[1:5])
        if type(t) is not int or t % MINUTE_MS or (last is not None and t != last + MINUTE_MS):
            raise JournalError(f'candles must be contiguous minutes: {t!r} after {last!r}')
        if not all(math.isfinite(v) and v > 0 for v in (o, h, l, c)) or h < max(o, c, l) or l > min(o, c):
            raise JournalError(f'invalid candle at {t}')
        last = t
        yield MinuteCandle(t, o, h, l, c)


LEGACY_JOURNAL_VERSION = '2.0'


def run_step(request):
    """Advance the journal; ``state`` of the result is the next request's ``state``."""
    if type(request) is not dict or request.get('schema') != STEP_SCHEMA:
        raise JournalError('unsupported schema')
    symbol, state = request.get('symbol'), request.get('state')
    if type(symbol) is not str or not symbol:
        raise JournalError('symbol required')
    configs = legacy_variants()
    identity = [STATE_SCHEMA, LegacyGridStrategy.id, LEGACY_JOURNAL_VERSION, symbol, sorted(configs)]
    if state is not None and state.get('identity') != identity:
        raise JournalError('state belongs to another strategy version or symbol')
    raw = state or {'engines': {}, 'bars': {}, 'last': None}
    engines = {n: _load_engine(symbol, c, raw['engines'].get(n)) for n, c in configs.items()}
    context = _Context(raw.get('context'))
    agg = MultiTimeframeAggregator()
    agg._bars = {tf: _AggBar(tuple(v[0]), *v[1:]) for tf, v in raw['bars'].items()}
    last, count = raw['last'], 0
    for candle in _candles(request.get('candles'), last):
        context.push(candle)
        for seed in agg.push(candle):
            for e in engines.values():
                if seed.level_type in e.config.allowed_level_types:
                    e.add_level(seed)
        for e in engines.values():
            e.process_minute(candle)
        last = candle.ts
        count += 1
    opened = [(n, t) for n, e in engines.items() for t in e.open_positions.values()]
    return {'schema': STEP_RESULT_SCHEMA, 'symbol': symbol, 'strategy_id': LegacyGridStrategy.id,
            'strategy_version': LEGACY_JOURNAL_VERSION, 'minutes': count, 'through': last,
            'closed': [_row(n, t, context) for n, e in engines.items() for t in e.closed_trades],
            'open': [_row(n, t, context) for n, t in opened],
            'state': {'identity': identity, 'last': last,
                      'engines': {n: _dump_engine(e) for n, e in engines.items()},
                      'bars': {tf: [list(b.key), b.start_ts, b.open, b.high, b.low, b.close]
                               for tf, b in agg._bars.items()},
                      'context': context.dump([t.entry_time for _, t in opened])},
            **AUTHORITY}


def run_harvest_step(request):
    """``run_step`` for ``volatility_harvest``: same contract, other strategy."""
    from . import volatility_harvest as vh
    if type(request) is not dict or request.get('schema') != STEP_SCHEMA:
        raise JournalError('unsupported schema')
    symbol, state = request.get('symbol'), request.get('state')
    if type(symbol) is not str or not symbol:
        raise JournalError('symbol required')
    identity = [STATE_SCHEMA, *vh.STRATEGY, symbol, sorted(vh.variants())]
    if state is not None and state.get('identity') != identity:
        raise JournalError('state belongs to another strategy version or symbol')
    raw = state or {'last': None, 'previous': None}
    machines = vh.machines(raw.get('machines'))
    context = _Context(raw.get('context'))
    last, previous, count = raw['last'], raw['previous'], 0
    hour = known = None
    for c in _candles(request.get('candles'), last):
        context.push(c)
        if context.hour != hour:
            hour, known = context.hour, (*context.at(c.ts), context.day())
        row = (c.ts, c.open, c.high, c.low, c.close)
        for m in machines.values():
            m.minute(row, previous, known)
        last, previous = c.ts, c.close
        count += 1
    return {'schema': STEP_RESULT_SCHEMA, 'symbol': symbol, 'strategy_id': vh.STRATEGY[0],
            'strategy_version': vh.STRATEGY[1], 'minutes': count, 'through': last,
            'closed': [t for m in machines.values() for t in m.closed],
            'open': [t for m in machines.values() for t in m.trades.values()],
            'state': {'identity': identity, 'last': last, 'previous': previous,
                      'machines': {n: m.dump() for n, m in machines.items()}, 'context': context.dump(())},
            **AUTHORITY}


STEPS = {LegacyGridStrategy.id: run_step, 'volatility_harvest': run_harvest_step}


# ------------------------------------------------------------- patterns

# Continuous context, cut into thirds at the discovery part's own quantiles.
NUMERIC_FEATURES = ('vol_24h', 'trend_7d', 'funding_rate', 'oi_change_24h', 'taker_imbalance_1h', 'premium_index',
                    'long_short_ratio', 'volume_per_minute', 'trades_per_minute')
DISCOVERY_SHARE = 0.6
FDR = 0.05
MIN_TRADES, MIN_WEEKS = 100, 26           # discovery
MIN_TRADES_VALID, MIN_WEEKS_VALID = 50, 13


def _tail(t):
    """One-sided normal p-value of a t statistic."""
    return 0.5 * math.erfc(t / math.sqrt(2))


def _stats(weeks):
    """Mean net result per trade in bps with a week-clustered t statistic."""
    n = sum(w[0] for w in weeks.values())
    if not n:
        return {'trades': 0, 'weeks': 0, 'net_bps': None, 'gross_bps': None, 'win_rate': None, 't': None, 'p': None}
    net = sum(w[1] for w in weeks.values())
    mean, g = net / n, len(weeks)
    spread = sum((w[1] - mean * w[0]) ** 2 for w in weeks.values())
    t = mean * n / math.sqrt(spread * g / (g - 1)) if g > 1 and spread > 0 else None
    return {'trades': n, 'weeks': g, 'net_bps': mean, 'gross_bps': sum(w[2] for w in weeks.values()) / n,
            'win_rate': sum(w[3] for w in weeks.values()) / n, 't': t, 'p': None if t is None else _tail(t)}


def _passing(cells, level):
    """Benjamini-Hochberg: keys whose p-value survives the number of tests."""
    ranked = sorted((c['p'], k) for k, c in cells.items())
    keep = 0
    for i, (p, _) in enumerate(ranked, 1):
        if p <= level * i / len(ranked):
            keep = i
    return {k for _, k in ranked[:keep]}


PATTERN_COLUMNS = ('variant', 'timeframe', 'direction', 'entry_ms', 'exit_ms', 'net_pnl', 'gross_pnl', 'notional',
                   'vol_24h', 'trend_7d')


def _hourly(raw):
    """{hour start: {feature: value}} of Grid's hourly context, known at that hour."""
    out = {}
    for f, series in (raw or {}).items():
        if f not in NUMERIC_FEATURES:
            raise JournalError(f'unknown hourly feature {f!r}')
        for hour, value in series:
            out.setdefault(hour, {})[f] = value
    return out


def closed_candle_patterns(rows):
    """Associate hourly shape patterns with the first instant the candle is closed."""
    out = {}
    previous = None
    for hour, o, h, l, c in rows:
        if not all(math.isfinite(x) for x in (o, h, l, c)) or not 0 < l <= min(o, c) <= max(o, c) <= h:
            previous = None
            continue
        span, body = h - l, abs(c - o)
        lower, upper = min(o, c) - l, h - max(o, c)
        shapes = []
        if span > 0 and body <= span * 0.1:
            shapes.append('doji')
        elif span > 0 and body <= span * 0.35:
            if lower >= 2 * body and upper <= span * 0.15:
                shapes.append('hammer')
            if upper >= 2 * body and lower <= span * 0.15:
                shapes.append('upper_rejection')
        if previous is not None and hour == previous[0] + HOUR_MS:
            _, po, pc = previous
            if pc < po and c > o and o <= pc and c >= po:
                shapes.append('bullish_engulfing')
            if pc > po and c < o and o >= pc and c <= po:
                shapes.append('bearish_engulfing')
        if shapes:
            out[hour + HOUR_MS] = shapes
        previous = hour, o, c
    return out


def find_patterns(request, rows):
    """Conditions with a positive after-fee result, confirmed on newer data.

    ``rows()`` returns a fresh iterator over closed trades in the order of
    ``PATTERN_COLUMNS`` (numbers, ``None`` for unknown context); it is read
    twice and never held in memory. ``request['hourly']`` maps further features
    to ``[hour start ms, value known at that hour]`` pairs.
    """
    if type(request) is not dict or request.get('schema') != PATTERNS_SCHEMA:
        raise JournalError('unsupported schema')
    hourly = _hourly(request.get('hourly'))
    candle_patterns = closed_candle_patterns(request.get('closed_candles', ()))
    count, first, last = 0, None, None
    minutes = {}
    for r in rows():
        t = r[3]
        count += 1
        first = t if first is None or t < first else first
        last = t if last is None or t > last else last
        minutes.setdefault(t, (r[8], r[9]))
    base = {'schema': PATTERNS_RESULT_SCHEMA, 'trades': count, **AUTHORITY}
    if not count:
        return {**base, 'first_time': None, 'last_time': None, 'split_time': None, 'cuts': {}, 'tested': 0,
                'discovered': 0, 'confirmed': 0, 'variants': [], 'patterns': []}
    split = first + int((last - first) * DISCOVERY_SHARE)

    def numeric(t, vol, trend):
        known = hourly.get(t - t % HOUR_MS, {})
        return (('vol_24h', vol), ('trend_7d', trend), *((f, known.get(f)) for f in NUMERIC_FEATURES[2:]))

    # Thirds of each feature, one value per entry minute of the older part.
    samples = {f: [] for f in NUMERIC_FEATURES}
    for t, (vol, trend) in minutes.items():
        if t < split:
            for f, v in numeric(t, vol, trend):
                if v is not None:
                    samples[f].append(v)
    del minutes
    cuts = {}
    for f, v in samples.items():
        v.sort()
        if len(v) >= 30 and v[0] < v[-1]:
            cuts[f] = (v[len(v) // 3], v[2 * len(v) // 3])
    del samples

    parts = ({}, {})
    memo = {}
    for variant, tf, direction, t, exit_ms, net, gross, notional, vol, trend in rows():
        # A trade open across the split belongs to neither part.
        if t >= split:
            cells = parts[1]
        elif exit_ms < split:
            cells = parts[0]
        else:
            continue
        shared = memo.get(t)
        if shared is None:
            hour, day = t % (24 * HOUR_MS) // HOUR_MS, (t // (24 * HOUR_MS) + 3) % 7   # day 0 = Monday
            shared = [('hour_utc', f'{hour // 4 * 4:02d}-{hour // 4 * 4 + 4:02d}'),
                      ('weekend', 'yes' if day >= 5 else 'no')]
            shared.extend(('candle_1h', shape) for shape in candle_patterns.get(t - t % HOUR_MS, ()))
            for f, v in numeric(t, vol, trend):
                if v is not None and f in cuts:
                    lo, hi = cuts[f]
                    # Funding sits at its base rate for a third of the time and longer: both
                    # cuts are then this one value, which is the middle by itself.
                    low = v < lo if lo == hi else v <= lo
                    shared.append((f, 'low' if low else 'high' if v > hi else 'mid'))
            if len(memo) > 50_000:
                memo.clear()
            memo[t] = shared
        week, net, gross = t // WEEK_MS, 1e4 * net / notional, 1e4 * gross / notional
        level, side = ('level', tf), ('direction', direction)
        keys = [(variant,), (variant, level), (variant, side), (variant, level, side)]
        for c in shared:
            keys.append((variant, c)); keys.append((variant, level, c))
        for k in keys:
            weeks = cells.get(k)
            if weeks is None:
                weeks = cells[k] = {}
            w = weeks.get(week)
            if w is None:
                w = weeks[week] = [0, 0.0, 0.0, 0]
            w[0] += 1; w[1] += net; w[2] += gross; w[3] += net > 0

    before, after = ({k: _stats(w) for k, w in cells.items()} for cells in parts)
    tested = {k: s for k, s in before.items()
              if s['trades'] >= MIN_TRADES and s['weeks'] >= MIN_WEEKS and s['p'] is not None}
    found = _passing(tested, FDR) if tested else set()
    second = {k: after[k] for k in found if k in after and after[k]['p'] is not None
              and after[k]['trades'] >= MIN_TRADES_VALID and after[k]['weeks'] >= MIN_WEEKS_VALID}
    # One look per discovered condition, Bonferroni over all of them.
    confirmed = {k for k, s in second.items() if s['p'] <= FDR / len(found)}
    empty = _stats({})

    def public(k):
        return {'variant': k[0], 'conditions': {a: b for a, b in k[1:]}, 'discovery': before.get(k, empty),
                'validation': after.get(k, empty), 'discovered': k in found, 'confirmed': k in confirmed}

    ranked = sorted(tested, key=lambda k: (k not in confirmed, k not in found, tested[k]['p'], str(k)))
    return {**base, 'first_time': first, 'last_time': last, 'split_time': split,
            'cuts': {f: list(c) for f, c in cuts.items()}, 'tested': len(tested), 'discovered': len(found),
            'confirmed': len(confirmed),
            'variants': [public(k) for k in sorted({k for k in {**before, **after} if len(k) == 1})],
            'patterns': [public(k) for k in ranked[:200]]}


# ------------------------------------------------------------ files

TRADE_COLUMNS = ('variant', 'level_id', 'timeframe', 'level_type', 'level_price', 'level_start', 'direction',
                 'entry_time', 'entry_price', 'notional', 'take_profit', 'stop_loss', 'exit_time', 'exit_price',
                 'exit_reason', 'gross_pnl', 'fees', 'net_pnl', 'vol_24h', 'trend_7d')


def step_files(directory):
    """``journal-step``: ``step.json``, ``candles.csv`` (t,o,h,l,c) and an optional
    ``state.in`` in; ``trades.csv`` (``TRADE_COLUMNS``, open trades have no exit),
    ``state.out`` and ``result.json`` out. Millions of rows never pass through JSON."""
    import csv
    import json
    import zlib
    from pathlib import Path
    root = Path(directory)
    request = json.loads((root / 'step.json').read_bytes())
    strategy = request.get('strategy', LegacyGridStrategy.id)
    with open(root / 'candles.csv', newline='', encoding='ascii') as f:
        if strategy == 'poc_reversion':
            request['candles'] = [[int(r[0]), *r[1:]] for r in csv.reader(f)]
        else:
            request['candles'] = [[int(r[0]), *map(float, r[1:5])] for r in csv.reader(f)]
    state = root / 'state.in'
    request['state'] = json.loads(zlib.decompress(state.read_bytes())) if state.exists() else None
    if strategy == 'poc_reversion':
        from .poc_reversion import run_step as step
    else:
        step = STEPS.get(strategy)
    if step is None:
        raise JournalError('unknown strategy')
    result = step(request)
    with open(root / 'trades.csv', 'w', newline='', encoding='ascii') as f:
        out = csv.writer(f)
        for part in ('closed', 'open'):
            out.writerows([['' if r[c] is None else r[c] for c in TRADE_COLUMNS] for r in result[part]])
    (root / 'state.out').write_bytes(zlib.compress(
        json.dumps(result.pop('state'), separators=(',', ':'), allow_nan=False).encode('ascii')))
    summary = {**result, 'closed': len(result['closed']), 'open': len(result['open'])}
    (root / 'result.json').write_text(json.dumps(summary, allow_nan=False), encoding='ascii')


def pattern_files(directory):
    """``journal-patterns``: ``patterns.json`` and ``trades.csv`` (``PATTERN_COLUMNS``) in, ``result.json`` out."""
    import csv
    import json
    from pathlib import Path
    root = Path(directory)

    def rows():
        with open(root / 'trades.csv', newline='', encoding='ascii') as f:
            for v, tf, d, *ms, net, gross, notional, vol, trend in csv.reader(f):
                yield (v, tf, d, int(ms[0]), int(ms[1]), float(net), float(gross), float(notional),
                       float(vol) if vol else None, float(trend) if trend else None)
    result = find_patterns(json.loads((root / 'patterns.json').read_bytes()), rows)
    (root / 'result.json').write_text(json.dumps(result, allow_nan=False), encoding='ascii')
