"""Cluster bars and patterns of the whole history, stored and kept current.

``cluster_bars`` (migration 82): footprint bars of 5m, 15m, 1h, 4h and 1d with
their price levels; ``cluster_events``: the patterns of ``grid.cluster_patterns``
with ``known_at``; ``cluster_days``: what every finished day was built from.

Sources of a day, best first: the kept Bybit trade file (everything), the live
``footprint_1m`` (no large trades, no delta path), ``footprint_profile_1h`` for
the days before the first trade file (1h and longer only).

``ClusterJob`` runs in the archive service: every minute the closed live bars,
then finished days that are missing or can now be built from their trade file.
``python -m grid.cluster_history --workers 3`` does the finished days faster.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import cluster_bars as cb
from . import cluster_patterns as cp
from .background_guard import background_work_allowed
from .config import settings
from .download_retry import wait_or_stop

log = logging.getLogger("cluster_history")
UTC = timezone.utc
LIVE_DELAY_MS = 60_000          # the last minute of a bar reaches the database some seconds late
LIVE_DAYS = 3                   # a longer outage is left to the trade files
PATTERN_DAYS = 40               # 1d bars loaded for yesterday's value and naked POCs

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS cluster_bars(
    symbol text NOT NULL, tf text NOT NULL, ts timestamptz NOT NULL,
    open double precision NOT NULL, high double precision NOT NULL, low double precision NOT NULL, close double precision NOT NULL,
    buy_volume double precision NOT NULL, sell_volume double precision NOT NULL, trades bigint NOT NULL,
    delta_high double precision, delta_low double precision, big_buy double precision, big_sell double precision,
    poc double precision, val double precision, vah double precision,
    minutes integer NOT NULL, complete boolean NOT NULL, source text NOT NULL,
    step double precision NOT NULL, first_level integer NOT NULL, buys real[] NOT NULL, sells real[] NOT NULL,
    PRIMARY KEY(symbol,tf,ts))""",
    """CREATE TABLE IF NOT EXISTS cluster_events(
    symbol text NOT NULL, tf text NOT NULL, ts timestamptz NOT NULL, pattern text NOT NULL, direction smallint NOT NULL,
    price double precision NOT NULL, strength double precision NOT NULL, features jsonb NOT NULL DEFAULT '{}'::jsonb,
    known_at timestamptz NOT NULL, rules_version integer NOT NULL,
    PRIMARY KEY(symbol,tf,ts,pattern,direction,price))""",
    """CREATE TABLE IF NOT EXISTS cluster_days(
    symbol text NOT NULL, day date NOT NULL, source text NOT NULL, rules_version integer NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(symbol,day))""",
    # What followed a pattern in the past, written by math/scripts/strategy_audit/run_clusters.py.
    """CREATE TABLE IF NOT EXISTS cluster_pattern_stats(
    symbol text NOT NULL, tf text NOT NULL, pattern text NOT NULL, direction smallint NOT NULL, horizon_minutes integer NOT NULL,
    events integer NOT NULL, mean_bps double precision, ci_low_bps double precision, ci_high_bps double precision,
    usual_bps double precision, hit_rate double precision, first_ts timestamptz, last_ts timestamptz,
    rules_version integer NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(symbol,tf,pattern,direction,horizon_minutes))""",
    # Minutes of the archived order book (math/scripts/strategy_audit/store_book.py); depths in USD.
    # The live collection has its own table, orderbook_minute_1m.
    """CREATE TABLE IF NOT EXISTS orderbook_history_1m(
    symbol text NOT NULL, ts timestamptz NOT NULL,
    mid double precision, spread_bps real, reach_bps real, resolved real, bid_5 real, ask_5 real, bid_20 real, ask_20 real,
    bid_100 real, ask_100 real, bid_500 real, ask_500 real, wall_bid_bps real, wall_bid_usd real, wall_bid_age_s real, wall_bid_left real,
    wall_ask_bps real, wall_ask_usd real, wall_ask_age_s real, wall_ask_left real, samples real, near_bid_avg real, near_bid_min real, near_ask_avg real,
    near_ask_min real, spread_avg real, spread_max real, eaten_bid real, eaten_ask real, pulled_bid real, pulled_ask real,
    PRIMARY KEY(symbol,ts))""",
]

COLUMNS = ("symbol", "tf", "ts", "open", "high", "low", "close", "buy_volume", "sell_volume", "trades", "delta_high", "delta_low",
           "big_buy", "big_sell", "poc", "val", "vah", "minutes", "complete", "source", "step", "first_level", "buys", "sells")
