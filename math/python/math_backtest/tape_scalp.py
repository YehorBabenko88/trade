"""Replay structural levels against archived L2 and an earlier execution tape."""
from __future__ import annotations

from collections import deque
import csv
from decimal import Decimal
import gzip
import heapq
import io
import json
import math
from pathlib import Path
import zipfile

from .book_json import loads
from .density_bounce import DensityDay, GAP_MS, MAX_LINE
from .journal import AUTHORITY, TRADE_COLUMNS, JournalError
from .scalp_costs import FUNDING_BPS_PER_8H, SLIPPAGE_BPS, eligible_target
from .volatility_harvest import MAKER_FEE, POSITION_USD, TAKER_FEE, close

STRATEGY = ("book_tape_scalp", "2.0")
VARIANTS = ("BREAK", "BOUNCE", "RETEST")
DAY_MS = 86_400_000
NEAR = .0005
SLIPPAGE = SLIPPAGE_BPS / 1e4
LATENCY = 100
HORIZON = 30 * 60_000
STOP = .005


def _eligible(entry, target, side):
    """At least 1 % net of fees, slippage and the funding of the longest hold."""
    return eligible_target(entry, target, side, TAKER_FEE, MAKER_FEE, exit_adverse_bps=SLIPPAGE_BPS,
                           funding_bps_per_8h=FUNDING_BPS_PER_8H, holding_ms=HORIZON, stop=entry * (1 - side * STOP))


def tape_rows(stream, symbol):
    last = -1
    ids = set()
    for row in csv.DictReader(stream):
        if row.get("symbol") != symbol:
            raise JournalError("trade archive contains another symbol")
        # Round UP so a fractional millisecond is never made visible early.
        ts = math.ceil(Decimal(row["timestamp"]) * 1000)
        qty = float(row["size"])
        if ts < last or not math.isfinite(qty) or qty < 0 or row["side"] not in ("Buy", "Sell"):
            raise JournalError("invalid or out-of-order trade tape")
        if ts != last:
            ids.clear()
        last = ts
        ident = row["trdMatchID"]
        if qty and ident not in ids:
            ids.add(ident)
            yield ts, qty * (1 if row["side"] == "Buy" else -1)


class Flow:
    def __init__(self, ticks):
        self.ticks = iter(ticks)
        self.pending = next(self.ticks, None)
        self.recent, self.prior = deque(), deque()
        self.volume = self.delta = self.baseline = 0.
        self.first = self.pending[0] if self.pending else None

    def advance(self, now):
        while self.pending is not None and self.pending[0] < now:
            ts, signed = self.pending
            if ts >= now - 30_000:
                self.recent.append((ts, signed))
                self.volume += abs(signed)
                self.delta += signed
            self.pending = next(self.ticks, None)
        while self.recent and self.recent[0][0] < now - 5_000:
            tick = self.recent.popleft()
            self.volume -= abs(tick[1])
            self.delta -= tick[1]
            self.prior.append(tick)
            self.baseline += abs(tick[1])
        while self.prior and self.prior[0][0] < now - 30_000:
            self.baseline -= abs(self.prior.popleft()[1])

    def direction(self, now):
        if (self.first is None or now - self.first < 30_000 or self.baseline <= 0
                or len(self.recent) < 10 or self.volume * 5 < 2 * self.baseline):
            return 0
        imbalance = self.delta / self.volume
        return (1 if imbalance > 0 else -1) if abs(imbalance) >= .2 else 0


