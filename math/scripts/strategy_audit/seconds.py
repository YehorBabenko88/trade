"""Every retained order book ZIP and tick file once -> one local file of second rows per day.

    python -m strategy_audit.seconds <archive root> <directory> [processes]

Scalping is decided within seconds, so minute rows cannot test it. Row ``s`` of a day describes the second
``[s, s+1)`` and is known at its end:

* ``bid ask``: best prices after the second's last message; ``bid_lo bid_hi ask_lo ask_hi``: their range inside the
  second, the state carried into it included; ``bid_in ask_in``: best prices ``LATENCY_MS`` after its start, which is
  what an order decided at the end of the second before meets;
* ``buy sell n_buy n_sell``: taker volume (BTC) and trades; ``hi lo last``: trade prices; ``big``: the largest trade,
  negative for a sale;
* ``wall_bid wall_bid_px wall_ask wall_ask_px``: the largest single price level within ``WALL_BPS`` of the best price;
* ``base`` and ``depth[s, 2*BINS]``: the resting volume by price bin of 1 bp. Bin ``k`` of the row is the absolute bin
  ``base + k`` (``floor(ln(price) * 1e4)``), so a level keeps its number while the price moves. Coded in one byte,
  see ``decode``.

``ok`` is false where the book is unknown: before the first snapshot, in a pause of the messages, while one side is
empty or the book is crossed. Nothing may be decided or filled there. After a pause the book is known again when the number of the
next update (``u``) follows the last one: nothing was missed. Otherwise it stays unknown until a snapshot. (Until 2026-12-30 it always did,
which lost the rest of 25 days after pauses of seconds; on four of them the book kept through the pause equals the next snapshot in all levels.)
"""
from __future__ import annotations

import datetime as dt
import gzip
import math
import os
import sys
import time
import zipfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

from .books import low_priority
from .engine import njit

SECONDS = 86_400
CPU_LIMIT = 62                        # the live collector gives its stream away at 75 % CPU; stay well below, all processes together
PATIENCE = 5                         # seconds
GAP_MS = 5_000
LATENCY_MS = 200
BINS = 20
WALL_BPS = 10.0
TICKS = 10                            # price units per USD
CHUNK = 1 << 24
QUOTES = ("bid", "ask", "bid_lo", "bid_hi", "ask_lo", "ask_hi", "bid_in", "ask_in", "wall_bid", "wall_bid_px", "wall_ask", "wall_ask_px")
TAPE = ("buy", "sell", "n_buy", "n_sell", "hi", "lo", "last", "big")
# positions in the parser's integer state
LAST, VALID, BB, BA, CUR, INNER, ROWS, GAPS, CROSSED, UPDATE = range(10)


def decode(code):
    """BTC of a depth code: 0 below 0.01, else within 2.2 % of the true volume, at most about 600."""
    code = np.asarray(code, "f8")
    return np.where(code > 0, .01 * 2 ** ((code - 1) / 16), 0.0)


@njit(cache=True)
def _number(b, i, scale):
    """Decimal at ``b[i:]`` up to a quote, comma or brace: (value * scale, position of the end)."""
    whole, part, unit = 0, 0, 1
    dot = False
    while True:
        c = b[i]
        if 48 <= c <= 57:
            if dot:
                part = part * 10 + (c - 48)
                unit *= 10
            else:
                whole = whole * 10 + (c - 48)
        elif c == 46 and not dot:
            dot = True
        else:
            return whole * scale + part * scale / unit, i
        i += 1


@njit(cache=True)
def _close(q, depth, base, ok, st, book, off, second):
    """Write row ``second`` from the present book."""
    bb, ba = st[BB], st[BA]
    if not st[VALID] or bb < 0 or ba >= book.shape[1] or bb >= ba:
        return
    ok[second] = True
    bid, ask = (bb + off) / 10, (ba + off) / 10
    q[0, second], q[1, second] = bid, ask
    first = int(math.floor(math.log((bid + ask) / 2) * 1e4)) - BINS + 1
    base[second] = first
    volume = np.zeros(2 * BINS)                                                  # both sides can share the middle bin
    for side in range(2):
        k, step = (bb, -1) if side == 0 else (ba, 1)
        limit = (bid * (1 - WALL_BPS / 1e4) if side == 0 else ask * (1 + WALL_BPS / 1e4)) * 10 - off
        edge = int(math.exp((first if side == 0 else first + 2 * BINS) / 1e4) * 10 - off)
        edge = max(edge, 0) if side == 0 else min(edge, book.shape[1] - 1)
        big, at = 0.0, 0
        while (k >= edge) if side == 0 else (k <= edge):
            v = book[side, k]
            if v > 0:
                b = int(math.floor(math.log((k + off) / 10) * 1e4)) - first
                if 0 <= b < 2 * BINS:
                    volume[b] += v
                if v > big and ((k >= limit) if side == 0 else (k <= limit)):
                    big, at = v, k
            k += step
        q[8 + 2 * side, second], q[9 + 2 * side, second] = big, (at + off) / 10
    for b in range(2 * BINS):
        if volume[b] >= .00999:
            depth[second, b] = min(255, int(round(16 * math.log2(volume[b] / .01))) + 1)


