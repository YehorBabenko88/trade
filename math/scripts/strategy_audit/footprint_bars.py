"""Footprints for the footprint strategies: bars with the volume bought and sold at every price level.

    python -m strategy_audit.footprint_bars tape <archive root> <directory> [processes]   (tapebars/<day>.npz from the ticks)
    python -m strategy_audit.footprint_bars export <directory> [frame]                    (POSTGRES_DSN; footprint-<frame>.npz)

* ``5M 15M 1H``: the stored bars of Grid (``cluster_bars``), complete ones;
* ``VOL``: a bar ends with the trade that brings its volume to 1/144 of the volume of the day before (about ten minutes on an
  ordinary day, seconds in a rush);
* ``RANGE``: a bar ends with the trade that makes it as high as 1/12 of the mean daily range of the seven days before.

Volume and range bars start anew each UTC day; the unfinished last one of the day is left out. Their size is fixed before
the day begins. A level is about one basis point of the first price of the day (``nice_step``, as in Grid).
A bar is known at the time of its last trade.
"""
from __future__ import annotations

import datetime as dt
import gzip
import math
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

from . import data
from .books import low_priority
from .engine import njit
from .seconds import CHUNK, _number, pace

DAY = 86_400_000
FRAMES = {"5M": "5m", "15M": "15m", "1H": "1h"}
KINDS = ("VOL", "RANGE")
PARTS, SPAN, BEFORE = 144, 12, 7
COLUMNS = ("t0", "t1", "o", "h", "l", "c", "buy", "sell", "n", "first", "step")


def nice_step(price, bps=1.0):
    raw = price * bps / 1e4
    power = math.floor(math.log10(raw))
    return min((k * 10.0 ** p for p in (power, power + 1) for k in (1, 2, 5)), key=lambda x: abs(math.log(x / raw)))


@njit(cache=True)
def _read(b, size, out):
    """Lines ``timestamp,symbol,side,size,price,...`` -> rows (ms, ticks of 0.1, volume, negative for a sale); minus the bad place."""
    i, k = 0, 0
    while i < size:
        if not 48 <= b[i] <= 57:
            return -i - 1
        sec, j = _number(b, i, 1000)
        comma = 0
        while comma < 2:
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
        price, j = _number(b, j + 1, 10)
        out[k, 0], out[k, 1], out[k, 2] = math.floor(sec), round(price), volume if buy else -volume
        k += 1
        while b[j] != 10:
            j += 1
        i = j + 1
    return k


def ticks(file):
    """All trades of a file in the order of time."""
    parts, rest = [], b""
    with gzip.open(file, "rb") as f:
        if not f.readline().startswith(b"timestamp,symbol,side,size,price"):
            raise ValueError("another tape format")
        while True:
            pace()
            part = f.read(CHUNK)
            text = rest + part
            if not part and text and not text.endswith(b"\n"):
                text += b"\n"
            cut = text.rfind(b"\n") + 1
            rest, text = text[cut:], text[:cut]
            if text:
                b = np.frombuffer(text, "u1")
                x = np.empty((int((b == 10).sum()), 3))
                n = _read(b, len(b), x)
                if n != len(x):
                    raise ValueError(f"unreadable line: {text[-n - 1:-n + 100]!r}")
                parts.append(x)
            if not part:
                break
    x = np.concatenate(parts)
    if x[0, 0] > x[-1, 0]:                                                       # some files run backwards
        x = x[::-1]
    return x[np.argsort(x[:, 0], kind="stable")] if (np.diff(x[:, 0]) < 0).any() else x


@njit(cache=True)
def _build(x, step, volume, span):
    """Bars that end at ``volume`` (when > 0) or at a height of ``span`` ticks: rows, ends of their ladders, bought, sold."""
    base = int(x[:, 1].min()) // step
    width = int(x[:, 1].max()) // step - base + 1
    buys, sells = np.zeros(width), np.zeros(width)
    rows, ends = [], []
    B, S = [np.float32(0)], [np.float32(0)]
    B.pop(), S.pop()
    i, n = 0, len(x)
    while i < n:
        a = i
        o = h = l = x[i, 1]
        b = s = 0.0
        done = False
        while i < n:
            p, v = x[i, 1], x[i, 2]
            h, l = max(h, p), min(l, p)
            k = int(p) // step - base
            if v > 0:
                buys[k] += v
                b += v
            else:
                sells[k] -= v
                s -= v
            i += 1
            if (volume > 0 and b + s >= volume) or (span > 0 and h - l >= span):
                done = True
                break
        lo, hi = int(l) // step - base, int(h) // step - base
        if done:
            for k in range(lo, hi + 1):
                B.append(np.float32(buys[k]))
                S.append(np.float32(sells[k]))
            ends.append(len(B))
            rows.append((x[a, 0], x[i - 1, 0], o / 10, h / 10, l / 10, x[i - 1, 1] / 10, b, s, float(i - a), float(lo + base), step / 10))
        buys[lo:hi + 1] = 0
        sells[lo:hi + 1] = 0
    return rows, ends, B, S