class Scalper:
    """One position and one pending entry per variant, filled after latency."""
    def __init__(self, levels, flow):
        self.waiting = iter(sorted(levels))
        self.next_level = next(self.waiting, None)
        self.levels, self.broken, self.approached = {}, {}, set()
        self.flow = flow
        self.pending, self.positions, self.closed = {}, {}, []
        self.prior_mid, self.quote = None, None
        self.gapped = False
        self.counts = dict(messages=0, gaps=0, densities=0, reached=0, pulled=0)

    def book_gap(self):
        if not self.gapped:
            self.counts["gaps"] += 1
        self.pending.clear()
        self.positions = {name: (t, "GAP", 0) for name, (t, _, _) in self.positions.items()}
        self.prior_mid = None
        self.gapped = True
        # During the missing interval we cannot attest that any active level
        # stayed untouched. Later closed levels can enter normally.
        self.levels.clear()
        self.broken.clear()
        self.approached.clear()

    def _fills(self, now, book):
        bid, ask = book.best
        for name, (trade, reason, due) in list(self.positions.items()):
            side = 1 if trade["direction"] == "LONG" else -1
            price = bid if side > 0 else ask
            if reason and now >= due:
                self.closed.append(close(trade, now, price * (1 - side * SLIPPAGE), reason, False,
                                         entry_fee=TAKER_FEE, funding_bps=FUNDING_BPS_PER_8H))
                del self.positions[name]
            elif reason:
                continue
            elif (price > trade["take_profit"] if side > 0 else price < trade["take_profit"]):
                self.closed.append(close(trade, now, trade["take_profit"], "TP", True, entry_fee=TAKER_FEE,
                                         funding_bps=FUNDING_BPS_PER_8H))
                del self.positions[name]
            elif (price <= trade["stop_loss"] if side > 0 else price >= trade["stop_loss"]):
                self.positions[name] = (trade, "SL", now + LATENCY)
            elif now - trade["entry_time"] >= HORIZON:
                self.positions[name] = (trade, "TIME", now + LATENCY)
        for name, (side, level, target, due) in list(self.pending.items()):
            if now < due:
                continue
            del self.pending[name]
            price = ask if side > 0 else bid
            fill = price * (1 + side * SLIPPAGE)
            qty = book.books[1 if side > 0 else 0].get(price, 0)
            if qty * price < POSITION_USD or not _eligible(fill, target, side):
                continue
            available, tf, kind, value = level
            self.positions[name] = ({
                "variant": name, "level_id": available, "timeframe": tf, "level_type": kind,
                "level_price": value, "level_start": available, "direction": "LONG" if side > 0 else "SHORT",
                "entry_time": now, "entry_price": fill, "notional": POSITION_USD, "take_profit": target,
                "stop_loss": fill * (1 - side * STOP), "vol_24h": None, "trend_7d": None,
            }, None, 0)
            self.counts["reached"] += 1

    def quote_at(self, now, book):
        bid, ask = book.best
        recovering = self.gapped
        self.gapped = False
        self.quote = now, bid, ask
        self._fills(now, book)
        while self.next_level is not None and self.next_level[0] <= now:
            level = self.next_level
            self.next_level = next(self.waiting, None)
            if not recovering or level[0] == now:
                self.levels[level] = level[-1]
        mid, prior = (bid + ask) / 2, self.prior_mid
        self.prior_mid = mid
        self.flow.advance(now)
        if prior is None:
            return
        direction = self.flow.direction(now)
        pressure = None
        for level, price in tuple(self.levels.items()):
            from_below = level[2] == "HIGH"
            structural = 1 if from_below else -1
            if structural * (mid - price) > 0:
                self.levels.pop(level)
                self.approached.discard(level)
                if structural * (prior - price) <= 0:
                    self.broken[level] = now
                    if structural * (bid - price if from_below else ask - price) > 0:
                        pressure = self._signal("BREAK", structural, level, direction, pressure, now, book)
            elif abs(mid - price) <= NEAR * price:
                self.approached.add(level)
            elif level in self.approached:
                self.approached.discard(level)
                pressure = self._signal("BOUNCE", -structural, level, direction, pressure, now, book)
        for level, crossed_at in tuple(self.broken.items()):
            price = level[-1]
            side = 1 if level[2] == "HIGH" else -1
            distance = side * (mid - price)
            if distance < 0 or now - crossed_at >= HORIZON:
                self.broken.pop(level)
                self.approached.discard(level)
            elif now > crossed_at and distance <= NEAR * price:
                self.approached.add(level)
            elif level in self.approached:
                self.broken.pop(level)
                self.approached.discard(level)
                pressure = self._signal("RETEST", side, level, direction, pressure, now, book)

    def _signal(self, name, side, level, direction, pressure, now, book):
        self.counts["densities"] += 1
        if side != direction or name in self.positions or name in self.pending:
            return pressure
        bid, ask = book.best
        if pressure is None:
            b, a = book.books
            bq = sum(b[p] for p in heapq.nlargest(10, b))
            aq = sum(a[p] for p in heapq.nsmallest(10, a))
            pressure = (bq - aq) / (bq + aq)
        if side * pressure < .1 or (ask - bid) / bid > NEAR:
            return pressure
        entry = (ask if side > 0 else bid) * (1 + side * SLIPPAGE)
        candidates = [p for p in self.levels.values() if _eligible(entry, p, side)]
        if candidates:
            target = min(candidates) if side > 0 else max(candidates)
            self.pending[name] = (side, level, target, now + LATENCY)
        return pressure

    def finish(self):
        if self.quote is not None:
            now, bid, ask = self.quote
            for trade, _, _ in self.positions.values():
                side = 1 if trade["direction"] == "LONG" else -1
                price = bid if side > 0 else ask
                self.closed.append(close(trade, now, price * (1 - side * SLIPPAGE),
                                         "GAP_LAST_QUOTE" if self.gapped else "DAY_END", False,
                                         entry_fee=TAKER_FEE, funding_bps=FUNDING_BPS_PER_8H))
        return self.closed


