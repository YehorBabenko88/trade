"""Entries of the order book journal strategies against the recorded book itself, message by message.

    python -m strategy_audit.guard_book <zip directory> <trades.csv> <report.json> [days] [processes]

Minute rows cannot show whether a density stood in front of an order that was
filled 40 seconds later. This check replays whole days of the archive with its
own small book (it shares no code with the strategies) and looks, at every entry
of ``run_guards journal-export``:

``density_bounce``
* ``wall_rested``: at the recorded level a size of 500,000 USD or more rested for
  the age the variant claims (5 or 60 s) before the entry, not longer ago than an
  order lives (30 min);
* ``wall_share``: at some whole second of that rest it lay within 5 bp of the best price of its side and was at
  least 0.25 (R025, HOLD, CONTROL) or 0.5 (R050) of everything else resting there;
* ``wall_in_front``: just before the entry at least half of that density was left
  (WALL variants; the order is cancelled 100 ms after it is gone; not judged when price had moved so far that the
  density lay beyond the recorded levels);
* ``limit_reached``: the opposite best price was at the limit or beyond it.

``book_tape_scalp``
* ``book_pressure``: in the second before the order was sent the ten best levels
  leaned at least 10 % to the trade with a spread of at most 5 bp;
* ``fill_price``: filled at the best opposite price + 2 bp.

``days``: how many days with trades, spread evenly over the whole history, or a comma list of dates.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import sys
import zipfile
from collections import defaultdict, deque
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE), str(HERE.parent / "python")]
from math_backtest.book_json import loads  # noqa: E402
from strategy_audit import books  # noqa: E402

DAY = 86_400_000
WALL_USD, ORDER_LIFE, LATENCY, LEFT, NEAR = 500_000.0, 1_800_000, 100, .5, .0005
CHECKED = {("density_bounce", "2.0"), ("book_tape_scalp", "2.0")}


class Book:
    def __init__(self):
        self.side = ({}, {})
        self.since = ({}, {})                       # price -> since when it has held WALL_USD
        self.ended = (defaultdict(list), defaultdict(list))     # price -> [(since, until)]

    def apply(self, k, rows, ts):
        book, since = self.side[k], self.since[k]
        for p, q in rows:
            p, q = float(p), float(q)
            if q:
                book[p] = q
            else:
                book.pop(p, None)
            if p * q >= WALL_USD:
                since.setdefault(p, ts)
            elif p in since:
                self.ended[k][p].append((since.pop(p), ts))

    def snapshot(self, bids, asks, ts):
        for k, rows in ((0, bids), (1, asks)):
            now = {float(p): float(q) for p, q in rows}
            self.apply(k, [(p, 0) for p in list(self.side[k]) if p not in now], ts)
            self.apply(k, now.items(), ts)

    def size(self, k, price):
        """USD at ``price``; None beyond the recorded levels, where neither the strategy nor the record knows it."""
        book = self.side[k]
        if price not in book and book and (price < min(book) if k == 0 else price > max(book)):
            return None
        return book.get(price, 0.0) * price

    def best(self):
        b, a = self.side
        return (max(b), min(a)) if b and a else (None, None)

    def pressure(self):
        b, a = self.side
        x = sum(b[p] for p in sorted(b, reverse=True)[:10])
        y = sum(a[p] for p in sorted(a)[:10])
        return (x - y) / (x + y)


def rested(book, k, price, entry, age):
    """The density that ended last at ``price``: (it rested ``age`` ms, the order was still alive)."""
    spans = list(book.ended[k].get(price, ()))
    if price in book.since[k]:
        spans.append((book.since[k][price], entry))
    return any(z - a >= age and entry - z <= ORDER_LIFE + LATENCY + 1000 for a, z in spans)


def check_day(messages, trades):
    """``messages``: (kind, ts, bids, asks) in order; ``trades``: rows of the export. {(strategy, check): [passed, failed, example]}"""
    out = {}

    def note(t, check, ok, seen=None):
        got = out.setdefault((t["strategy_id"], check), [0, 0, None])
        got[0 if ok else 1] += 1
        if not ok and got[2] is None:
            got[2] = {"entry_ms": t["at"], "variant": t["variant"], "level": t["level"], "price": t["price"], "seen": seen}
    book = Book()
    todo = deque(sorted(trades, key=lambda t: t["at"]))
    sent = deque(maxlen=4000)                      # (ts, pressure, spread) of the last seconds, when a scalp is near
    scalps = deque(t["at"] for t in todo if t["strategy_id"] == "book_tape_scalp")
    share = {}                                     # (side, price, since) -> [(time, its size / the rest within NEAR)] while old enough
    looked = None
    for kind, ts, bids, asks in messages:
        before = {}
        for t in todo:                             # what stood there before the message that filled the order
            if t["at"] > ts:
                break
            k = 0 if t["level_type"] == "BID" else 1
            before[id(t)] = book.size(k, t["level"])
        if kind == "snapshot":
            book.snapshot(bids, asks, ts)
        else:
            book.apply(0, bids, ts)
            book.apply(1, asks, ts)
        bid, ask = book.best()
        if bid is not None and (looked is None or ts - looked >= 1000):
            looked = ts
            for k, best in ((0, bid), (1, ask)):
                close = [p for p, since in book.since[k].items() if abs(best - p) <= NEAR * best and ts - since >= 5000]
                if close:
                    total = sum(q for p, q in book.side[k].items() if abs(best - p) <= NEAR * best)
                    for p in close:
                        q = book.side[k][p]
                        share.setdefault((k, p, book.since[k][p]), []).append((ts, q / max(total - q, 1e-9)))
        while scalps and scalps[0] < ts:
            scalps.popleft()
        if scalps and scalps[0] - ts <= 1500 and bid is not None:
            sent.append((ts, book.pressure(), (ask - bid) / bid))
        while todo and todo[0]["at"] <= ts:
            t = todo.popleft()
            side = 1 if t["direction"] == "LONG" else -1
            if bid is None:
                continue
            if t["strategy_id"] == "book_tape_scalp":
                near = [x for x in sent if t["at"] - 1100 <= x[0] <= t["at"] - LATENCY]
                if near:
                    note(t, "book_pressure", any(side * x[1] >= .1 - 1e-9 and x[2] <= .0005 for x in near), max((side * x[1] for x in near)))
                want = (ask if side > 0 else bid) * (1 + side * 2e-4)
                note(t, "fill_price", abs(t["price"] / want - 1) < 1e-6, want)
                continue
            k = 0 if t["level_type"] == "BID" else 1
            age = 60_000 if "_A60_" in t["variant"] else 5_000
            note(t, "wall_rested", rested(book, k, t["level"], t["at"], age))
            least = .5 if t["variant"].startswith("R050") else .25
            seen = [x for (side_, p, since), rows in share.items() if side_ == k and p == t["level"]
                    for at, x in rows if at - since >= age and t["at"] - ORDER_LIFE - 1100 <= at <= t["at"]]
            note(t, "wall_share", any(x >= least for x in seen), max(seen, default=None))
            note(t, "limit_reached", ask <= t["price"] if side > 0 else bid >= t["price"], [bid, ask])
            if not t["variant"].startswith("CONTROL") and before[id(t)] is not None:
                gone = [z for _, z in book.ended[k].get(t["level"], ()) if ts - z <= LATENCY + 500]
                note(t, "wall_in_front", before[id(t)] >= LEFT * WALL_USD or bool(gone), round(before[id(t)]))
    return out


def read_trades(path):
    days = defaultdict(list)
    with open(path, newline="", encoding="utf-8") as fh:
        r = csv.reader(fh)
        at = {k: i for i, k in enumerate(next(r))}
        for x in r:
            if (x[at["strategy_id"]], x[at["strategy_version"]]) in CHECKED:
                t = {k: x[at[k]] for k in ("strategy_id", "variant", "level_type", "direction")}
                t.update(at=int(x[at["entry_ms"]]), level=float(x[at["level_price"]]), price=float(x[at["entry_price"]]))
                days[t["at"] // DAY].append(t)
    return days


def zip_messages(path):
    with zipfile.ZipFile(path) as z, z.open(z.namelist()[0]) as f:
        for line in f:
            d = loads(line)
            yield d["type"], d["ts"], d["data"]["b"], d["data"]["a"]


def _day(path, trades):
    return check_day(zip_messages(path), trades)


def main(archive, trades, target, days=12, processes=3):
    every = read_trades(trades)
    have = [d for d in sorted(every) if (Path(archive) / f"{dt.date.fromordinal(719_163 + d)}.zip").exists()]
    if "-" in str(days):
        pick = [d for d in (dt.date.fromisoformat(x).toordinal() - 719_163 for x in days.split(",")) if d in have]
    else:
        n = min(int(days), len(have))
        pick = [have[(2 * i + 1) * len(have) // (2 * n)] for i in range(n)]
    total = {}
    files = {d: str(Path(archive) / f"{dt.date.fromordinal(719_163 + d)}.zip") for d in pick}
    with ProcessPoolExecutor(int(processes), initializer=books.low_priority) as pool:
        for d, found in zip(pick, pool.map(_day, [files[d] for d in pick], [every[d] for d in pick])):
            for key, (ok, bad, example) in found.items():
                got = total.setdefault(" ".join(key), {"pass": 0, "fail": 0, "examples": []})
                got["pass"] += ok
                got["fail"] += bad
                if example and len(got["examples"]) < 5:
                    got["examples"].append(example)
            print(dt.date.fromordinal(719_163 + d), len(every[d]), {k: (v["pass"], v["fail"]) for k, v in total.items()}, flush=True)
    doc = {"days": [str(dt.date.fromordinal(719_163 + d)) for d in pick], "days_with_trades": len(have), "checks": total,
           "trading_authorized": False}
    Path(target).write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:6])
