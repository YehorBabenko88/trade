"""Causal reversion to the POC of a closed trade-derived minute."""
from __future__ import annotations

from bisect import bisect_left, bisect_right, insort
from collections import deque
import math

from .journal import AUTHORITY, MINUTE_MS, STEP_RESULT_SCHEMA, STEP_SCHEMA, JournalError, _candles
from .scalp_costs import FUNDING_BPS_PER_8H, SLIPPAGE_BPS, target_price
from .volatility_harvest import MAKER_FEE, POSITION_USD, TAKER_FEE, close

STRATEGY = ("poc_reversion", "2.0")
VARIANTS = ("ALL", "FLOW")
LEVEL_LIFE = 7 * 24 * 60 * MINUTE_MS
TRADE_LIFE = 30 * MINUTE_MS
STOP = .005
SLIPPAGE = SLIPPAGE_BPS / 1e4


class Levels:
    def __init__(self, rows=()):
        self.expiry = deque((stamp, p) for stamp, p in rows)
        self.stamps = {p: stamp for stamp, p in self.expiry}
        self.prices = sorted(self.stamps)

    def expire(self, now):
        while self.expiry and self.expiry[0][0] <= now - LEVEL_LIFE:
            stamp, p = self.expiry.popleft()
            if self.stamps.get(p) == stamp:
                del self.stamps[p]
                self.prices.pop(bisect_left(self.prices, p))

    def touch(self, lo, hi):
        first, end = bisect_left(self.prices, lo), bisect_right(self.prices, hi)
        for price in self.prices[first:end]:
            del self.stamps[price]
        del self.prices[first:end]

    def add(self, stamp, price):
        if price not in self.stamps:
            insort(self.prices, price)
            self.stamps[price] = stamp
            self.expiry.append((stamp, price))

    def target(self, entry, side):
        threshold = target_price(entry, side, TAKER_FEE, MAKER_FEE, exit_adverse_bps=SLIPPAGE_BPS,
                                 funding_bps_per_8h=FUNDING_BPS_PER_8H, holding_ms=TRADE_LIFE,
                                 stop=entry * (1 - side * STOP))
        index = (bisect_left(self.prices, threshold) if side > 0
                 else bisect_right(self.prices, threshold) - 1)
        return self.prices[index] if 0 <= index < len(self.prices) else None

    def dump(self):
        return [(stamp, p) for stamp, p in self.expiry if self.stamps.get(p) == stamp]


def _entry(levels, name, stamp, price, flow):
    eligible = []
    for side in (1, -1):
        if name == "FLOW" and side * flow < .15:
            continue
        fill = price * (1 + side * SLIPPAGE)
        target = levels.target(fill, side)
        if target is not None:
            eligible.append((abs(target / fill - 1), side, fill, target))
    if not eligible:
        return None
    _, side, fill, target = min(eligible)
    level_stamp = levels.stamps[target]
    return {"variant": name, "level_id": level_stamp // MINUTE_MS, "timeframe": "1m",
            "level_type": "POC", "level_price": target, "level_start": level_stamp,
            "direction": "LONG" if side > 0 else "SHORT", "entry_time": stamp, "entry_price": fill,
            "notional": POSITION_USD, "take_profit": target, "stop_loss": fill * (1 - side * STOP),
            "exit_time": None, "exit_price": None, "exit_reason": None, "gross_pnl": None,
            "fees": None, "net_pnl": None, "vol_24h": None, "trend_7d": None}


def _exit(trade, candle, after_gap):
    ts, o, h, low = candle.ts, candle.open, candle.high, candle.low
    side = 1 if trade["direction"] == "LONG" else -1
    stop, tp = trade["stop_loss"], trade["take_profit"]
    if after_gap:
        price, reason = o, "GAP"
    elif (low <= stop if side > 0 else h >= stop):
        price, reason = (min(o, stop) if side > 0 else max(o, stop)), "SL"
    elif ts - trade["entry_time"] >= TRADE_LIFE:
        price, reason = o, "TIME"
    elif ts > trade["entry_time"] and (h > tp if side > 0 else low < tp):
        return close(trade, ts, tp, "TP", True, entry_fee=TAKER_FEE, funding_bps=FUNDING_BPS_PER_8H)
    else:
        return None
    return close(trade, ts, price * (1 - side * SLIPPAGE), reason, False, entry_fee=TAKER_FEE,
                 funding_bps=FUNDING_BPS_PER_8H)


def run_step(request):
    symbol, state = request.get("symbol"), request.get("state")
    if request.get("schema") != STEP_SCHEMA or type(symbol) is not str or not symbol:
        raise JournalError("invalid POC journal request")
    identity = [*STRATEGY, symbol]
    if state is not None and state.get("identity") != identity:
        raise JournalError("state belongs to another POC journal")
    state = state or {}
    levels = Levels(state.get("levels", ()))
    opened = {name: dict(t) for name, t in state.get("open", {}).items()}
    last, previous, flow = state.get("last"), state.get("previous"), state.get("flow", 0)
    closed, observed, missing = [], 0, 0
    for row in request["candles"]:
        stamp, status = row[0], row[5]
        if type(stamp) is not int or stamp % MINUTE_MS or last is not None and stamp != last + MINUTE_MS:
            raise JournalError("POC rows must be contiguous UTC minutes")
        last = stamp
        if status == "missing":
            levels, previous, flow = Levels(), None, 0
            missing += 1
            continue
        if status == "quiet":
            levels.expire(stamp)
            flow = 0
            observed += 1
            continue
        if status != "bar":
            raise JournalError("invalid POC row source")
        candle = next(_candles([row[:5]], None))
        poc, volume, delta = map(float, row[6:9])
        if (not all(math.isfinite(x) for x in (poc, volume, delta)) or volume <= 0
                or not candle.low - 1e-8 <= poc <= candle.high + 1e-8
                or abs(delta) > volume + 1e-8):
            raise JournalError(f"invalid trade-derived POC at {stamp}")
        observed += 1
        levels.expire(stamp)
        if previous is not None:
            levels.touch(min(previous, candle.open), max(previous, candle.open))
            for name in VARIANTS:
                if name not in opened:
                    trade = _entry(levels, name, stamp, candle.open, flow)
                    if trade is not None:
                        opened[name] = trade
        for name, trade in list(opened.items()):
            result = _exit(trade, candle, previous is None)
            if result is not None:
                closed.append(result)
                del opened[name]
        levels.touch(candle.low, candle.high)
        levels.add(stamp, poc)
        previous, flow = candle.close, delta / volume
    return {"schema": STEP_RESULT_SCHEMA, "symbol": symbol, "strategy_id": STRATEGY[0],
            "strategy_version": STRATEGY[1], "minutes": observed + missing, "observed": observed,
            "missing": missing, "through": last, "closed": closed, "open": list(opened.values()),
            "state": {"identity": identity, "last": last, "levels": levels.dump(), "open": opened,
                      "previous": previous, "flow": flow}, **AUTHORITY}