def bars_of(x, volume, span):
    step = max(1, round(nice_step(x[0, 1] / 10) * 10))
    out = {}
    for kind, v, s in (("VOL", volume, 0), ("RANGE", 0, span)):
        rows, ends, b, sold = _build(x, step, float(v), float(s))
        out |= {f"{kind}_rows": np.array(rows, "f8").reshape(-1, len(COLUMNS)), f"{kind}_ends": np.array(ends, "i8"), f"{kind}_buys": np.array(b, "f4"), f"{kind}_sells": np.array(sold, "f4")}
    return out


def sizes(m):
    """{day: (volume of a bar, height of a bar in ticks)} from the complete days before each day."""
    day, a, n = np.unique(m["t"] // data.DAY, return_index=True, return_counts=True)
    whole = {int(d): (float(np.nansum(m["v"][i:i + 1440])), float(m["h"][i:i + 1440].max() - m["l"][i:i + 1440].min())) for d, i, c in zip(day, a, n) if c == 1440}
    out = {}
    for d in range(int(day[0]) + BEFORE, int(day[-1]) + 2):
        last = [whole.get(d - k) for k in range(1, BEFORE + 1)]
        if last[0] and last[0][0] > 0 and all(last):
            out[d] = last[0][0] / PARTS, max(2, round(np.mean([w[1] for w in last]) / SPAN * 10))
    return out


def one(file, volume, span, target):
    x = ticks(file)
    day = int(dt.datetime.fromisoformat(Path(file).stem).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    x = x[(x[:, 0] >= day) & (x[:, 0] < day + DAY)]
    out = bars_of(x, volume, span)
    part = f"{target}.{os.getpid()}.npz"
    np.savez_compressed(part, total=np.array([x[x[:, 2] > 0, 2].sum(), -x[x[:, 2] < 0, 2].sum(), len(x)]), **out)
    data.replace(part, target)
    return Path(file).stem, len(x), len(out["VOL_rows"]), len(out["RANGE_rows"])


def tape(root, directory, processes=4):
    low_priority()
    target = Path(directory) / "tapebars"
    target.mkdir(exist_ok=True)
    size = sizes(data.load(directory))
    jobs = {}
    with ProcessPoolExecutor(int(processes), initializer=low_priority) as pool:
        for f in sorted((Path(root) / "trade-history/BTCUSDT").glob("????-??-??.gz")):
            d = dt.date.fromisoformat(f.stem).toordinal() - 719_163
            if d in size and not (target / f"{f.stem}.npz").exists():
                jobs[pool.submit(one, str(f), *size[d], str(target / f"{f.stem}.npz"))] = f.stem
        for f in as_completed(jobs):
            try:
                print(*f.result(), flush=True)
            except Exception as exc:                                             # stays undone; the other days go on
                print("FAILED", jobs[f], repr(exc)[:300], flush=True)


def export(directory, only=None, symbol="BTCUSDT"):
    import psycopg
    with psycopg.connect(os.environ["POSTGRES_DSN"]) as con:
        for frame, tf in FRAMES.items():
            if only and frame != only:
                continue
            rows, ends, buys, sells, total = [], [], [], [], 0
            with con.cursor(name="bars", binary=True) as cur:
                cur.itersize = 5000
                cur.execute("""SELECT (extract(epoch FROM ts)*1000)::float8, open, high, low, close, buy_volume, sell_volume, trades::float8, first_level::float8, step, buys, sells
                               FROM cluster_bars WHERE symbol=%s AND tf=%s AND complete ORDER BY ts""", (symbol, tf))
                width = {"5M": 5, "15M": 15, "1H": 60}[frame] * 60_000
                for t, *mid, b, s in cur:
                    rows.append((t, t + width, *mid))
                    total += len(b)
                    ends.append(total)
                    buys.append(np.array(b, "f4"))
                    sells.append(np.array(s, "f4"))
            part = Path(directory) / f"footprint-{frame}.part.npz"
            np.savez(part, rows=np.array(rows, "f8"), ends=np.array(ends, "i8"), buys=np.concatenate(buys), sells=np.concatenate(sells))
            data.replace(part, Path(directory) / f"footprint-{frame}.npz")
            print(frame, len(rows), "bars,", total, "levels", flush=True)


def load(directory, frame):
    """Bars of a frame: the ``COLUMNS``, ``ends`` of the ladders in ``buys`` and ``sells``."""
    if frame in FRAMES:
        with np.load(Path(directory) / f"footprint-{frame}.npz") as z:
            rows, ends, buys, sells = (z[k] for k in ("rows", "ends", "buys", "sells"))
    else:
        parts = []
        for f in sorted((Path(directory) / "tapebars").glob("????-??-??.npz")):
            with np.load(f) as z:
                parts.append([z[f"{frame}_{k}"] for k in ("rows", "ends", "buys", "sells")])
        shift = np.cumsum([0] + [len(p[2]) for p in parts])
        rows, buys, sells = (np.concatenate([p[k] for p in parts]) for k in (0, 2, 3))
        ends = np.concatenate([p[1] + s for p, s in zip(parts, shift)])
    return {**{k: rows[:, i] for i, k in enumerate(COLUMNS)}, "ends": ends, "buys": buys, "sells": sells}


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("tape", "export"):
        raise SystemExit(__doc__)
    {"tape": tape, "export": export}[sys.argv[1]](*sys.argv[2:])
