"""What other places know about BTC: spot and futures of Binance, Coinbase, forced closings on Bitfinex, positions of large traders.

    python -m strategy_audit.outside fetch <directory> [source ...]      (outside/<source>-YYYY-MM.npz, once per finished month)
    python -m strategy_audit.outside trickle <directory> <seconds>       (liquidations; the service does it while it waits)

Everything the engine had came from one exchange, and the strength of its findings did not foretell their test (``needs``).
These are free public records without a key, since 2020:

    spot, futures   Binance BTCUSDT minutes with the volume of aggressive buyers (archive files, checked by their checksum)
    coinbase        BTC-USD minutes: where American money trades
    forced          positions closed by force on Bitfinex, BTC pairs; one exchange, a sample and not the whole market
    large           Binance futures every 5 minutes: open interest, long/short of large traders and of all accounts

A value counts as known one minute after its minute, ``large`` ten minutes after its time. Daily flows to exchanges are left
out: they are revised afterwards. Only finished days are read; the month that is not over is read again.
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from . import hypothesis_language as hl
from .data import DAY, MIN, last_known

BINANCE = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/data"
COINBASE = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
BITFINEX = "https://api-pub.bitfinex.com/v2/liquidations/hist"
AGENT, FIRST, LARGEST = "market-data-reader/1.0", (2020, 1), 40_000_000
PAIRS = ("tBTCUSD", "tBTCUST", "tBTCF0:USTF0")
EVERY = 20 * 3600                        # seconds between two visits of the service
LATE_LARGE = 10 * MIN
GAP = 21                                 # seconds between two pages of Bitfinex


def get(url, tries=5, sleep=time.sleep):
    """The bytes of a page; None when there is none (404)."""
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT}), timeout=60) as r:
                body = r.read(LARGEST + 1)
            if len(body) > LARGEST:
                raise ValueError(f"too large: {url}")
            return body
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code not in (429, 500, 502, 503, 504) or k == tries - 1:
                raise
            sleep(30 if exc.code == 429 else 3 * (k + 1))
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if k == tries - 1:
                raise
            sleep(3 * (k + 1))


def table(path, get=get):
    """Rows of the one CSV in an archive of Binance, compared with its checksum; None when it does not exist."""
    body = get(f"{BINANCE}/{path}")
    if body is None:
        return None
    told = get(f"{BINANCE}/{path}.CHECKSUM")
    if told is None or hashlib.sha256(body).hexdigest() != told.split()[0].decode():
        raise ValueError(f"checksum of {path}")
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        lines = z.read(z.namelist()[0]).decode().splitlines()
    return [x.split(",") for x in lines if x and (x[0].isdigit())]


def days(year, month, until):
    """Finished days of a month as text."""
    d, out = datetime(year, month, 1, tzinfo=timezone.utc), []
    while d.month == month and d.timestamp() * 1000 + DAY <= until:
        out.append(d.strftime("%Y-%m-%d"))
        d += timedelta(days=1)
    return out


def ends(year, month):
    a = datetime(year, month, 1, tzinfo=timezone.utc)
    b = datetime(year + month // 12, month % 12 + 1, 1, tzinfo=timezone.utc)
    return int(a.timestamp() * 1000), int(b.timestamp() * 1000)


def klines(kind):
    def read(year, month, until, get=get):
        name = f"BTCUSDT-1m-{year}-{month:02d}"
        rows = table(f"{kind}/monthly/klines/BTCUSDT/1m/{name}.zip", get) if ends(year, month)[1] <= until else None
        if rows is None:
            rows = []
            for day in days(year, month, until):
                rows += table(f"{kind}/daily/klines/BTCUSDT/1m/BTCUSDT-1m-{day}.zip", get) or []
        x = np.array([[r[0], r[4], r[5], r[9]] for r in rows], "f8").reshape(-1, 4)
        t = np.where(x[:, 0] > 1e14, x[:, 0] // 1000, x[:, 0]).astype("i8")                       # microseconds since 2025
        return {"t": t, "c": x[:, 1], "v": x[:, 2], "buy": x[:, 3]}
    return read


def large(year, month, until, get=get):
    with ThreadPoolExecutor(6) as pool:
        parts = list(pool.map(lambda d: table(f"futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-{d}.zip", get) or [], days(year, month, until)))
    number = lambda s: float(s.strip('"')) if s.strip('"') else np.nan                                 # noqa: E731
    rows = sorted((int(datetime.fromisoformat(r[0] + "+00:00").timestamp() * 1000), number(r[2]), number(r[5]), number(r[6])) for p in parts for r in p)
    x = np.array(rows, "f8").reshape(-1, 4)
    keep = np.r_[True, np.diff(x[:, 0]) > 0] if len(x) else slice(0)
    return {"t": x[keep, 0].astype("i8"), "oi": x[keep, 1], "top": x[keep, 2], "all": x[keep, 3]}


def coinbase(year, month, until, get=get, gap=.12):
    a, b = ends(year, month)
    b, step = min(b, until // DAY * DAY), 300 * MIN
    stamp = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")      # noqa: E731

    def one(at):
        time.sleep(2 * gap)
        body = get(COINBASE + "?" + urllib.parse.urlencode({"granularity": 60, "start": stamp(at), "end": stamp(min(b, at + step) - MIN)}))
        return [(r[0] * 1000, r[4], r[5]) for r in json.loads(body or b"[]")]
    with ThreadPoolExecutor(2) as pool:
        rows = sorted({r for part in pool.map(one, range(a, b, step)) for r in part if a <= r[0] < b})
    x = np.array(rows, "f8").reshape(-1, 3)
    return {"t": x[:, 0].astype("i8"), "c": x[:, 1], "v": x[:, 2]}


def openings(rows):
    """[(position, time, usd closed by force: longs above 0, shorts below)] of BTC; a row that opens a closing, not its later fills."""
    return [(r[1], r[2], r[5] * r[6]) for r in rows if r[4] in PAIRS and r[8] == 0 and r[5] and r[6]]


def trickle(directory, seconds, now=None, get=get, sleep=time.sleep, clock=time.monotonic):
    """Reads liquidations for so many seconds, or sleeps when there is nothing to read. The exchange allows three pages a minute, so all years take
    days: the place reached is kept in ``forced.json``, the rows in ``forced.csv``."""
    end, state, file = clock() + seconds, forced_state(directory), folder(directory) / "forced.json"
    until = int((now or time.time()) * 1000) // DAY * DAY
    while clock() + GAP < end and state["at"] < until:
        began = clock()
        body = get(BITFINEX + "?" + urllib.parse.urlencode({"start": state["at"], "end": until - 1, "limit": 500, "sort": 1}))
        rows = [r[0] for r in json.loads(body)]
        found = openings(rows)
        if found:
            with open(folder(directory) / "forced.csv", "a", encoding="ascii", newline="\n") as f:
                f.writelines(f"{i},{t},{usd:.2f}\n" for i, t, usd in found)
        # A page may be short in the middle of the years, so a short one ends nothing. One that brings nothing later than its own
        # beginning is stepped over: by a moment, by a day when it is empty.
        last = max((r[2] for r in rows), default=None)
        state["at"] = min(until, state["at"] + DAY if last is None else max(last, state["at"] + 1))
        part = file.with_suffix(".part")
        part.write_text(json.dumps(state), encoding="utf-8")
        part.replace(file)
        sleep(max(0, GAP - (clock() - began)))
    sleep(max(0, end - clock()))
    return state


def forced_state(directory):
    file = folder(directory) / "forced.json"
    return json.loads(file.read_text(encoding="utf-8")) if file.exists() else {"at": ends(*FIRST)[0]}


def forced(directory, last):
    """USD of longs and shorts closed by force per minute; None until the years up to ``last`` (three days less) are whole."""
    file, at = folder(directory) / "forced.csv", forced_state(directory)["at"]
    if at < last - 3 * DAY or not file.exists():
        return None
    rows = {tuple(line.split(",")) for line in file.read_text(encoding="ascii").splitlines()}          # pages overlap
    t, usd = np.array([int(r[1]) for r in rows], "i8") // MIN * MIN, np.array([float(r[2]) for r in rows])
    minutes, k = np.unique(t, return_inverse=True)
    return {"t": minutes, "longs": np.bincount(k, np.maximum(usd, 0)), "shorts": np.bincount(k, np.maximum(-usd, 0)), "until": np.array([at], "i8")}


SOURCES = {"spot": klines("spot"), "futures": klines("futures/um"), "large": large, "coinbase": coinbase}


def folder(directory):
    out = Path(directory) / "outside"
    out.mkdir(parents=True, exist_ok=True)
    return out


def fetch(directory, *sources, now=None, log=print):
    """Reads what is missing. A finished month is read once, the present one again."""
    until = int((now or time.time()) * 1000) // DAY * DAY
    for name in sources or SOURCES:
        year, month = FIRST
        while ends(year, month)[0] < until:
            file, over = folder(directory) / f"{name}-{year}-{month:02d}.npz", ends(year, month)[1] <= until - 2 * DAY
            if not file.exists() or not over or file.stat().st_mtime * 1000 < ends(year, month)[1] + 2 * DAY:
                got = SOURCES[name](year, month, until)
                part = file.with_suffix(".part.npz")
                np.savez_compressed(part, **got)
                part.replace(file)
                log(name, f"{year}-{month:02d}", len(got["t"]), "rows", flush=True)
            year, month = year + month // 12, month % 12 + 1


def load(directory, name):
    files = sorted(folder(directory).glob(f"{name}-????-??.npz"))
    parts = []
    for f in files:
        with np.load(f) as z:
            parts.append({k: z[k] for k in z.files})
    return {k: np.concatenate([p[k] for p in parts]) for k in parts[0]} if parts else None


# ------------------------------------------------------------------ words

SCALES, LATE, WHOLE = (5, 60, 240), 24, 96
FIELDS = ("PLACES", "FORCED", "CROWD")


def on(minutes, rows, *names):
    """Values of the rows at the minutes of the history (NaN: none)."""
    k = np.searchsorted(minutes, rows["t"])
    ok = k < len(minutes)
    ok[ok] &= minutes[k[ok]] == rows["t"][ok]
    out = np.full((len(names), len(minutes)), np.nan)
    for i, n in enumerate(names):
        out[i, k[ok]] = rows[n][ok]
    return out


class Sums:
    """Sum of a series over the ``n`` minutes before each moment; NaN when less than 80 % of them is known."""

    def __init__(self, x):
        known = np.isfinite(x)
        self.sum, self.known = np.r_[0, np.cumsum(np.where(known, x, 0))], np.r_[0, np.cumsum(known)]

    def over(self, fill, n, mean=False):
        a = np.maximum(fill - n, 0)
        k = self.known[fill] - self.known[a]
        out = np.where((k >= .8 * n) & (fill >= n), self.sum[fill] - self.sum[a], np.nan)
        return out / np.maximum(k, 1) if mean else out


def words(directory, m, fill):
    """{word: value before the open of each minute ``fill``}; empty while nothing has been fetched."""
    got = {name: load(directory, name) for name in SOURCES}
    if any(v is None for v in got.values()):
        return {}
    t = m["t"]
    got["forced"] = forced(directory, int(t[-1]))
    spot, spot_v, spot_buy = on(t, got["spot"], "c", "v", "buy")
    fut, fut_v, fut_buy = on(t, got["futures"], "c", "v", "buy")
    cb, cb_v = on(t, got["coinbase"], "c", "v")
    longs = shorts = np.full(len(t), np.nan)
    if got["forced"]:
        covered = t < got["forced"]["until"].max()
        longs, shorts = (np.where(covered, np.nan_to_num(x), np.nan) for x in on(t, got["forced"], "longs", "shorts"))
    with np.errstate(invalid="ignore", divide="ignore"):
        big = {k: np.log(last_known(got["large"]["t"] + LATE_LARGE, np.where(got["large"][k] > 0, got["large"][k], np.nan), t, 60 * MIN)) for k in ("oi", "top", "all")}
        s = {"american": Sums(np.log(cb / spot)), "gap": Sums(np.log(m["c"] / fut)), "spot_v": Sums(spot_v), "spot_buy": Sums(spot_buy), "fut_v": Sums(fut_v), "fut_buy": Sums(fut_buy),
             "cb_v": Sums(np.where(np.isfinite(spot_v), np.nan_to_num(cb_v), np.nan)), "longs": Sums(longs), "shorts": Sums(shorts), "top": Sums(big["top"]), "against": Sums(big["top"] - big["all"])}
        out = {}
        for width in SCALES:
            for part, bars in (("late", LATE), ("whole", WHOLE)):
                n = width * bars
                v = {k: x.over(fill, n, k in ("american", "gap", "top", "against")) for k, x in s.items()}
                before = {k: s[k].over(np.maximum(fill - n, 0), n, True) for k in ("american", "top")}
                past = np.where(fill > n, big["oi"][np.maximum(fill - 1 - n, 0)], np.nan)
                values = {"PLACES.american": v["american"], "PLACES.american_turn": v["american"] - before["american"], "PLACES.spot_delta": 2 * v["spot_buy"] / v["spot_v"] - 1,
                          "PLACES.futures_delta": 2 * v["fut_buy"] / v["fut_v"] - 1, "PLACES.spot_share": np.log(v["spot_v"] / v["fut_v"]), "PLACES.american_share": np.log(v["cb_v"] / v["spot_v"]),
                          "PLACES.gap": v["gap"], "FORCED.size": np.log1p(v["longs"] + v["shorts"]), "FORCED.side": (v["shorts"] - v["longs"]) / (v["shorts"] + v["longs"] + 1e4),
                          "CROWD.large": v["top"], "CROWD.against": v["against"], "CROWD.large_turn": v["top"] - before["top"], "CROWD.interest": big["oi"][fill - 1] - past}
                out.update({f"{k}_{part}@{width}": np.where(np.isfinite(x), x, np.nan) for k, x in values.items() if got["forced"] or not k.startswith("FORCED")})
    return out


def signature(directory):
    at = forced_state(directory)["at"]
    return "|".join([f"{f.name}:{f.stat().st_mtime_ns}" for f in sorted(folder(directory).glob("*-????-??.npz"))] + [f"forced:{at if at > time.time() * 1000 - 9 * DAY else 0}"])


def atoms(directory, m, fill):
    """{word: places}, computed again only when a file, the minutes or the moments changed."""
    from .run_hypotheses import save
    target, now = folder(directory) / "atoms.npz", signature(directory)
    if target.exists():
        with np.load(target) as f:
            if str(f["signature"]) == now and int(f["last"]) == int(m["t"][-1]) and np.array_equal(f["fill"], fill):
                return dict(zip(f["words"].tolist(), f["atoms"]))
    out = {w: hl.places(v) for w, v in words(directory, m, fill).items()}
    if out:
        save(target, lambda p: np.savez(p, signature=now, last=int(m["t"][-1]), fill=fill, words=np.array(list(out)), atoms=np.stack(list(out.values()))))
    return out


def refresh(directory, now=None):
    """The newest finished days, once in ``EVERY`` seconds; nothing before a first ``fetch`` by hand (it takes most of an hour)."""
    files = {name: sorted(folder(directory).glob(f"{name}-????-??.npz")) for name in SOURCES}
    if all(files.values()) and min(f[-1].stat().st_mtime for f in files.values()) < (now or time.time()) - EVERY:
        fetch(directory, now=now)


def until(directory):
    """Time of the oldest among the newest records of all sources, or None."""
    last = []
    for name in SOURCES:
        files = sorted(folder(directory).glob(f"{name}-????-??.npz"))
        if not files:
            return None
        with np.load(files[-1]) as z:
            last.append(int(z["t"][-1]) if len(z["t"]) else 0)
    return min(last)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "trickle":
        raise SystemExit(print(trickle(sys.argv[2], float(sys.argv[3]))))
    if len(sys.argv) < 3 or sys.argv[1] != "fetch" or set(sys.argv[3:]) - set(SOURCES):
        raise SystemExit(__doc__)
    fetch(*sys.argv[2:])
