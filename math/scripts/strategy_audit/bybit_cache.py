"""Minutes of the shared Bybit trade cache in the format of ``strategy_audit.data`` (research only).

    python -m strategy_audit.bybit_cache <cache> <directory> SYMBOL [SYMBOL ...]

``<cache>/bybit/minute1m/<SYM>/<SYM><date>.csv`` holds one row per minute with
trades, made from Bybit's public trade files (``scripts/survey_data.py``):
``t, open, high, low, close, buy_volume, sell_volume, trade_count, poc``.
Bybit's own funding, open interest, account ratio and premium are NOT in it:

* ``funding``: Binance USD-M settlements (``monthly/fundingRate``), a PROXY;
* ``oi`` and ``lsr``: Binance's 5 min metrics (``daily/metrics``: open interest
  and the long/short account ratio), a PROXY, each taken as known 5 min after
  its stamp (the stamp may be the start of its period);
* ``basis``: none (NaN). There is no order book either.

Writes ``<directory>/<SYM>/minutes.npz`` and ``sources.json`` that says which
column is the exchange's own, which a proxy and which missing.
"""
from __future__ import annotations

import csv
import io
import json
import os
import sys
import zipfile
from pathlib import Path

import numpy as np

from . import data

METRICS_LAG = 5 * data.MIN
SOURCES = {"o h l c v buy sell n poc": "bybit public trades", "funding": "binance proxy", "oi": "binance proxy",
           "lsr": "binance proxy", "basis": "no data", "book": "no data"}


def _minutes(folder, symbol):
    rows = []
    for f in sorted(Path(folder).glob(f"{symbol}????-??-??.csv")):
        with f.open(newline="", encoding="utf-8") as fh:
            r = csv.reader(fh)
            next(r, None)
            rows += [[float(x) if x else np.nan for x in row] for row in r if row]
    a = np.array(rows, "f8").reshape(-1, 9)
    a = a[np.argsort(a[:, 0], kind="stable")]
    a = a[np.r_[True, np.diff(a[:, 0]) > 0]]
    return a


def _zipped_csv(files, columns):
    out = []
    for f in files:
        try:
            with zipfile.ZipFile(f) as z:
                text = z.read(z.namelist()[0]).decode("utf-8")
        except (zipfile.BadZipFile, OSError, IndexError):
            continue                     # an unreadable day stays missing
        rows = list(csv.reader(io.StringIO(text)))
        if not rows:
            continue
        head = rows[0]
        if not all(c in head for c in columns):
            continue
        k = [head.index(c) for c in columns]
        out += [[r[j] for j in k] for r in rows[1:] if len(r) == len(head)]
    return out


def _stamp(x):
    if x.replace(".", "").isdigit():
        return int(float(x))
    return int(np.datetime64(x.replace(" ", "T"), "ms").astype("i8"))


def build(cache, symbol):
    cache = Path(cache)
    a = _minutes(cache / "bybit" / "minute1m" / symbol, symbol)
    if not len(a):
        raise ValueError(f"no minutes of {symbol}")
    t = a[:, 0].astype("i8")
    out = dict(zip(("o", "h", "l", "c", "buy", "sell", "n", "poc"), a[:, 1:].T), t=t)
    out["v"] = out["buy"] + out["sell"]
    um = cache / "binance" / "data" / "futures" / "um"
    f = _zipped_csv(sorted((um / "monthly" / "fundingRate" / symbol).glob("*.zip")), ("calc_time", "last_funding_rate"))
    ft = np.array([_stamp(r[0]) // data.MIN * data.MIN for r in f], "i8")
    fr = np.array([float(r[1]) for r in f], "f8")
    order = np.argsort(ft, kind="stable")
    out["funding"] = data.funding_settlements(t, ft[order], fr[order]) if len(ft) else np.full(len(t), np.nan)
    mt = _zipped_csv(sorted((um / "daily" / "metrics" / symbol).glob("*.zip")), ("create_time", "sum_open_interest", "count_long_short_ratio"))
    known = np.array([_stamp(r[0]) for r in mt], "i8") + METRICS_LAG
    order = np.argsort(known, kind="stable")
    for name, col in (("oi", 1), ("lsr", 2)):
        v = np.array([float(r[col]) if r[col] else np.nan for r in mt], "f8")[order]
        out[name] = data.last_known(known[order], v, t, 30 * data.MIN) if len(v) else np.full(len(t), np.nan)
    out["basis"] = np.full(len(t), np.nan)
    return out


def main(cache, directory, *symbols):
    for symbol in symbols:
        m = build(cache, symbol)
        folder = Path(directory) / symbol
        folder.mkdir(parents=True, exist_ok=True)
        part = folder / "minutes.part.npz"
        np.savez(part, **m)
        os.replace(part, folder / "minutes.npz")
        (folder / "sources.json").write_text(json.dumps(SOURCES, indent=1), encoding="utf-8")
        print(symbol, len(m["t"]), "minutes;", {k: int(np.isfinite(m[k]).sum()) for k in ("buy", "funding", "oi", "lsr")}, flush=True)


if __name__ == "__main__":
    if len(sys.argv) < 4:
        raise SystemExit(__doc__)
    main(*sys.argv[1:])
