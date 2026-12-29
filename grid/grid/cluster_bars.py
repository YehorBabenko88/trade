"""Cluster (footprint) bars on a price step that means something.

A footprint on the instrument's tick (0.10 USD for BTCUSDT) has hundreds of
almost empty levels per bar: three neighbouring ticks "out of balance" are
noise. Here a level is about one basis point of price on 5m and a fixed multiple
of that on higher timeframes, so every bar has some ten to forty levels and the
bars of all timeframes and years are comparable.

Pure functions, no database and no clock. One UTC day is built at a time:

* ``from_trades``: Bybit's public trade file (``trade-history/<SYMBOL>/<DAY>.gz``).
  Knows everything, including large single trades and the path of the
  cumulative delta inside the bar;
* ``from_cells``: stored price cells (``footprint_1m`` for recent days,
  ``footprint_profile_1h`` for 2020-2022, where nothing finer than an hour was
  kept). Large trades and the delta path are unknown there: ``None``, never 0.

The step comes from the first price of the UTC day, so it is known before every
bar it is used for and does not change within the day.
"""
from __future__ import annotations

import gzip
import math
from dataclasses import dataclass, field

MIN_MS = 60_000
DAY_MS = 86_400_000
TIMEFRAMES = {"5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}
STEP_MULT = {"5m": 1, "15m": 2, "1h": 5, "4h": 10, "1d": 20}
BASE_BPS = 1.0
BIG_TRADE_USD = 100_000.0
VALUE_AREA = 0.7
MAX_LEVELS = 4000


def nice_step(price, bps=BASE_BPS):
    """1, 2 or 5 times a power of ten, the nearest (in ratio) to ``bps`` of ``price``."""
    if not (isinstance(price, (int, float)) and math.isfinite(price) and price > 0):
        raise ValueError("invalid price")
    raw = price * bps / 1e4
    power = math.floor(math.log10(raw))
    return min((m * 10.0 ** p for p in (power, power + 1) for m in (1, 2, 5)), key=lambda x: abs(math.log(x / raw)))


@dataclass
class Bar:
    tf: str
    t: int                              # open time, ms
    step: float
    open: float
    high: float
    low: float
    close: float
    first: int                          # level index of buys[0]: its price is first * step
    buys: list = field(default_factory=list)
    sells: list = field(default_factory=list)
    trades: int = 0
    delta_high: float | None = None     # extremes of the cumulative delta inside the bar
    delta_low: float | None = None
    big_buy: float | None = None        # volume of single trades of at least BIG_TRADE_USD
    big_sell: float | None = None
    minutes: int = 0                    # minutes with data the bar was built from
    complete: bool = True
    source: str = "trades"

    @property
    def end(self):
        return self.t + TIMEFRAMES[self.tf] * MIN_MS

    @property
    def buy(self):
        return math.fsum(self.buys)

    @property
    def sell(self):
        return math.fsum(self.sells)


def profile(buys, sells, share=VALUE_AREA):
    """Indexes (poc, low, high) of the point of control and the value area.

    The largest volume, the lowest price on a tie; the area grows towards the
    larger neighbour, upwards on a tie (as Terminan's curtain draws it)."""
    vol = [b + s for b, s in zip(buys, sells)]
    total = math.fsum(vol)
    if not total > 0:
        return None
    poc = max(range(len(vol)), key=lambda i: (vol[i], -i))
    lo = hi = poc
    acc = vol[poc]
    while acc < share * total - 1e-12 and (lo > 0 or hi < len(vol) - 1):
        up = vol[hi + 1] if hi < len(vol) - 1 else -1.0
        down = vol[lo - 1] if lo > 0 else -1.0
        if up >= down:
            hi += 1
            acc += up
        else:
            lo -= 1
            acc += down
    return poc, lo, hi


def _dense(cells):
    lo, hi = min(cells), max(cells)
    if hi - lo + 1 > MAX_LEVELS:
        raise ValueError("too many cluster levels")
    buys, sells = [0.0] * (hi - lo + 1), [0.0] * (hi - lo + 1)
    for k, (b, s) in cells.items():
        buys[k - lo] += b
        sells[k - lo] += s
    return lo, buys, sells


def combine(bars, tf, base_step):
    """One bar of ``tf`` from the consecutive finer bars inside it."""
    step = base_step * STEP_MULT[tf]
    width = TIMEFRAMES[tf] * MIN_MS
    cells = {}
    path_known = all(b.delta_high is not None for b in bars)
    big_known = all(b.big_buy is not None for b in bars)
    run, high, low = 0.0, -math.inf, math.inf
    for b in bars:
        mult = round(step / b.step)
        for i, (x, y) in enumerate(zip(b.buys, b.sells)):
            if x or y:
                c = cells.setdefault((b.first + i) // mult, [0.0, 0.0])
                c[0] += x
                c[1] += y
        if path_known:
            high, low = max(high, run + b.delta_high), min(low, run + b.delta_low)
            run += b.buy - b.sell
    first, buys, sells = _dense(cells)
    return Bar(tf, bars[0].t // width * width, step, bars[0].open, max(b.high for b in bars), min(b.low for b in bars),
               bars[-1].close, first, buys, sells, sum(b.trades for b in bars),
               high if path_known else None, low if path_known else None,
               math.fsum(b.big_buy for b in bars) if big_known else None,
               math.fsum(b.big_sell for b in bars) if big_known else None,
               sum(b.minutes for b in bars), all(b.complete for b in bars), bars[0].source)


def roll_up(bars, base_step, base_tf):
    """``{tf: [bars]}``: the given bars and every higher timeframe made of them."""
    out = {base_tf: bars}
    for tf, minutes in TIMEFRAMES.items():
        if minutes <= TIMEFRAMES[base_tf]:
            continue
        groups = {}
        for b in bars:
            groups.setdefault(b.t // (minutes * MIN_MS), []).append(b)
        out[tf] = [combine(g, tf, base_step) for _, g in sorted(groups.items())]
    return out


def read_trades(path):
    """``[(t_ms, price, size, is_buy)]`` in time order. The same rows Grid's own
    archive reader keeps: trades without volume (rounded down in 2020) are dropped."""
    out, seen_backwards, last = [], False, -1.0
    with gzip.open(path, "rt", encoding="ascii", newline="") as f:
        names = [x.strip().lower() for x in f.readline().rstrip("\r\n").split(",")]
        ti, si, qi, pi = (names.index(x) for x in ("timestamp", "side", "size", "price"))
        for line in f:
            row = line.split(",")
            q = float(row[qi])
            if q == 0:
                continue
            t, p, side = float(row[ti]), float(row[pi]), row[si]
            if not (q > 0 and p > 0) or side not in ("Buy", "Sell"):
                raise ValueError("invalid archive trade")
            if t < last:
                seen_backwards = True
            last = t
            out.append((t, p, q, side == "Buy"))
    if not out:
        raise ValueError("archive day without trades")
    if seen_backwards:
        if out[0][0] > out[-1][0]:
            out.reverse()               # some old files run from the newest trade to the oldest
        out.sort(key=lambda x: x[0])    # stable: equal times keep their order
    k = 1e3 if out[0][0] < 1e11 else 1.0
    return [(t * k, p, q, b) for t, p, q, b in out]


def from_trades(trades, day_ms):
    """All timeframes of the UTC day ``day_ms`` from its trades in time order."""
    step = nice_step(trades[0][1])
    width = 5 * MIN_MS
    bars, cells, cur = [], None, None
    slot = None
    delta = dh = dl = bb = bs = 0.0
    n = 0
    o = h = low = c = 0.0
    minutes = set()

    def close():
        first, buys, sells = _dense(cells)
        bars.append(Bar("5m", slot * width, step, o, h, low, c, first, buys, sells, n, dh, dl, bb, bs, len(minutes)))

    inv = 1.0 / step
    for t, p, q, buy in trades:
        cur = int(t // width)
        if cur != slot:
            if slot is not None:
                close()
            slot, cells, n = cur, {}, 0
            delta = bb = bs = 0.0
            dh, dl = -math.inf, math.inf
            o = h = low = p
            minutes = set()
        if p > h:
            h = p
        elif p < low:
            low = p
        c = p
        n += 1
        minutes.add(int(t // MIN_MS))
        k = math.floor(p * inv + 1e-7)
        cell = cells.get(k)
        if cell is None:
            cell = cells[k] = [0.0, 0.0]
        if buy:
            cell[0] += q
            delta += q
            if p * q >= BIG_TRADE_USD:
                bb += q
        else:
            cell[1] += q
            delta -= q
            if p * q >= BIG_TRADE_USD:
                bs += q
        if delta > dh:
            dh = delta
        if delta < dl:
            dl = delta
    close()
    if bars[0].t < day_ms or bars[-1].t >= day_ms + DAY_MS:
        raise ValueError("trades outside their day")
    return roll_up(bars, step, "5m")


def from_cells(cells, candles, step, base_tf, source, now_ms=None):
    """Bars from stored price cells and minute candles of one UTC day (or a part of it).

    ``cells``: ``(t_ms, price, buy, sell)``, ``t_ms`` a minute or an hour start.
    ``candles``: ``(t_ms, open, high, low, close, trades, good)`` per minute.
    A bar is ``complete`` when it is closed and every one of its minutes is a good
    candle. ``now_ms``: bars ending later are left out."""
    width = TIMEFRAMES[base_tf] * MIN_MS
    price, minutes = {}, {}
    for t, p, b, s in cells:
        if b + s > 0:
            c = price.setdefault(t // width, {}).setdefault(math.floor(p / step + 1e-7), [0.0, 0.0])
            c[0] += b
            c[1] += s
    for row in candles:
        minutes.setdefault(row[0] // width, []).append(row)
    bars = []
    mult = STEP_MULT[base_tf]
    for slot in sorted(price):
        rows = sorted(minutes.get(slot, ()))
        if not rows or (now_ms is not None and (slot + 1) * width > now_ms):
            continue
        grouped = {}
        for k, (b, s) in price[slot].items():
            c = grouped.setdefault(k // mult, [0.0, 0.0])
            c[0] += b
            c[1] += s
        first, buys, sells = _dense(grouped)
        bars.append(Bar(base_tf, slot * width, step * mult, rows[0][1], max(r[2] for r in rows), min(r[3] for r in rows), rows[-1][4],
                        first, buys, sells, sum(r[5] for r in rows), minutes=len(rows),
                        complete=len(rows) == TIMEFRAMES[base_tf] and all(r[6] for r in rows), source=source))
    out = roll_up(bars, step, base_tf) if bars else {}
    for tf, found in out.items():
        need = TIMEFRAMES[tf] * MIN_MS
        if now_ms is not None:
            found[:] = [b for b in found if b.t + need <= now_ms]
        for b in found:
            b.complete = b.complete and b.minutes == TIMEFRAMES[tf]
    return out
