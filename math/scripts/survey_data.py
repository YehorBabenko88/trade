"""Data acquisition for the strategy survey (research only, no trading authority).

Two sources, both public archives:

* Bybit (the system's exchange): daily public-trade files
  ``https://public.bybit.com/trading/<SYM>/<SYM><YYYY-MM-DD>.csv.gz``. Each day
  is turned into 1m bars with Grid's own archive parser
  (``grid.archive_stream_parser.iter_minute_aggregates``, the code that fills
  ``candles_1m``) right after download, and the raw file is deleted. Bybit
  publishes no checksums: a day is accepted only if the gzip stream is complete
  (``gzip -t`` equivalent), the byte count matches Content-Length, and every
  trade parses.
* Binance USD-M futures (proxy market): monthly ``klines/1m`` and
  ``fundingRate`` zips from the official S3 mirror, each verified against its
  ``.CHECKSUM`` (sha256) before use.

Cache layout (shared with other agents; atomic ``mv`` into place, existing
files are skipped):

  <cache>/bybit/minute1m/<SYM>/<SYM><date>.csv      (derived 1m bars)
  <cache>/binance/data/futures/um/monthly/<kind>/<SYM>/...zip (+ .CHECKSUM)
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import hashlib
import io
import math
import os
import sys
import tempfile
import urllib.request
import zipfile

BYBIT = "https://public.bybit.com/trading"
BINANCE = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/data/futures/um/monthly"
# Bybit linear tick sizes (only used for the per-minute POC bucket).
TICK = {"BTCUSDT": 0.1, "ETHUSDT": 0.01, "SOLUSDT": 0.01, "BNBUSDT": 0.01, "XRPUSDT": 0.0001,
        "DOGEUSDT": 0.00001}
MINUTE_COLUMNS = ("t", "open", "high", "low", "close", "buy_volume", "sell_volume", "trade_count", "poc")


def _get(url, timeout=120):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        body = r.read()
        length = r.headers.get("Content-Length")
    if length is not None and int(length) != len(body):
        raise IOError(f"truncated download {url}: {len(body)} != {length}")
    return body


def _atomic_write(path, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".part-")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def days(start: dt.date, end: dt.date):
    d = start
    while d <= end:
        yield d
        d += dt.timedelta(days=1)


def bybit_minute_path(cache, symbol, day):
    return os.path.join(cache, "bybit", "minute1m", symbol, f"{symbol}{day.isoformat()}.csv")


def fast_minutes(raw_gz: bytes, symbol, tick_size):
    """Same minutes as Grid ``iter_minute_aggregates`` (oldest-first files),
    written for speed: one pass over the CSV lines, no per-trade datetime/dict.

    Semantics mirrored from ``grid.trade_archive_transform``: zero-size trades
    skipped, other invalid rows refused, duplicate trade IDs inside a minute
    dropped (conflicting duplicates refused), POC = first tick bucket with the
    largest volume. Returns None for newest-first files (the caller then uses
    Grid's parser). ``verify_against_grid`` checks equality on sample days.
    """
    text = gzip.decompress(raw_gz).decode("utf-8-sig", "replace")
    lines = text.split("\n")
    header = [h.strip().lower() for h in lines[0].split(",")]
    it, iside, isize, iprice = (header.index(k) for k in ("timestamp", "side", "size", "price"))
    iid = header.index("trdmatchid")
    tick = float(tick_size)
    out = []
    cur = None
    last_ts = None
    seen = {}
    o = h = l = c = 0.0
    buy = sell = 0.0
    n = 0
    prices = {}

    def flush():
        poc = max(prices, key=lambda p: prices[p][0] + prices[p][1])
        out.append((cur * 60_000, o, h, l, c, buy, sell, n, poc))

    for line in lines[1:]:
        if not line:
            continue
        f = line.split(",")
        x = float(f[it])
        if x > 1e14:
            x /= 1e6
        elif x > 1e11:
            x /= 1e3
        side = f[iside].capitalize()
        if side not in ("Buy", "Sell"):
            raise ValueError("archive trade missing taker side")
        price = float(f[iprice])
        size = float(f[isize])
        if size == 0 and math.isfinite(price) and price > 0:
            continue
        if not math.isfinite(price) or price <= 0 or not math.isfinite(size) or size <= 0:
            raise ValueError("invalid archive trade price or volume")
        tid = f[iid].strip()
        if not tid:
            raise ValueError("archive trade missing source ID")
        if last_ts is not None and x < last_ts:
            return None  # newest-first or unordered: use Grid's parser
        last_ts = x
        m = int(x // 60)
        if m != cur:
            if cur is not None:
                flush()
            cur, seen, prices = m, {}, {}
            o = h = l = c = price
            buy = sell = 0.0
            n = 0
        key = (x, price, size, side)
        if tid in seen:
            if seen[tid] != key:
                raise ValueError("conflicting archive trade ID")
            continue
        seen[tid] = key
        if price > h:
            h = price
        if price < l:
            l = price
        c = price
        n += 1
        if side == "Buy":
            buy += size
        else:
            sell += size
        t = round(price / tick) * tick
        z = prices.get(t)
        if z is None:
            z = prices[t] = [0.0, 0.0]
        z[side != "Buy"] += size  # per-side subtotals, summed like Grid's POC key
    if cur is not None:
        flush()
    return out


def grid_minutes(raw_gz: bytes, symbol, tick_size, workdir):
    """Grid's own parser (``grid.archive_stream_parser.iter_minute_aggregates``)."""
    from grid.archive_stream_parser import iter_minute_aggregates
    fd, rawpath = tempfile.mkstemp(dir=workdir, prefix=".raw-", suffix=".csv.gz")
    with os.fdopen(fd, "wb") as f:
        f.write(raw_gz)
    try:
        return [(int(m["ts"].timestamp() * 1000), m["open"], m["high"], m["low"], m["close"], m["buy_volume"],
                 m["sell_volume"], m["trade_count"], m["poc_price"])
                for m in iter_minute_aggregates(rawpath, symbol, tick_size)]
    finally:
        os.unlink(rawpath)


def verify_against_grid(raw_gz, symbol, workdir):
    fast = fast_minutes(raw_gz, symbol, TICK[symbol])
    ref = grid_minutes(raw_gz, symbol, TICK[symbol], workdir)
    return fast == ref, len(ref)


def fetch_bybit_day(cache, symbol, day, *, verify=False):
    """Download one Bybit trade day, derive 1m bars, drop the raw bytes."""
    out = bybit_minute_path(cache, symbol, day)
    if os.path.exists(out):
        return out, "cached"
    raw = _get(f"{BYBIT}/{symbol}/{symbol}{day.isoformat()}.csv.gz")
    workdir = os.path.join(cache, "bybit", "trading", symbol)
    os.makedirs(workdir, exist_ok=True)
    rows = fast_minutes(raw, symbol, TICK[symbol])
    how = "fast"
    if rows is None or verify:
        ref = grid_minutes(raw, symbol, TICK[symbol], workdir)
        if rows is not None and rows != ref:
            raise ValueError(f"fast minute aggregation differs from Grid parser {symbol} {day}")
        how = "grid" if rows is None else "fast=grid"
        rows = ref
    lo = int(dt.datetime.combine(day, dt.time(), dt.timezone.utc).timestamp() * 1000)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(MINUTE_COLUMNS)
    for r in rows:
        if not lo <= r[0] < lo + 86_400_000:
            raise ValueError(f"trade outside its day file {symbol} {day}")
        w.writerow((r[0], *map(repr, r[1:7]), r[7], repr(r[8])))
    _atomic_write(out, buf.getvalue().encode())
    return out, how


def binance_paths(cache, kind, symbol, month):
    if kind == "klines":
        rel = f"klines/{symbol}/1m/{symbol}-1m-{month}.zip"
    else:
        rel = f"fundingRate/{symbol}/{symbol}-fundingRate-{month}.zip"
    return f"{BINANCE}/{rel}", os.path.join(cache, "binance", "data", "futures", "um", "monthly", rel)


def fetch_binance(cache, kind, symbol, month):
    """Download + sha256-verify one monthly zip; returns (path, sha256)."""
    url, path = binance_paths(cache, kind, symbol, month)
    ck_path = path + ".CHECKSUM"
    if not os.path.exists(ck_path):
        _atomic_write(ck_path, _get(url + ".CHECKSUM"))
    expected = open(ck_path).read().split()[0].strip().lower()
    if os.path.exists(path):
        got = hashlib.sha256(open(path, "rb").read()).hexdigest()
        if got == expected:
            return path, got
    body = _get(url)
    got = hashlib.sha256(body).hexdigest()
    if got != expected:
        raise IOError(f"CHECKSUM mismatch {url}: {got} != {expected}")
    _atomic_write(path, body)
    return path, got


def read_binance_klines(path):
    """Rows (t, o, h, l, c, volume, quote_volume, trades, taker_buy_volume) from a verified zip."""
    with zipfile.ZipFile(path) as z:
        (name,) = [n for n in z.namelist() if n.endswith(".csv")]
        with z.open(name) as f:
            for row in csv.reader(io.TextIOWrapper(f, encoding="utf-8")):
                if not row or not row[0].isdigit():
                    continue  # header
                yield (int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5]),
                       float(row[7]), int(row[8]), float(row[9]))


