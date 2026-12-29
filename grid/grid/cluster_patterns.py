"""Footprint patterns on the bars of ``grid.cluster_bars``.

``detect(bars, i, days)`` names what bar ``i`` shows, using only bars up to and
including it and finished UTC days before it. A pattern is therefore known at the
close of its bar (``bars[i].end``), never earlier. The function keeps no state:
the last ``WINDOW`` bars and ``DAYS`` days decide, so history and live agree.

Direction: +1 speaks for a rise, -1 for a fall. The names and thresholds were
written down before any return was measured (thresholds of size only from how
often a pattern occurs); ``docs/CLUSTER-HISTORY.md`` has the results.

stacked_imbalance   3+ neighbouring levels where one side took >= 3x the other (diagonally)
absorption          strong aggression at an extreme that did not move the close there
exhaustion          a new extreme on fading volume: each level towards it traded less
unfinished_auction  a new extreme that still traded heavily: the price tends to come back to it
delta_divergence    a new extreme of the price, not of the cumulative delta
delta_reversal      the bar's delta went far one way and closed far on the other side
initiative          extreme delta, and the close at the extreme with it
effort_no_result    large volume, small range: the aggressive side was held
poc_migration       the point of control moved the same way three bars in a row
poc_at_extreme      most volume at one end of the bar, the close at the other
trapped             the bar after a strong one closed beyond its far end
big_trades          unusual net volume of single trades of 100,000 USD and more
value_breakout      first close outside yesterday's value area, delta with it
value_return        close back inside yesterday's value area
naked_poc           first touch of an earlier day's point of control since that day
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .cluster_bars import profile

RULES_VERSION = 1
WINDOW = 50                 # bars before the bar that say what is usual
LEAST = 20
DAYS = 30                   # finished days whose POC may still be naked
PATTERNS = ("stacked_imbalance", "absorption", "exhaustion", "unfinished_auction", "delta_divergence", "delta_reversal",
            "initiative", "effort_no_result", "poc_migration", "poc_at_extreme", "trapped", "big_trades",
            "value_breakout", "value_return", "naked_poc")

RATIO = 3.0
STACK = 3


@dataclass(frozen=True)
class Event:
    pattern: str
    direction: int
    price: float
    strength: float
    features: dict = field(default_factory=dict)


def levels(bar):
    """(poc, val, vah) prices: the middle of the POC's level and the outer edges of the value area."""
    p = profile(bar.buys, bar.sells)
    if p is None:
        return None
    k, lo, hi = p
    return (bar.first + k + .5) * bar.step, (bar.first + lo) * bar.step, (bar.first + hi + 1) * bar.step


def stacks(bar):
    """[(direction, low price, high price, levels)] of stacked diagonal imbalances."""
    n = len(bar.buys)
    if n < STACK:
        return []
    least = .5 * (bar.buy + bar.sell) / n
    out = []
    for side in (1, -1):
        run = 0
        for i in range(n + 1):
            if i == n:
                hit = False
            elif side > 0:
                hit = i > 0 and bar.buys[i] >= least and bar.buys[i] >= RATIO * bar.sells[i - 1]
            else:
                hit = i < n - 1 and bar.sells[i] >= least and bar.sells[i] >= RATIO * bar.buys[i + 1]
            if hit:
                run += 1
                continue
            if run >= STACK:
                out.append((side, (bar.first + i - run) * bar.step, (bar.first + i) * bar.step, run))
            run = 0
    return out


def _mean(x):
    return math.fsum(x) / len(x)


def _rms(x):
    return math.sqrt(math.fsum(v * v for v in x) / len(x))


