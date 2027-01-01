"""Minute history for the strategy audit: read-only export from the database to one local file.

The file stays on the machine that holds the database; the repository contains
only aggregates. ``POSTGRES_DSN`` names the database.

    python -m strategy_audit.data export <directory> [SYMBOL]
    python -m strategy_audit.data export-since <directory> <first year> <end day>

The second writes ``<directory>/<SYMBOL>/minutes.npz`` of every symbol whose minutes begin in that year or before, up to the day
(not included), so that the input of a long study stays the same.

``minutes.npz`` has one row per stored exchange minute (``ohlcv_1m``), NaN where
a source has nothing:

* ``t`` open time (ms), ``o h l c v`` exchange klines, ``v`` in base units;
* ``buy sell n poc``: taker volumes, trade count and volume POC of the verified
  trade archive or the live stream (``candles_1m``);
* ``oi basis lsr``: open interest, premium index, long/short account ratio, each the last
  value stored at or before that minute's open (never later);
* ``funding``: the rate settled AT ``t`` (NaN elsewhere): the exchange's funding
  history, stored at the full 8 h marks 00/08/16 UTC.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import numpy as np

MIN = 60_000
DAY = 86_400_000
FUNDING_MS = 8 * 3_600_000
WEEK_MIN, MONDAY = 10_080, 4 * DAY       # the epoch was a Thursday

BARS_SQL = """SELECT (extract(epoch FROM k.ts)*1000)::float8,k.open::float8,k.high::float8,k.low::float8,k.close::float8,
  k.volume::float8,coalesce(c.buy_volume::float8,'NaN'),coalesce(c.sell_volume::float8,'NaN'),
  coalesce(c.trade_count::float8,'NaN'),coalesce(c.poc_price::float8,'NaN')
  FROM ohlcv_1m k LEFT JOIN candles_1m c ON c.symbol=k.symbol AND c.ts=k.ts
    AND c.quality_status IN ('GOOD','ARCHIVE') AND c.buy_volume+c.sell_volume>0
  WHERE k.symbol='{symbol}' AND k.ts>='{lo}' AND k.ts<'{hi}' ORDER BY k.ts"""
DERIVATIVES_SQL = """SELECT (extract(epoch FROM ts)*1000)::float8,coalesce(open_interest::float8,'NaN'),
  coalesce(funding_rate::float8,'NaN'),coalesce((extra->>'premium_index')::float8,'NaN'),coalesce((extra->>'long_short_buy_ratio')::float8,'NaN')
  FROM derivatives_metrics WHERE symbol='{symbol}' AND ts>='{lo}' AND ts<'{hi}' ORDER BY ts"""


def replace(part, target, tries=60):
    """``os.replace`` that waits up to about half a minute: Windows refuses while somebody reads the target (a page, another process)."""
    for k in range(tries):
        try:
            return os.replace(part, target)
        except PermissionError:
            if k == tries - 1:
                raise
            time.sleep(.5)


def parse_copy(blob, columns):
    """PostgreSQL's binary COPY of rows of non-null float8 as an array (rows, columns)."""
    if blob[:11] != b"PGCOPY\n\xff\r\n\0":
        raise ValueError("not a binary COPY")
    start = 19 + int.from_bytes(blob[15:19], "big")
    row = np.dtype([("n", ">i2")] + [x for k in range(columns) for x in ((f"l{k}", ">i4"), (f"v{k}", ">f8"))])
    count, rest = divmod(len(blob) - start - 2, row.itemsize)
    rows = np.frombuffer(blob, row, count, start)
    if rest or blob[-2:] != b"\xff\xff" or not (rows["n"] == columns).all() or any(
            not (rows[f"l{k}"] == 8).all() for k in range(columns)):
        raise ValueError("unexpected COPY layout")
    return np.stack([rows[f"v{k}"].astype("f8") for k in range(columns)], axis=1) if count else np.empty((0, columns))


def last_known(times, values, at, max_age=None):
    """The newest finite value with time <= ``at``; NaN when there is none (or it is too old)."""
    ok = np.isfinite(values)
    times, values = times[ok], values[ok]
    i = np.searchsorted(times, at, side="right") - 1
    out = np.where(i >= 0, values[np.maximum(i, 0)] if len(values) else np.nan, np.nan)
    if max_age is not None and len(times):
        out = np.where((i >= 0) & (at - times[np.maximum(i, 0)] <= max_age), out, np.nan)
    return out


def funding_settlements(t, times, rates):
    """Rate paid at each full 8 h mark among ``t`` (NaN elsewhere)."""
    out = np.full(len(t), np.nan)
    at = np.flatnonzero(t % FUNDING_MS == 0)
    out[at] = last_known(times, rates, t[at], 0)
    return out