@njit(cache=True)
def _advance(ts, day, q, depth, base, ok, st, book, off):
    """The clock reaches ``ts``: finish the seconds before it; the book did not change in between."""
    s = (ts - day) // 1000
    bb, ba = st[BB], st[BA]
    sound = st[VALID] and bb >= 0 and ba < book.shape[1] and bb < ba
    while st[CUR] < min(s, SECONDS):
        cur = st[CUR]
        if cur >= 0:
            if sound and not st[INNER]:                                          # nothing came after the latency mark
                q[6, cur], q[7, cur] = (bb + off) / 10, (ba + off) / 10
            if (day + (cur + 1) * 1000) - st[LAST] <= GAP_MS:
                _close(q, depth, base, ok, st, book, off, cur)
        st[CUR], st[INNER] = cur + 1, 0
        if cur + 1 >= 0 and cur + 1 < SECONDS and sound:
            bid, ask = (bb + off) / 10, (ba + off) / 10
            q[2, cur + 1] = q[3, cur + 1] = bid
            q[4, cur + 1] = q[5, cur + 1] = ask
    if 0 <= s < SECONDS and not st[INNER] and ts - day - s * 1000 > LATENCY_MS:
        if sound:
            q[6, s], q[7, s] = (bb + off) / 10, (ba + off) / 10
        st[INNER] = 1


@njit(cache=True)
def _messages(b, size, day, q, depth, base, ok, st, book, off):
    """Apply the whole lines of ``b[:size]``; returns the position after the last one, or minus the bad position."""
    i = 0
    n = book.shape[1]
    while True:
        end = i
        while end < size and b[end] != 10:
            end += 1
        if end >= size:
            return i
        j = i
        while j < end and not (b[j] == 34 and b[j + 1] == 116 and b[j + 2] == 121 and b[j + 3] == 112 and b[j + 4] == 101 and b[j + 5] == 34):
            j += 1                                                               # "type"
        if j + 9 >= end or b[j + 6] != 58 or b[j + 7] != 34 or b[j + 8] not in (115, 100):
            return -i - 1
        snapshot = b[j + 8] == 115
        j += 9
        while j < end and not (b[j] == 34 and b[j + 1] == 116 and b[j + 2] == 115 and b[j + 3] == 34 and b[j + 4] == 58):
            j += 1                                                               # "ts":
        if j >= end:
            return -i - 1
        value, j = _number(b, j + 5, 1)
        ts = int(value)
        if not day - 3_600_000 <= ts <= day + 90_000_000:
            return -i - 1
        if ts < st[LAST]:
            i = end + 1
            continue
        if ts >= day + 86_400_000:
            _advance(day + 86_400_000, day, q, depth, base, ok, st, book, off)
            i = end + 1
            st[LAST] = ts
            continue
        _advance(ts, day, q, depth, base, ok, st, book, off)
        k = end - 1
        while k > j and not (b[k] == 58 and b[k - 1] == 34 and b[k - 2] == 117 and b[k - 3] == 34):
            k -= 1                                                               # "u":
        update = int(_number(b, k + 1, 1)[0]) if k > j else 0
        if st[LAST] and ts - st[LAST] > GAP_MS and not snapshot:
            if update == 0 or update != st[UPDATE] + 1:
                st[VALID] = 0
            st[GAPS] += 1
        st[UPDATE] = update
        st[LAST] = ts
        st[ROWS] += 1
        if snapshot:
            book[:] = 0
            st[BB], st[BA], st[VALID] = -1, n, 1
        if st[VALID]:
            for side in range(2):
                while j < end and not (b[j] == 34 and b[j + 1] == 98 - side and b[j + 2] == 34 and b[j + 3] == 58 and b[j + 4] == 91):
                    j += 1                                                       # "b":[ then "a":[
                if j >= end:
                    return -i - 1
                j += 5
                while b[j] != 93:
                    if b[j] == 44:
                        j += 1
                    if b[j] != 91 or b[j + 1] != 34:
                        return -i - 1
                    price, j = _number(b, j + 2, TICKS)
                    if b[j] != 34 or b[j + 1] != 44 or b[j + 2] != 34:
                        return -i - 1
                    volume, j = _number(b, j + 3, 1)
                    if b[j] != 34 or b[j + 1] != 93:
                        return -i - 1
                    j += 2
                    k = int(round(price)) - off
                    if k < 0 or k >= n:
                        continue
                    book[side, k] = volume
                    if volume > 0:
                        if side == 0 and k > st[BB]:
                            st[BB] = k
                        elif side == 1 and k < st[BA]:
                            st[BA] = k
                j += 1
            bb, ba = st[BB], st[BA]
            while bb >= 0 and book[0, bb] == 0:
                bb -= 1
            while ba < n and book[1, ba] == 0:
                ba += 1
            st[BB], st[BA] = bb, ba
            s = st[CUR]
            if bb >= 0 and ba < n and bb < ba:
                if 0 <= s < SECONDS:
                    bid, ask = (bb + off) / 10, (ba + off) / 10
                    q[2, s], q[3, s] = min(q[2, s], bid) if q[2, s] > 0 else bid, max(q[3, s], bid)
                    q[4, s], q[5, s] = min(q[4, s], ask) if q[4, s] > 0 else ask, max(q[5, s], ask)
            else:
                st[CROSSED] += 1
        i = end + 1


