"""Archive data for ``run_archive_strategies.py``: download, verify, aggregate.

Research tooling only (no orders, no production database).

Sources
-------
* **Bybit public trades** (the venue the system trades; the same daily files
  Grid's archive pipeline downloads, ``grid/grid/archive_discovery.py``):
  ``https://public.bybit.com/trading/<SYMBOL>/<SYMBOL><YYYY-MM-DD>.csv.gz``.
  Bybit publishes no checksum, so the SHA-256 of each download is recorded
  (identity, not authenticity). Each file is aggregated to one row per minute
  right after download, with the same rules as Grid
  (``grid/grid/trade_archive_transform.py``: zero-size trades skipped, trade id
  de-duplicated, taker side from ``side``) plus fields Grid discards today
  (turnover, large-trade volume, RPI trades, tick direction). The raw file is
  then deleted.
* **Binance USD-M futures** (S3 mirror of data.binance.vision) as a *proxy
  market*: 1m klines (with taker-buy volume), funding rate, ``metrics`` (OI,
  long/short ratios). Every zip is verified against its ``.CHECKSUM``.

The cache mirrors the remote paths; files are written to a temporary name and
renamed atomically, existing files are skipped (the cache is shared).
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import math
import os
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone

BINANCE_BASE = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/data"
BYBIT_BASE = "https://public.bybit.com/trading"
MINUTE_MS = 60_000
# A "large" trade: notional at or above this many quote units (USDT).
LARGE_NOTIONAL = {"BTCUSDT": 100_000.0, "ETHUSDT": 50_000.0}
DEFAULT_LARGE_NOTIONAL = 25_000.0
AGG_FIELDS = ("t", "open", "high", "low", "close", "buy_volume", "sell_volume", "trade_count", "buy_count",
              "sell_count", "turnover", "large_buy_volume", "large_sell_volume", "large_count", "rpi_count",
              "rpi_volume", "plus_tick_count", "minus_tick_count", "max_trade")


def _get(url, retries=4, timeout=120):
    last = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise FileNotFoundError(url) from None
            last = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            last = exc
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"download failed {url}: {last}")


def _atomic_write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".part-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass
        raise


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ----------------------------------------------------------------- Binance

def binance_fetch(cache, rel):
    """Download ``rel`` (path under /data) and its .CHECKSUM; verify; return
    {"path", "sha256", "verified"} or None when the file does not exist."""
    root = os.path.join(cache, "binance", "data")
    path = os.path.join(root, rel)
    cpath = path + ".CHECKSUM"
    if not os.path.exists(cpath):
        try:
            _atomic_write(cpath, _get(f"{BINANCE_BASE}/{rel}.CHECKSUM"))
        except FileNotFoundError:
            return None
    expected = open(cpath, encoding="ascii", errors="replace").read().split()[0].lower()
    if os.path.exists(path) and sha256_file(path) == expected:
        return {"path": path, "sha256": expected, "verified": True}
    data = _get(f"{BINANCE_BASE}/{rel}")
    digest = hashlib.sha256(data).hexdigest()
    if digest != expected:
        raise ValueError(f"CHECKSUM_MISMATCH {rel}: {digest} != {expected}")
    _atomic_write(path, data)
    return {"path": path, "sha256": digest, "verified": True}


def _zip_rows(path):
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if n.lower().endswith(".csv")]
        if len(names) != 1:
            raise ValueError(f"{path}: expected one CSV")
        with z.open(names[0]) as f:
            for row in csv.reader(io.TextIOWrapper(f, encoding="utf-8")):
                if row and row[0][:1].isdigit():
                    yield row


def months(first, last):
    y, m = first
    while (y, m) <= last:
        yield f"{y:04d}-{m:02d}"
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def binance_klines(cache, symbol, month_list, receipts):
    """1m klines -> candle rows and taker-volume aggregates (proxy tape)."""
    candles, tape = [], []
    for mo in month_list:
        rel = f"futures/um/monthly/klines/{symbol}/1m/{symbol}-1m-{mo}.zip"
        rec = binance_fetch(cache, rel)
        if rec is None:
            continue
        receipts.append({"file": rel, "sha256": rec["sha256"], "checksum_verified": True})
        for r in _zip_rows(rec["path"]):
            t = int(r[0])
            o, h, lo, c, v = (float(x) for x in r[1:6])
            buy = float(r[9])
            candles.append({"open_time": t, "open": o, "high": h, "low": lo, "close": c, "volume": v,
                            "turnover": float(r[7])})
            tape.append({"open_time": t, "buy_volume": max(0.0, buy), "sell_volume": max(0.0, v - buy),
                         "trade_count": int(r[8])})
    return candles, tape


def binance_funding(cache, symbol, month_list, receipts):
    out = []
    for mo in month_list:
        rel = f"futures/um/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{mo}.zip"
        rec = binance_fetch(cache, rel)
        if rec is None:
            continue
        receipts.append({"file": rel, "sha256": rec["sha256"], "checksum_verified": True})
        for r in _zip_rows(rec["path"]):
            # calc_time, funding_interval_hours, last_funding_rate
            out.append((int(r[0]) // 1000 * 1000, float(r[2])))
    return sorted(out)


def binance_metrics(cache, symbol, days, receipts, workers=8):
    """5-minute OI and long/short snapshots (daily files)."""
    from concurrent.futures import ThreadPoolExecutor
    rels = [f"futures/um/daily/metrics/{symbol}/{symbol}-metrics-{d.isoformat()}.zip" for d in days]
    with ThreadPoolExecutor(workers) as pool:
        recs = list(pool.map(lambda rel: (rel, binance_fetch(cache, rel)), rels))
    out = []
    for rel, rec in recs:
        if rec is None:
            continue
        receipts.append({"file": rel, "sha256": rec["sha256"], "checksum_verified": True})
        for r in _zip_rows(rec["path"]):
            # create_time, symbol, sum_open_interest, sum_open_interest_value,
            # count_toptrader_long_short_ratio, sum_toptrader_long_short_ratio,
            # count_long_short_ratio, sum_taker_long_short_vol_ratio
            try:
                t = int(datetime.strptime(r[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
            except ValueError:
                continue
            def num(x):
                try:
                    v = float(x)
                except ValueError:
                    return None
                return v if math.isfinite(v) else None
            out.append({"t": t, "oi": num(r[2]), "ls": num(r[6]), "top_ls": num(r[5])})
    out.sort(key=lambda x: x["t"])
    return out


# ----------------------------------------------------------------- Bybit

def _large_threshold(symbol):
    return LARGE_NOTIONAL.get(symbol, DEFAULT_LARGE_NOTIONAL)


def aggregate_bybit_rows(rows, symbol):
    """Per-minute aggregates of Bybit public-trade rows (dicts from the CSV).

    Same acceptance as Grid ``normalize_archive_trade``: seconds/ms/us
    timestamps, side Buy/Sell, zero-size trades skipped, duplicate trade ids
    dropped (a conflicting duplicate is an error)."""
    large = _large_threshold(symbol)
    minutes = {}
    profile = {}   # exact trade price -> [buy, sell]: the day's tick-level volume profile (Grid footprint)
    seen = {}
    current = None
    for raw in rows:
        x = float(raw["timestamp"])
        if x > 1e14:
            x /= 1e6
        elif x > 1e11:
            x /= 1e3
        side = str(raw.get("side") or "").capitalize()
        if side not in ("Buy", "Sell"):
            raise ValueError("archive trade missing taker side")
        price, size = float(raw["price"]), float(raw["size"])
        if size == 0 and math.isfinite(price) and price > 0:
            continue
        if not (math.isfinite(price) and price > 0 and math.isfinite(size) and size > 0):
            raise ValueError("invalid archive trade price or volume")
        tid = (raw.get("trdMatchID") or raw.get("trade_id") or raw.get("id") or "").strip()
        if not tid:
            raise ValueError("archive trade missing source ID")
        ms = int(x * 1000)
        t = ms // MINUTE_MS * MINUTE_MS
        if t != current:
            seen = {}
            current = t
        key = (ms, price, size, side)
        if tid in seen:
            if seen[tid] != key:
                raise ValueError("conflicting archive trade ID")
            continue
        seen[tid] = key
        level = profile.get(price)
        if level is None:
            level = profile[price] = [0.0, 0.0]
        level[0 if side == "Buy" else 1] += size
        m = minutes.get(t)
        notional = price * size
        if m is None:
            m = minutes[t] = {"t": t, "open": price, "high": price, "low": price, "close": price, "buy_volume": 0.0,
                              "sell_volume": 0.0, "trade_count": 0, "buy_count": 0, "sell_count": 0, "turnover": 0.0,
                              "large_buy_volume": 0.0, "large_sell_volume": 0.0, "large_count": 0, "rpi_count": 0,
                              "rpi_volume": 0.0, "plus_tick_count": 0, "minus_tick_count": 0, "max_trade": 0.0,
                              "_first": ms, "_last": ms}
        # Files are time ordered (newest-first files are reversed per minute
        # by Grid); open/close use the earliest/latest trade time.
        if ms < m["_first"]:
            m["_first"], m["open"] = ms, price
        if ms >= m["_last"]:
            m["_last"], m["close"] = ms, price
        m["high"] = max(m["high"], price)
        m["low"] = min(m["low"], price)
        m["trade_count"] += 1
        m["turnover"] += notional
        m["max_trade"] = max(m["max_trade"], size)
        if side == "Buy":
            m["buy_volume"] += size
            m["buy_count"] += 1
        else:
            m["sell_volume"] += size
            m["sell_count"] += 1
        if notional >= large:
            m["large_count"] += 1
            m["large_buy_volume" if side == "Buy" else "large_sell_volume"] += size
        if str(raw.get("RPI") or raw.get("rpi") or "0").strip() not in ("0", "", "false", "False"):
            m["rpi_count"] += 1
            m["rpi_volume"] += size
        tick = raw.get("tickDirection") or ""
        if tick.endswith("PlusTick"):
            m["plus_tick_count"] += 1
        elif tick.endswith("MinusTick"):
            m["minus_tick_count"] += 1
    out = []
    for t in sorted(minutes):
        m = minutes[t]
        m.pop("_first")
        m.pop("_last")
        out.append(m)
    return out, [[p, b, s_] for p, (b, s_) in sorted(profile.items())]


def bybit_day(cache, symbol, day):
    """Aggregate one Bybit trade day; returns the receipt (cached)."""
    rel = f"{symbol}/{symbol}{day.isoformat()}.csv.gz"
    agg_path = os.path.join(cache, "bybit", "agg1m", rel[:-len(".csv.gz")] + ".json.gz")
    if os.path.exists(agg_path):
        with gzip.open(agg_path, "rt") as f:
            return json.load(f)["receipt"]
    shared = os.path.join(cache, "bybit", "trading", rel)
    if os.path.exists(shared):
        # Another user of the shared cache keeps raw files: read, never delete.
        raw_path, owned, digest = shared, False, sha256_file(shared)
    else:
        try:
            data = _get(f"{BYBIT_BASE}/{rel}", timeout=600)
        except FileNotFoundError:
            return None
        digest = hashlib.sha256(data).hexdigest()
        # Our raw copy lives only while it is aggregated, in a private directory.
        raw_path, owned = os.path.join(cache, "bybit", ".archive-strategies-raw", rel), True
        _atomic_write(raw_path, data)
        del data
    try:
        with gzip.open(raw_path, "rt", encoding="utf-8-sig", newline="") as f:
            rows, profile = aggregate_bybit_rows(csv.DictReader(f), symbol)
    finally:
        if owned:
            os.remove(raw_path)
    receipt = {"file": f"trading/{rel}", "sha256": digest, "checksum_verified": False,
               "checksum_note": "Bybit publishes no checksum; SHA-256 of the download recorded",
               "minutes": len(rows), "trades": sum(r["trade_count"] for r in rows),
               "rpi_trades": sum(r["rpi_count"] for r in rows)}
    payload = json.dumps({"receipt": receipt, "fields": list(AGG_FIELDS),
                          "rows": [[r[k] for k in AGG_FIELDS] for r in rows], "profile": profile},
                         separators=(",", ":"))
    _atomic_write(agg_path, gzip.compress(payload.encode(), 6))
    return receipt


def bybit_minutes(cache, symbol, day):
    """(minute rows, day profile [[price, buy, sell]]) of a cached day, or None."""
    rel = f"{symbol}/{symbol}{day.isoformat()}"
    path = os.path.join(cache, "bybit", "agg1m", rel + ".json.gz")
    if not os.path.exists(path):
        return None
    with gzip.open(path, "rt") as f:
        doc = json.load(f)
    return [dict(zip(doc["fields"], r)) for r in doc["rows"]], doc["profile"]


def days_between(first, last):
    d = first
    while d <= last:
        yield d
        d += timedelta(days=1)


def fetch_bybit(cache, symbols, first, last, workers=3, log=print):
    from concurrent.futures import ProcessPoolExecutor
    jobs = [(s, d) for s in symbols for d in days_between(first, last)]
    receipts = []
    with ProcessPoolExecutor(workers) as pool:
        for (s, d), rec in zip(jobs, pool.map(bybit_day, [cache] * len(jobs), [s for s, _ in jobs],
                                              [d for _, d in jobs])):
            if rec is not None:
                receipts.append(rec)
            if d.day == 1 or d == last:
                log(f"bybit {s} {d} done")
    return receipts


def parse_day(s):
    return date.fromisoformat(s)