def symbols_since(year):
    """Symbols of the database whose minutes begin in ``year`` or before."""
    import psycopg
    with psycopg.connect(os.environ["POSTGRES_DSN"], options="-c default_transaction_read_only=on") as con:
        rows = con.execute("SELECT symbol,min(ts) FROM ohlcv_1m GROUP BY symbol ORDER BY symbol").fetchall()
    return [s for s, first in rows if first.year <= year], [s for s, first in rows if first.year > year]


def export(directory, symbol="BTCUSDT", end=None):
    import psycopg
    if not symbol.isalnum():
        raise ValueError("symbol")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with psycopg.connect(os.environ["POSTGRES_DSN"], options="-c default_transaction_read_only=on") as con:
        first, last = con.execute("SELECT min(ts),max(ts) FROM ohlcv_1m WHERE symbol=%s", (symbol,)).fetchone()

        def read(sql, columns):
            parts = []
            for year in range(first.year, last.year + 1):
                for lo, hi in ((f"{year}-01-01Z", f"{year}-07-01Z"), (f"{year}-07-01Z", f"{year + 1}-01-01Z")):
                    with con.cursor().copy(f"COPY ({sql.format(symbol=symbol, lo=lo, hi=hi)}) TO STDOUT (FORMAT binary)") as copy:
                        parts.append(parse_copy(b"".join(bytes(x) for x in copy), columns))
            return np.concatenate(parts)
        bars, der = read(BARS_SQL, 10), read(DERIVATIVES_SQL, 5)
    t = bars[:, 0].astype("i8")
    dt = der[:, 0].astype("i8")
    if end is not None:
        bars, t = bars[t < end], t[t < end]
    if not (np.diff(t) > 0).all():
        raise ValueError("minutes are not in order")
    out = dict(zip(("o", "h", "l", "c", "v", "buy", "sell", "n", "poc"), bars[:, 1:].T), t=t,
               oi=last_known(dt, der[:, 1], t, 2 * 3_600_000), basis=last_known(dt, der[:, 3], t, 2 * 3_600_000),
               lsr=last_known(dt, der[:, 4], t, 6 * 3_600_000), funding=funding_settlements(t, dt, der[:, 2]))
    part = directory / "minutes.part.npz"
    np.savez(part, **out)
    os.replace(part, directory / "minutes.npz")
    return out


def load(directory):
    with np.load(Path(directory) / "minutes.npz") as z:
        m = {k: z[k] for k in z.files}
    gap = tape_missing(m)
    if gap:
        print(f"WARNING {directory}: {gap} days before the last ones have no tape in this export, although the archive may have it by now: export again", file=sys.stderr, flush=True)
    return m


def tape_missing(m):
    """Days without taker volumes between the first day that has them and the last three days."""
    day = m["t"] // DAY - m["t"][0] // DAY
    if not len(day) or "buy" not in m:
        return 0
    there = np.bincount(day, np.isfinite(m["buy"])) > 0
    stored = np.bincount(day) > 0
    first = int(np.argmax(there)) if there.any() else len(there)
    return int((stored & ~there)[first:-3].sum())


def resample(m, tf_min):
    """Closed bars of ``tf_min`` minutes with every minute present; ``t`` open time,
    ``i1`` index of the first minute AFTER the bar (where an order can fill). Weeks begin on Monday, 00:00 UTC."""
    step = tf_min * MIN
    group = (m["t"] - (MONDAY if tf_min == WEEK_MIN else 0)) // step
    start = np.flatnonzero(np.r_[True, group[1:] != group[:-1]])
    end = np.r_[start[1:], len(group)]
    full = end - start == tf_min
    start, end = start[full], end[full]
    # reduceat over [start, end): the gaps between full groups are cut off by hand
    edges = np.stack([start, end], 1).ravel()
    tail = edges[-1] == len(group) if len(edges) else False
    use = edges[:-1] if tail else edges

    def agg(op, x):
        return op.reduceat(x, use)[::2]
    out = {"t": m["t"][start], "o": m["o"][start], "h": agg(np.maximum, m["h"]), "l": agg(np.minimum, m["l"]),
           "c": m["c"][end - 1], "i0": start, "i1": end}
    for k in ("v", "buy", "sell", "n"):
        out[k] = agg(np.add, m[k])
    return out


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "export-since":
        from datetime import datetime, timezone
        cut = int(datetime.fromisoformat(sys.argv[4]).replace(tzinfo=timezone.utc).timestamp() * 1000)
        take, late = symbols_since(int(sys.argv[3]))
        print("symbols", take, "begin later", late, flush=True)
        for s in take:
            print(s, {k: int(np.isfinite(v).sum()) for k, v in export(Path(sys.argv[2]) / s, s, cut).items()}, flush=True)
        raise SystemExit
    if len(sys.argv) < 3 or sys.argv[1] != "export":
        raise SystemExit(__doc__)
    z = export(*sys.argv[2:4])
    print({k: int(np.isfinite(v).sum()) for k, v in z.items()})
