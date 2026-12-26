"""Minute CSVs of Bybit's public trade archive -> ``minutes.npz`` as ``data.load`` reads it.

    python -m strategy_audit.cache_minutes <csv directory> <directory>

The CSVs (one per UTC day, ``<SYMBOL><YYYY-MM-DD>.csv``) hold the aggregated
trades of each minute: ``t,open,high,low,close,buy_volume,sell_volume,
trade_count,poc``. ``v`` is buy + sell. There is no open interest, premium,
account ratio or funding in them: those columns are NaN, so the engine pays no
funding on these minutes (its targets still plan for 1 bp per settlement).
Minutes without trades are not in the files; ``data.resample`` keeps only
complete bars, so such a minute removes its bar.
"""
from __future__ import annotations

import csv
import os
import sys
from pathlib import Path

import numpy as np

COLUMNS = ("t", "open", "high", "low", "close", "buy_volume", "sell_volume", "trade_count", "poc")


def read(folder):
    rows = []
    for f in sorted(Path(folder).glob("*.csv")):
        with f.open(newline="", encoding="utf-8") as fh:
            r = csv.reader(fh)
            if tuple(next(r)) != COLUMNS:
                raise ValueError(f"{f.name}: other columns")
            rows.extend(tuple(float(x) for x in row) for row in r if row)
    a = np.array(rows, "f8").reshape(-1, len(COLUMNS))
    a = a[np.argsort(a[:, 0], kind="stable")]
    keep = np.r_[True, np.diff(a[:, 0]) > 0]
    a = a[keep]
    if (a[:, 0] % 60_000).any():
        raise ValueError("times are not whole minutes")
    return a


def convert(folder, directory):
    a = read(folder)
    t = a[:, 0].astype("i8")
    n = len(t)
    nan = np.full(n, np.nan)
    out = {"t": t, "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4], "buy": a[:, 5], "sell": a[:, 6],
           "v": a[:, 5] + a[:, 6], "n": a[:, 7], "poc": a[:, 8], "oi": nan, "basis": nan.copy(), "lsr": nan.copy(),
           "funding": nan.copy()}
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    part = directory / f"minutes.{os.getpid()}.part.npz"
    np.savez(part, **out)
    os.replace(part, directory / "minutes.npz")
    return out


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    z = convert(*sys.argv[1:])
    print(len(z["t"]), "minutes from", np.datetime64(int(z["t"][0]), "ms"), "to", np.datetime64(int(z["t"][-1]), "ms"))