BAR_SQL = (f"INSERT INTO cluster_bars({','.join(COLUMNS)}) VALUES({','.join(f'${i + 1}' for i in range(len(COLUMNS)))}) "
           f"ON CONFLICT(symbol,tf,ts) DO UPDATE SET {','.join(f'{c}=EXCLUDED.{c}' for c in COLUMNS[3:])}")
EVENT_SQL = """INSERT INTO cluster_events(symbol,tf,ts,pattern,direction,price,strength,features,known_at,rules_version)
  VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,$10) ON CONFLICT DO NOTHING"""


def at(ms):
    return datetime.fromtimestamp(ms / 1000, UTC)


def ms(t):
    return round(t.timestamp() * 1000)


def day_ms(day):
    return ms(datetime(day.year, day.month, day.day, tzinfo=UTC))


def bar_row(symbol, b):
    poc, val, vah = cp.levels(b) or (None, None, None)
    return (symbol, b.tf, at(b.t), b.open, b.high, b.low, b.close, b.buy, b.sell, b.trades, b.delta_high, b.delta_low,
            b.big_buy, b.big_sell, poc, val, vah, b.minutes, b.complete, b.source, b.step, b.first, b.buys, b.sells)


def from_row(r):
    return cb.Bar(r["tf"], ms(r["ts"]), r["step"], r["open"], r["high"], r["low"], r["close"], r["first_level"],
                  list(r["buys"]), list(r["sells"]), r["trades"], r["delta_high"], r["delta_low"], r["big_buy"], r["big_sell"],
                  r["minutes"], r["complete"], r["source"])


def event_row(symbol, b, e):
    return (symbol, b.tf, at(b.t), e.pattern, e.direction, e.price, e.strength, json.dumps(e.features), at(b.end), cp.RULES_VERSION)


def trade_file(root, symbol, day):
    return Path(root) / "trade-history" / symbol / f"{day.isoformat()}.gz"


def trade_days(root, symbol):
    out = set()
    for p in (Path(root) / "trade-history" / symbol).glob("????-??-??.gz"):
        try:
            out.add(date.fromisoformat(p.name[:10]))
        except ValueError:
            pass
    return out


def build_file(path, day):
    """All bars of a day from its trade file (CPU only: runs in a thread or a process)."""
    return cb.from_trades(cb.read_trades(path), day_ms(day))


async def candles(con, symbol, start, end):
    rows = await con.fetch("""SELECT ts,open,high,low,close,COALESCE(trade_count,0) AS n,quality_status FROM candles_1m
      WHERE symbol=$1 AND ts>=$2 AND ts<$3 AND open IS NOT NULL ORDER BY ts""", symbol, start, end)
    return [(ms(r["ts"]), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), int(r["n"]),
             r["quality_status"] in ("GOOD", "ARCHIVE")) for r in rows]


async def cells(con, table, symbol, start, end, step, minutes):
    """Stored price cells summed to bars of ``minutes`` and levels of ``step`` in the database."""
    rows = await con.fetch(f"""SELECT date_bin('{int(minutes)} minutes',ts,TIMESTAMPTZ '1970-01-01 00:00:00+00') AS t,
      floor(price/$4::numeric)::bigint AS k, sum(buy_volume)::float8 AS b, sum(sell_volume)::float8 AS s
      FROM {table} WHERE symbol=$1 AND ts>=$2 AND ts<$3 GROUP BY 1,2""", symbol, start, end, repr(step), timeout=120)
    return [(ms(r["t"]), r["k"] * step + step / 2, r["b"] or 0.0, r["s"] or 0.0) for r in rows]


async def _write(con, symbol, bars, events=()):
    await con.executemany(BAR_SQL, [bar_row(symbol, b) for b in bars])
    if events:
        await con.executemany(EVENT_SQL, events)


async def store_day(pool, symbol, day, found, source):
    async with pool.acquire() as con, con.transaction():
        lo, hi = at(day_ms(day)), at(day_ms(day) + cb.DAY_MS)
        await con.execute("DELETE FROM cluster_bars WHERE symbol=$1 AND ts>=$2 AND ts<$3", symbol, lo, hi)
        await _write(con, symbol, [b for bars in found.values() for b in bars])
        await con.execute("""INSERT INTO cluster_days(symbol,day,source) VALUES($1,$2,$3) ON CONFLICT(symbol,day)
          DO UPDATE SET source=EXCLUDED.source,rules_version=0,updated_at=now()""", symbol, day, source)