def detect(bars, i, days=()):
    """Events of ``bars[i]``. ``days``: finished 1d bars before the bar's day, oldest first."""
    b = bars[i]
    past = bars[max(0, i - WINDOW):i]
    vol, delta, rng = b.buy + b.sell, b.buy - b.sell, b.high - b.low
    if not b.complete or len(past) < LEAST or vol <= 0 or rng <= 0:
        return []
    out = []
    width = b.end - b.t
    joined = lambda n: i >= n and bars[i - n].t == b.t - n * width      # no hole in the last n bars
    past_vol, past_delta = [x.buy + x.sell for x in past], [x.buy - x.sell for x in past]
    mean_vol, usual_delta = _mean(past_vol), _rms(past_delta)
    mean_range = _mean([x.high - x.low for x in past])
    if mean_vol <= 0 or usual_delta <= 0 or mean_range <= 0:
        return []
    v, d, close_at = vol / mean_vol, delta / usual_delta, (b.close - b.low) / rng
    total = [x + y for x, y in zip(b.buys, b.sells)]
    n = len(total)
    add = lambda *a, **f: out.append(Event(*a, f))

    for side, lo, hi, run in stacks(b):
        add("stacked_imbalance", side, lo if side > 0 else hi, float(run), lo=lo, hi=hi, levels=run)

    third = max(1, n // 3)
    if v >= 1.5:
        low_sell = math.fsum(b.sells[:third]) - math.fsum(b.buys[:third])
        high_buy = math.fsum(b.buys[-third:]) - math.fsum(b.sells[-third:])
        if low_sell >= usual_delta and close_at >= .6:
            add("absorption", 1, b.low, low_sell / usual_delta, volume=v)
        if high_buy >= usual_delta and close_at <= .4:
            add("absorption", -1, b.high, high_buy / usual_delta, volume=v)

    recent = past[-LEAST:]
    top, bottom = max(x.high for x in recent), min(x.low for x in recent)
    level_mean = vol / n
    if n >= 6:
        for side, new, edge, price in ((-1, b.high > top, total[::-1][:4], b.high), (1, b.low < bottom, total[:4], b.low)):
            if not new:
                continue
            if edge[0] < edge[1] < edge[2] < edge[3] and edge[0] <= .2 * level_mean:
                add("exhaustion", side, price, level_mean / max(edge[0], level_mean * 1e-3))
            elif edge[0] >= level_mean:
                add("unfinished_auction", -side, price, edge[0] / level_mean)

    # Cumulative delta from the bar of the previous extreme to this one.
    for side, new, pick in ((-1, b.high > top, lambda k: recent[k].high), (1, b.low < bottom, lambda k: -recent[k].low)):
        if new:
            k = max(range(len(recent)), key=pick)
            moved = math.fsum(x.buy - x.sell for x in recent[k + 1:]) + delta
            if len(recent) - k >= 3 and moved * side >= usual_delta:
                add("delta_divergence", side, b.high if side < 0 else b.low, abs(moved) / usual_delta, bars=len(recent) - k)

    if b.delta_low is not None:
        if b.delta_low <= -usual_delta and delta >= .5 * usual_delta:
            add("delta_reversal", 1, b.low, (delta - b.delta_low) / usual_delta)
        if b.delta_high >= usual_delta and delta <= -.5 * usual_delta:
            add("delta_reversal", -1, b.high, (b.delta_high - delta) / usual_delta)

    if d >= 2.5 and close_at >= .8:
        add("initiative", 1, b.close, d, volume=v)
    if d <= -2.5 and close_at <= .2:
        add("initiative", -1, b.close, -d, volume=v)
    if v >= 2 and rng <= .8 * mean_range and abs(d) >= 1:
        add("effort_no_result", -1 if d > 0 else 1, b.high if d > 0 else b.low, v, delta=d, range=rng / mean_range)

    here = levels(b)
    if joined(3):
        pocs = [levels(x) for x in bars[i - 3:i]]
        if all(pocs):
            p = [x[0] for x in pocs] + [here[0]]
            steps = [y - x for x, y in zip(p, p[1:])]
            earlier = levels(bars[i - 4]) if joined(4) else None
            for side in (1, -1):
                # Once per run: the step before the three was not in the same direction.
                if all(s * side > 0 for s in steps) and not (earlier and (p[0] - earlier[0]) * side > 0):
                    add("poc_migration", side, here[0], abs(p[3] - p[0]) / mean_range)
    if v >= 1.5 and n >= 6:
        at = (here[0] - b.low) / rng
        if at <= .25 and close_at >= .75:
            add("poc_at_extreme", 1, here[0], v)
        if at >= .75 and close_at <= .25:
            add("poc_at_extreme", -1, here[0], v)

    if joined(1):
        a = bars[i - 1]
        strong = (a.buy - a.sell) / usual_delta
        if strong >= 1.5 and a.close > a.open and b.close < a.low:
            add("trapped", -1, a.high, strong)
        if strong <= -1.5 and a.close < a.open and b.close > a.high:
            add("trapped", 1, a.low, -strong)

    known = [x.big_buy - x.big_sell for x in past if x.big_buy is not None]
    if b.big_buy is not None and len(known) >= LEAST:
        usual, net = _rms(known), b.big_buy - b.big_sell
        if usual > 0 and abs(net) >= 2.5 * usual:
            add("big_trades", 1 if net > 0 else -1, b.close, abs(net) / usual, usd=round(net * b.close))

    day = 86_400_000
    if width < day and days and b.t // day * day == days[-1].end and joined(1):
        area = levels(days[-1])
        before = bars[i - 1].close
        if area:
            _, val, vah = area
            inside, now_in = val <= before <= vah, val <= b.close <= vah
            if inside and b.close > vah and delta > 0:
                add("value_breakout", 1, vah, (b.close - vah) / mean_range)
            if inside and b.close < val and delta < 0:
                add("value_breakout", -1, val, (val - b.close) / mean_range)
            if now_in and before > vah:
                add("value_return", -1, vah, (vah - b.close) / mean_range)
            if now_in and before < val:
                add("value_return", 1, val, (b.close - val) / mean_range)
        today = [x for x in bars[max(0, i - 288):i] if x.t >= days[-1].end]
        if not today or today[0].t == days[-1].end:
            hi = max((x.high for x in today), default=-math.inf)
            lo = min((x.low for x in today), default=math.inf)
            for k in range(len(days) - 1, max(-1, len(days) - 1 - DAYS), -1):
                p = levels(days[k])
                if p and b.low <= p[0] <= b.high and not lo <= p[0] <= hi and before != p[0]:
                    add("naked_poc", 1 if before > p[0] else -1, p[0], float(len(days) - k), age_days=len(days) - k)
                hi, lo = max(hi, days[k].high), min(lo, days[k].low)
    return out