@njit(cache=True)
def _trades(b, size, day, tape, st):
    """Whole CSV lines ``timestamp,symbol,side,size,price,...``; trades of other days are left out."""
    i = 0
    while True:
        end = i
        while end < size and b[end] != 10:
            end += 1
        if end >= size:
            return i
        if end - i < 5 or not 48 <= b[i] <= 57:
            return -i - 1
        j = i
        whole = 0
        while 48 <= b[j] <= 57:
            whole = whole * 10 + (b[j] - 48)
            j += 1
        comma = 0
        while j < end and comma < 2:
            comma += b[j] == 44
            j += 1
        if b[j] not in (66, 83):
            return -i - 1
        buy = b[j] == 66
        while b[j] != 44:
            j += 1
        volume, j = _number(b, j + 1, 1)
        if b[j] != 44:
            return -i - 1
        price, j = _number(b, j + 1, 1)
        s = whole - day // 1000
        if 0 <= s < SECONDS and volume > 0:
            tape[0 if buy else 1, s] += volume
            tape[2 if buy else 3, s] += 1
            tape[4, s] = max(tape[4, s], price)
            tape[5, s] = min(tape[5, s], price) if tape[5, s] > 0 else price
            if whole >= st[0]:                                                   # some files run backwards
                if whole > st[0] or st[1] == 0 or st[2]:
                    tape[6, s] = price
            else:
                if st[2] and 0 <= st[3] < SECONDS:                               # its first line was the last trade
                    tape[6, st[3]] = st[4] / TICKS
                st[2] = 0
                tape[6, s] = price if tape[6, s] == 0 else tape[6, s]
            if st[1] == 0:
                st[3], st[4] = s, int(round(price * TICKS))
            st[0], st[1] = whole, 1
            if volume > abs(tape[7, s]):
                tape[7, s] = volume if buy else -volume
        i = end + 1


def pace():
    """Wait while the machine is busy; a load that rises while a day is read is noticed within two seconds. At most ``PATIENCE``
    seconds each time: another program may compute for days, and the low priority of the research already gives way to it."""
    import psutil
    began = time.monotonic()
    if began - pace.at < 1 or os.environ.get("AUDIT_PACE") == "0":               # shorter looks are mostly noise
        return
    while psutil.cpu_percent(None) > CPU_LIMIT and time.monotonic() - began < PATIENCE:
        time.sleep(1 + os.getpid() % 7 / 7)                                      # not all processes in step
    pace.at = time.monotonic()


pace.at = 0.0