async def build_profile_day(pool, symbol, day):
    """1h, 4h and 1d bars of a day that has no trade file, from its hourly profile."""
    lo, hi = at(day_ms(day)), at(day_ms(day) + cb.DAY_MS)
    async with pool.acquire() as con:
        rows = await candles(con, symbol, lo, hi)
        if not rows:
            return {}
        step = cb.nice_step(rows[0][1])
        found = await cells(con, "footprint_profile_1h", symbol, lo, hi, step, 60)
    return cb.from_cells(found, rows, step, "1h", "profile_1h")


async def load(con, symbol, tf, start, end):
    return [from_row(r) for r in await con.fetch(
        "SELECT * FROM cluster_bars WHERE symbol=$1 AND tf=$2 AND ts>=$3 AND ts<$4 ORDER BY ts", symbol, tf, start, end)]


def find_events(symbol, bars, daily, since):
    """Rows of the events of ``bars`` (one timeframe) that open at ``since`` or later."""
    out, ends = [], [d.end for d in daily]
    k = 0
    for i, b in enumerate(bars):
        if b.t < since:
            continue
        while k < len(daily) and ends[k] <= b.t:
            k += 1
        out += [event_row(symbol, b, e) for e in cp.detect(bars, i, daily[max(0, k - cp.DAYS - 1):k])]
    return out


async def pattern_days(pool, symbol, first, last):
    """Patterns of the finished days [first, last], computed anew."""
    lo, hi = at(day_ms(first)), at(day_ms(last) + cb.DAY_MS)
    async with pool.acquire() as con:
        daily = await load(con, symbol, "1d", lo - timedelta(days=max(PATTERN_DAYS, cp.WINDOW + 5)), hi)
        rows = []
        for tf, minutes in cb.TIMEFRAMES.items():
            bars = daily if tf == "1d" else await load(con, symbol, tf, lo - timedelta(minutes=minutes * (cp.WINDOW + 5)), hi)
            rows += await asyncio.to_thread(find_events, symbol, bars, daily, ms(lo))
        async with con.transaction():
            await con.execute("DELETE FROM cluster_events WHERE symbol=$1 AND ts>=$2 AND ts<$3", symbol, lo, hi)
            await con.executemany(EVENT_SQL, rows)
            await con.execute("UPDATE cluster_days SET rules_version=$4,updated_at=now() WHERE symbol=$1 AND day BETWEEN $2 AND $3",
                              symbol, first, last, cp.RULES_VERSION)
    return len(rows)


async def pending_days(pool, symbol, root):
    """[(day, source)] still to build, newest first: recent history is useful soonest."""
    done = {r["day"]: r["source"] for r in await pool.fetch("SELECT day,source FROM cluster_days WHERE symbol=$1", symbol)}
    files = await asyncio.to_thread(trade_days, root, symbol)
    today = datetime.now(UTC).date()
    out = [(d, "trades") for d in files if d < today and done.get(d) != "trades"]
    first = min(files, default=None)
    if first:
        start = await pool.fetchval("SELECT ts FROM footprint_profile_1h WHERE symbol=$1 ORDER BY ts LIMIT 1", symbol)
        d = start.astimezone(UTC).date() if start else first
        while d < first:
            if d not in done:
                out.append((d, "profile_1h"))
            d += timedelta(days=1)
    return sorted(out, reverse=True)


async def update_patterns(pool, symbol, chunk=20, stop=None):
    """Patterns of built days that lack them; oldest first, in runs of neighbouring days."""
    days = [r["day"] for r in await pool.fetch(
        "SELECT day FROM cluster_days WHERE symbol=$1 AND rules_version<>$2 ORDER BY day", symbol, cp.RULES_VERSION)]
    while days and not (stop and stop.is_set()):
        run = [days.pop(0)]
        while days and len(run) < chunk and days[0] == run[-1] + timedelta(days=1):
            run.append(days.pop(0))
        await pattern_days(pool, symbol, run[0], run[-1])