def read_binance_funding(path):
    with zipfile.ZipFile(path) as z:
        (name,) = [n for n in z.namelist() if n.endswith(".csv")]
        with z.open(name) as f:
            for row in csv.reader(io.TextIOWrapper(f, encoding="utf-8")):
                if not row or not row[0].isdigit():
                    continue
                yield int(row[0]), float(row[2])


def read_bybit_minutes(path):
    with open(path) as f:
        r = csv.reader(f)
        next(r)
        for row in r:
            yield (int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5]),
                   float(row[6]), int(row[7]), float(row[8]))


def _bybit_worker(args):
    cache, symbol, day, verify = args
    try:
        return symbol, day.isoformat(), fetch_bybit_day(cache, symbol, day, verify=verify)[1]
    except Exception as exc:  # reported, never silently dropped
        return symbol, day.isoformat(), f"ERROR {type(exc).__name__}: {exc}"[:200]


def main(argv=None):
    import argparse
    from multiprocessing import Pool
    p = argparse.ArgumentParser()
    p.add_argument("source", choices=("bybit", "binance"))
    p.add_argument("--cache", required=True)
    p.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT,XRPUSDT,DOGEUSDT")
    p.add_argument("--start", default="2025-11-01")
    p.add_argument("--end", default="2026-11-30")
    p.add_argument("--procs", type=int, default=3)
    a = p.parse_args(argv)
    symbols = a.symbols.split(",")
    start, end = dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)
    if a.source == "bybit":
        # Newest days first, symbols interleaved: a partial run still covers a recent window.
        # The 1st of each month is also aggregated by Grid's parser and must match exactly.
        jobs = [(a.cache, s, d, d.day == 1) for d in sorted(days(start, end), reverse=True) for s in symbols]
        with Pool(a.procs) as pool:
            for sym, day, status in pool.imap_unordered(_bybit_worker, jobs):
                if status != "cached":
                    print(sym, day, status, flush=True)
    else:
        months = sorted({d.strftime("%Y-%m") for d in days(start, end)})
        for s in symbols:
            for m in months:
                for kind in ("klines", "fundingRate"):
                    path, sha = fetch_binance(a.cache, kind, s, m)
                    print(kind, s, m, sha, flush=True)


if __name__ == "__main__":
    sys.exit(main())