def _feed(stream, parse):
    """Give ``parse(bytes, size)`` whole lines; it returns how much it used."""
    rest = b""
    while True:
        pace()
        part = stream.read(CHUNK)
        if not part:
            break
        data = rest + part
        used = parse(np.frombuffer(data, "u1"), len(data))
        if used < 0:
            raise ValueError(f"unreadable line: {data[-used - 1:-used + 120]!r}")
        rest = data[used:]
    if rest.strip():
        data = rest + b"\n"
        if parse(np.frombuffer(data, "u1"), len(data)) < 0:
            raise ValueError(f"unreadable last line: {rest[:120]!r}")


def day_rows(book_file, tape_file, day_ms):
    """The arrays of one day; the checksums of both archives are verified by reading them to the end."""
    tape, order = np.zeros((len(TAPE), SECONDS)), np.zeros(5, "i8")
    order[2] = 1
    with gzip.open(tape_file, "rb") as f:
        if not f.readline().startswith(b"timestamp,symbol,side,size,price"):
            raise ValueError("another tape format")
        _feed(f, lambda b, n: _trades(b, n, day_ms, tape, order))
    traded = tape[4] > 0
    if not traded.any():
        raise ValueError("empty tape")
    low, high = tape[5][traded].min(), tape[4].max()
    off = int(low * .9 * TICKS)
    book = np.zeros((2, int(high * 1.1 * TICKS) - off), "f4")
    q = np.zeros((len(QUOTES), SECONDS))
    depth, base, ok = np.zeros((SECONDS, 2 * BINS), "u1"), np.zeros(SECONDS, "i4"), np.zeros(SECONDS, "?")
    st = np.zeros(10, "i8")
    st[BB], st[BA], st[CUR] = -1, book.shape[1], -3601
    with zipfile.ZipFile(book_file) as z:
        name, = z.namelist()
        with z.open(name) as f:
            _feed(f, lambda b, n: _messages(b, n, day_ms, q, depth, base, ok, st, book, off))
    if st[CUR] < SECONDS and st[LAST]:
        # The file ends a moment before midnight: its state stands for the seconds the gap rule allows.
        _advance(min(day_ms + 86_400_000, st[LAST] + GAP_MS), day_ms, q, depth, base, ok, st, book, off)
    ok &= (q[2] > 0) & (q[6] > 0)
    q[:, ~ok] = 0
    depth[~ok] = 0
    out = {n: a.astype("f4") if n.startswith("wall") and not n.endswith("px") else np.round(a * TICKS).astype("i4") for n, a in zip(QUOTES, q)}
    out |= {n: a.astype("i4") if n.startswith("n_") else np.round(a * TICKS).astype("i4") if n in ("hi", "lo", "last") else a.astype("f4")
            for n, a in zip(TAPE, tape)}
    return {**out, "ok": ok, "base": base, "depth": depth, "counts": st[[ROWS, GAPS, CROSSED]]}


def one(root, day, target):
    began = time.time()
    ms = int(dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    x = day_rows(Path(root) / "orderbook-history/BTCUSDT" / f"{day}.zip", Path(root) / "trade-history/BTCUSDT" / f"{day}.gz", ms)
    part = f"{target}.{os.getpid()}.npz"
    np.savez_compressed(part, **x)
    os.replace(part, target)
    return day, f"{x['ok'].mean():.4f}", *x["counts"].tolist(), round(time.time() - began, 1)


def main(root, directory, processes=4):
    target = Path(directory) / "seconds"
    target.mkdir(parents=True, exist_ok=True)
    low_priority()
    days = [z.stem for z in sorted((Path(root) / "orderbook-history/BTCUSDT").glob("????-??-??.zip"))]
    todo = [d for d in days if not (target / f"{d}.npz").exists()]
    todo.sort(key=lambda d: (dt.date.fromisoformat(d).toordinal() * 5 % 16, d))       # an unfinished run is a sample of all years
    with ProcessPoolExecutor(processes, initializer=low_priority) as pool:
        jobs = {pool.submit(one, root, d, str(target / f"{d}.npz")): d for d in todo}
        for f in as_completed(jobs):
            try:
                print(*f.result(), flush=True)
            except Exception as exc:                                                  # stays undone; the other days go on
                print("FAILED", jobs[f], repr(exc)[:300], flush=True)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], *(int(x) for x in sys.argv[3:4]))