async def update_live(pool, symbol, now_ms=None):
    """Bars and patterns that closed since the last call; returns the number of new bars."""
    now_ms = now_ms or time.time() * 1000
    ready = int(now_ms - LIVE_DELAY_MS) // (5 * cb.MIN_MS) * 5 * cb.MIN_MS
    written = 0
    today = ready // cb.DAY_MS * cb.DAY_MS
    for start in range(today - (LIVE_DAYS - 1) * cb.DAY_MS, today + 1, cb.DAY_MS):
        end = min(start + cb.DAY_MS, ready)
        async with pool.acquire() as con:
            if end <= start or await con.fetchval("SELECT source='trades' FROM cluster_days WHERE symbol=$1 AND day=$2", symbol, at(start).date()):
                continue
            fives = await load(con, symbol, "5m", at(start), at(end))
            since = fives[-1].end if fives else start
            if since >= end:
                continue
            rows = await candles(con, symbol, at(since), at(end))
            if not rows:
                continue
            step = fives[0].step if fives else cb.nice_step(rows[0][1])
            found = await cells(con, "footprint_1m", symbol, at(since), at(end), step, 5)
            new = cb.from_cells(found, rows, step, "5m", "footprint").get("5m", [])
            if not new:
                continue
            all_bars = cb.roll_up(fives + new, step, "5m")
            fresh, events = [], []
            daily = await load(con, symbol, "1d", at(start - PATTERN_DAYS * cb.DAY_MS), at(start))
            for tf, bars in all_bars.items():
                width = cb.TIMEFRAMES[tf] * cb.MIN_MS
                closed = [b for b in bars if b.end <= end and b.end > since]
                for b in closed:
                    b.complete = b.complete and b.minutes == cb.TIMEFRAMES[tf]
                if not closed:
                    continue
                before = daily if tf == "1d" else await load(con, symbol, tf, at(start - (cp.WINDOW + 5) * width), at(start))
                fresh += closed
                events += find_events(symbol, before + [b for b in bars if b.end <= end], daily, closed[0].t)
            async with con.transaction():
                await _write(con, symbol, fresh, events)
            written += len(fresh)
    return written


class ClusterJob:
    def __init__(self, pool, symbols, root=None, guard=background_work_allowed):
        self.pool, self.symbols, self.root, self.guard = pool, symbols, root or settings.archive_root, guard

    async def step(self, symbol):
        """Live bars, then one finished day; True while finished days remain."""
        await update_live(self.pool, symbol)
        if not (await self.guard(self.pool))[0]:
            return False
        days = await pending_days(self.pool, symbol, self.root)
        if days:
            await build(self.pool, symbol, *days[0], self.root)
        if len(days) <= 1:
            await update_patterns(self.pool, symbol)
        return len(days) > 1

    async def run(self, stop, seconds=60):
        while not stop.is_set():
            more = False
            for symbol in self.symbols:
                try:
                    more |= await self.step(symbol)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("cluster history step failed", extra={"event": "cluster_history_failed", "component": symbol})
            await wait_or_stop(stop, 5 if more else seconds)


async def build(pool, symbol, day, source, root, run=asyncio.to_thread):
    found = (await run(build_file, str(trade_file(root, symbol, day)), day) if source == "trades"
             else await build_profile_day(pool, symbol, day))
    await store_day(pool, symbol, day, found, source)


def _low_priority():
    import psutil
    psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)


async def backfill(symbol, root, workers, cpu_limit=60.0):
    """Every pending day; waits while the PC is busy: live collection comes first."""
    import asyncpg
    import psutil
    async with asyncpg.create_pool(settings.postgres_dsn, min_size=1, max_size=workers + 2, command_timeout=300) as pool:
        days = await pending_days(pool, symbol, root)
        total, done, failed = len(days), 0, 0
        loop = asyncio.get_running_loop()
        with ProcessPoolExecutor(workers, initializer=_low_priority) as procs:
            async def run(fn, *args):
                return await loop.run_in_executor(procs, fn, *args)

            busy = 0.0

            async def watch():
                nonlocal busy
                while True:
                    await asyncio.sleep(2)
                    busy = psutil.cpu_percent(None)

            async def lane():
                nonlocal done, failed
                while days:
                    while busy > cpu_limit:
                        await asyncio.sleep(2)
                    if not days:
                        break
                    day, source = days.pop(0)
                    try:
                        await build(pool, symbol, day, source, root, run)
                    except (OSError, ValueError, EOFError) as e:
                        failed += 1
                        print(f"{day} {source}: {type(e).__name__}: {e}", flush=True)
                    done += 1
                    if done % 25 == 0 or done == total:
                        print(f"{done}/{total} days, last {day}", flush=True)
            watcher = asyncio.create_task(watch())
            try:
                await asyncio.gather(*(lane() for _ in range(workers)))
            finally:
                watcher.cancel()
        await update_patterns(pool, symbol)
        print(f"done, {failed} days failed", flush=True)


def main(argv=None):
    p = argparse.ArgumentParser(description="Build the cluster bars and patterns of all finished days")
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--cpu-limit", type=float, default=60.0)
    a = p.parse_args(argv)
    _low_priority()
    asyncio.run(backfill(a.symbol, settings.archive_root, a.workers, a.cpu_limit))


if __name__ == "__main__":
    main()