def replay(lines, ticks, levels, day_ms):
    flow, book = Flow(ticks), DensityDay(strict=True)
    book.specs = {}
    scalp = Scalper(levels, flow)
    first = last = sample = None
    for line in lines:
        if len(line) > MAX_LINE:
            raise JournalError("order book line too long")
        row = loads(line)
        ts, kind, data = row["ts"], row["type"], row["data"]
        if type(ts) is not int or kind not in ("snapshot", "delta"):
            raise JournalError("invalid book message")
        if not day_ms - 3_600_000 <= ts <= day_ms + DAY_MS + 3_600_000:
            raise JournalError("book message outside archive day")
        if last is not None and ts < last:
            continue
        if ts >= day_ms + DAY_MS:
            continue
        if first is None and kind != "snapshot":
            raise JournalError("book starts without a snapshot")
        if last is not None and ts - last > GAP_MS:
            scalp.book_gap()
        first = ts if first is None else first
        last = ts
        scalp.counts["messages"] += 1
        book.message(kind, ts, data["b"], data["a"])
        bid, ask = book.best
        if book.needs_snapshot or bid is None or ask is None or bid >= ask:
            scalp.book_gap()
            continue
        if ts >= day_ms and (sample is None or ts - sample >= 250 or scalp.gapped):
            sample = ts
            scalp.quote_at(ts, book)
    # Validate the tail of the compressed tape as well as the portion joined
    # with book updates. A truncated source must not publish a completed day.
    for _ in flow.ticks:
        pass
    if first is None or flow.first is None:
        raise JournalError("empty book or trade archive")
    return scalp.finish(), {**scalp.counts, "first_ms": first, "last_ms": last}


def day_files(directory):
    root = Path(directory)
    request = json.loads((root / "day.json").read_bytes())
    symbol, day = request["symbol"], request["day_ms"]
    if request.get("schema") != "math.journal.scalp-day.v1" or type(day) is not int or day % DAY_MS:
        raise JournalError("invalid scalp replay day")
    with (root / "levels.csv").open(newline="", encoding="ascii") as stream:
        levels = [(int(t), tf, kind, float(p)) for t, tf, kind, p in csv.reader(stream)]
    with zipfile.ZipFile(root / "book.zip") as archive, gzip.open(root / "tape.gz", "rt",
                                                                encoding="utf-8-sig", newline="") as tape:
        names = archive.namelist()
        if len(names) != 1 or f"_{symbol}_ob" not in names[0]:
            raise JournalError("foreign order book archive")
        with archive.open(names[0]) as book:
            trades, counts = replay(io.BufferedReader(book), tape_rows(tape, symbol), levels, day)
    with (root / "trades.csv").open("w", newline="", encoding="ascii") as stream:
        csv.writer(stream).writerows(["" if t[column] is None else t[column] for column in TRADE_COLUMNS] for t in trades)
    result = {"schema": "math.journal.scalp-day.result.v1", "symbol": symbol, "day_ms": day,
              "strategy_id": STRATEGY[0], "strategy_version": STRATEGY[1], "trades": len(trades), **counts, **AUTHORITY}
    (root / "result.json").write_text(json.dumps(result, allow_nan=False), encoding="ascii")
