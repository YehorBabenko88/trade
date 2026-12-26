"""Stored pattern events: who computes them, when, and where they go.

``pattern_events`` (migration 71) holds one row per detected pattern:
symbol, timeframe, bar start ``ts``, ``known_at`` (the moment the pattern is
known; no consumer may use it before), pattern name, direction, strength,
anchor price, features (jsonb) and the rules version. The primary key makes
every write idempotent (``ON CONFLICT DO NOTHING``): a replay adds what is
missing and never duplicates.

Writers.

* ``PatternRecorder`` runs inside ``DerivedPipeline.on_candle`` for every
  closed minute: live (``storage``) and the history replay
  (``history_analysis``, which buffers and writes at its checkpoints). Candle,
  cluster (footprint), swing, VWAP and statistic patterns on
  1m/5m/15m/1h/4h/1d (``grid.pattern_engine``).
* ``PatternJob`` (coordinator, ``0x50415431`` try-lock, the background guard
  before every symbol) for what needs data from outside the minute:
  - ``book``: wall episodes (pulled, eaten, iceberg), liquidity withdrawals
    and book imbalance from the stored live book snapshots
    (``market_events``), matched with footprint volume; tf ``book``;
  - ``touch``: every ``APPROACH`` of a level (``level_events``) with the book
    before it (live snapshots, else the retained Bybit day archive when it is
    on this machine) and the outcome after it (``grid.level_book``); tf = the
    level's timeframe, pattern ``level_touch``, over the whole history.
  Each has a cursor per symbol in ``pattern_job_state``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from . import level_book
from . import pattern_library as pl
from . import orderbook_archive_store as archive_store
from .background_guard import background_work_allowed
from .config import settings
from .pattern_engine import TIMEFRAMES, PatternEngine, period_start

log = logging.getLogger("pattern_events")

RULES_VERSION = pl.RULES_VERSION
LOCK_KEY = 0x50415431          # one PatternJob pass at a time across the fleet

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS pattern_events(
    symbol text NOT NULL, tf text NOT NULL, ts timestamptz NOT NULL, pattern text NOT NULL,
    direction smallint NOT NULL, price numeric NOT NULL DEFAULT 0, strength double precision NOT NULL,
    features jsonb NOT NULL DEFAULT '{}'::jsonb, rules_version integer NOT NULL,
    known_at timestamptz NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(symbol,tf,ts,pattern,direction,price,rules_version))""",
    "CREATE INDEX IF NOT EXISTS pattern_events_known_idx ON pattern_events(symbol,known_at DESC)",
    "CREATE INDEX IF NOT EXISTS pattern_events_pattern_idx ON pattern_events(symbol,pattern,ts DESC)",
    """CREATE TABLE IF NOT EXISTS pattern_job_state(
    job text NOT NULL, symbol text NOT NULL, processed_through timestamptz NOT NULL,
    rules_version integer NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(job,symbol))""",
]

INSERT_SQL = """INSERT INTO pattern_events
  (symbol,tf,ts,pattern,direction,price,strength,features,rules_version,known_at)
  VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,$10) ON CONFLICT DO NOTHING"""


def _clean(x):
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, Decimal):
        return float(x)
    if isinstance(x, datetime):
        return x.isoformat()
    return x


def _num(x):
    v = float(x or 0.0)
    return Decimal(repr(v)) if math.isfinite(v) else Decimal(0)


def event_row(symbol, tf, ts, known_at, p):
    strength = float(p.strength) if math.isfinite(float(p.strength)) else 1e9
    return (symbol, tf, ts, p.pattern, int(p.direction), _num(p.price), strength,
            json.dumps(_clean(p.features)), RULES_VERSION, known_at)


async def insert_events(con, rows):
    if rows:
        await con.executemany(INSERT_SQL, rows)


# --------------------------------------------------------------------------
# Closed-bar patterns from the derived pipeline
# --------------------------------------------------------------------------

def _warm_sql(minutes):
    return f"""SELECT date_bin('{minutes} minutes', ts, TIMESTAMPTZ '1970-01-01 00:00:00+00') AS ts,
      (array_agg(open ORDER BY ts))[1] AS open, max(high) AS high, min(low) AS low,
      (array_agg(close ORDER BY ts DESC))[1] AS close,
      sum(COALESCE(buy_volume,0)) AS buy_volume, sum(COALESCE(sell_volume,0)) AS sell_volume,
      sum(COALESCE(delta,0)) AS delta, sum(COALESCE(trade_count,0)) AS trade_count, count(*) AS minutes
      FROM candles_1m WHERE symbol=$1 AND ts>=$2 AND ts<$3 GROUP BY 1 ORDER BY 1"""


class PatternRecorder:
    """Feeds closed minutes to a PatternEngine and stores the events.

    ``buffered``: rows are kept until ``flush(con)`` (the history replay
    writes them with its checkpoint, in the same transaction as its cursor).
    """

    def __init__(self, pool, buffered=False, history=40):
        self.pool = pool
        self.engine = PatternEngine()
        self.buffered = buffered
        self.history = int(history)
        self.rows = []
        self.warmed = set()

    async def warm(self, symbol, ts):
        """Restore the series from stored minutes strictly before ``ts``."""
        for tf, minutes in TIMEFRAMES.items():
            start = period_start(ts, minutes)
            rows = await self.pool.fetch(_warm_sql(minutes), symbol,
                                         start - timedelta(minutes=minutes * self.history), ts)
            closed = [dict(r) for r in rows if r["ts"] < start]
            for b in closed:
                for k in ("open", "high", "low", "close", "buy_volume", "sell_volume", "delta"):
                    b[k] = float(b[k])
            self.engine.warm(symbol, tf, closed)
            cur = [dict(r) for r in rows if r["ts"] == start]
            if cur:
                self.engine.open_partial(symbol, tf, cur[0])
        self.warmed.add(symbol)

    async def on_candle(self, row):
        symbol = row["symbol"]
        if symbol not in self.warmed:
            await self.warm(symbol, row["ts"])
        out = self.engine.on_minute(row)
        rows = [event_row(symbol, e["tf"], e["ts"], e["known_at"], e["pattern"]) for e in out]
        if self.buffered:
            self.rows.extend(rows)
        elif rows:
            async with self.pool.acquire() as con:
                await insert_events(con, rows)
        return len(rows)

    async def flush(self, con):
        await insert_events(con, self.rows)
        self.rows = []

    def reset(self, symbol):
        """Forget a symbol (after an error): it is warmed again from the database."""
        self.warmed.discard(symbol)
        for key in [k for k in self.engine.series if k[0] == symbol]:
            del self.engine.series[key]
        self.engine.vwap.pop(symbol, None)


# --------------------------------------------------------------------------
# Book patterns and level touches
# --------------------------------------------------------------------------

BOOK_CHUNK = timedelta(minutes=15)
BOOK_WARM = timedelta(minutes=5)       # earlier snapshots replayed to follow walls into the chunk
BOOK_LAG = timedelta(minutes=2)        # the minute and its footprint are closed and stored
BOOK_START = timedelta(hours=6)        # a new symbol starts this far back (live book is kept for days)
TOUCH_HORIZON = 60                     # minutes after a touch that decide its outcome
TOUCH_WINDOW = 5                       # minutes of book and delta before the touch
TOUCH_BATCH = 200
WALL_MIN_LIFE_MS = 3000             # shorter wall episodes are flicker, not stored


async def _cursor(pool, job, symbol):
    return await pool.fetchval("""SELECT processed_through FROM pattern_job_state
      WHERE job=$1 AND symbol=$2 AND rules_version=$3""", job, symbol, RULES_VERSION)


async def _save(con, job, symbol, through):
    await con.execute("""INSERT INTO pattern_job_state(job,symbol,processed_through,rules_version,updated_at)
      VALUES($1,$2,$3,$4,now()) ON CONFLICT(job,symbol) DO UPDATE SET
      processed_through=EXCLUDED.processed_through,rules_version=EXCLUDED.rules_version,updated_at=now()""",
                      job, symbol, through, RULES_VERSION)


def _floor_minute(ts):
    return ts.replace(second=0, microsecond=0)


async def load_tape(pool, symbol, t0, t1):
    rows = await pool.fetch("""SELECT ts,price,buy_volume,sell_volume FROM footprint_1m
      WHERE symbol=$1 AND ts>=$2 AND ts<$3""", symbol, t0, t1)
    minutes = {}
    for r in rows:
        minutes.setdefault(int(r["ts"].timestamp() * 1000), []).append(
            {"price": float(r["price"]), "buy_volume": float(r["buy_volume"]), "sell_volume": float(r["sell_volume"])})
    return pl.FootprintTape(minutes)


def book_chunk_events(symbol, snaps, tape, start, end):
    """Rows for the book patterns whose time is in [start, end).

    ``snaps`` may begin before ``start`` (warm-up to follow walls); only
    patterns at or after ``start`` are kept, so consecutive chunks never
    store one episode twice. Imbalance is evaluated per minute.
    """
    s_ms, e_ms = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
    rows = []
    for p in pl.book_patterns(snaps, tape, include_active=False, min_life_ms=WALL_MIN_LIFE_MS):
        if p.pattern == "book_imbalance":
            continue
        t = int(p.features.get("ts_ms", 0))
        if s_ms <= t < e_ms:
            minute = _floor_minute(datetime.fromtimestamp(t / 1000, tz=timezone.utc))
            rows.append(event_row(symbol, "book", minute, minute + timedelta(minutes=1), p))
    by_minute = {}
    for s in snaps:
        if s_ms <= int(s["ts_ms"]) < e_ms:
            by_minute.setdefault(int(s["ts_ms"]) // 60_000, []).append(s)
    for m, group in sorted(by_minute.items()):
        for p in pl.book_patterns(group, None, include_active=False):
            if p.pattern == "book_imbalance":
                minute = datetime.fromtimestamp(m * 60, tz=timezone.utc)
                rows.append(event_row(symbol, "book", minute, minute + timedelta(minutes=1), p))
    return rows


class PatternJob:
    def __init__(self, pool, lock_key=LOCK_KEY, guard=background_work_allowed, now=None, archive_root=None):
        self.pool = pool
        # Where the archive service keeps Bybit's daily book ZIPs (read only).
        self.archive_root = settings.archive_root if archive_root is None else archive_root
        self.lock_key = lock_key
        self.guard = guard
        self.now = now or (lambda: datetime.now(timezone.utc))

    async def symbols(self):
        rows = await self.pool.fetch("""SELECT symbol FROM trade_archive_discovery
          UNION SELECT DISTINCT symbol FROM history_analysis_state ORDER BY 1""")
        return [r["symbol"] for r in rows]

    async def book_step(self, symbol, now):
        end = _floor_minute(now - BOOK_LAG)
        cur = await _cursor(self.pool, "book", symbol) or _floor_minute(now - BOOK_START)
        stored = 0
        while cur + BOOK_CHUNK <= end:
            nxt = cur + BOOK_CHUNK
            snaps = await level_book.load_book(self.pool, symbol, cur - BOOK_WARM, nxt - timedelta(microseconds=1))
            tape = await load_tape(self.pool, symbol, cur - BOOK_WARM, nxt)
            rows = book_chunk_events(symbol, snaps, tape, cur, nxt)
            async with self.pool.acquire() as con:
                async with con.transaction():
                    await insert_events(con, rows)
                    await _save(con, "book", symbol, nxt)
            stored += len(rows)
            cur = nxt
        return stored

    async def touch_step(self, symbol, now):
        cur = await _cursor(self.pool, "touch", symbol) or datetime(1970, 1, 1, tzinfo=timezone.utc)
        limit_ts = now - timedelta(minutes=TOUCH_HORIZON + 2)
        events = await self.pool.fetch("""SELECT timeframe,level_kind,source_ts,level_price,event_ts
          FROM level_events WHERE symbol=$1 AND event_type='APPROACH' AND event_ts>$2 AND event_ts<=$3
          ORDER BY event_ts LIMIT $4""", symbol, cur, limit_ts, TOUCH_BATCH)
        archived = await self.archive_books(symbol, events)
        rows = []
        for e in events:
            rows.append(await self.touch_row(symbol, e, archived.get(e["event_ts"])))
        if events:
            async with self.pool.acquire() as con:
                async with con.transaction():
                    await insert_events(con, rows)
                    await _save(con, "touch", symbol, events[-1]["event_ts"])
        return len(rows)

    async def archive_books(self, symbol, events):
        """{touch_ts: snapshots} from retained Bybit book archives, for touches
        without live snapshots; each day's file is replayed once."""
        if not self.archive_root:
            return {}
        by_day = {}
        for e in events:
            ts = e["event_ts"]
            if await self.pool.fetchval("""SELECT 1 FROM market_events WHERE symbol=$1
                AND event_type='orderbook_snapshot' AND event_ts>=$2 AND event_ts<=$3 LIMIT 1""",
                                        symbol, ts - timedelta(minutes=TOUCH_WINDOW), ts):
                continue
            by_day.setdefault(ts.astimezone(timezone.utc).date(), []).append(ts)
        out = {}
        for day, touches in by_day.items():
            path = archive_store.archive_path(self.archive_root, symbol, day)
            if not path.exists():
                continue
            windows = [(int((t - timedelta(minutes=TOUCH_WINDOW)).timestamp() * 1000), int(t.timestamp() * 1000))
                       for t in touches]
            try:
                snaps = await asyncio.to_thread(level_book.read_archive_windows, path, symbol, windows)
            except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
                log.warning("order book archive unreadable", extra={
                    "event": "pattern_archive_book_unreadable", "component": f"{symbol} {day}: {exc}"[:200]})
                continue
            out.update(zip(touches, snaps))
        return out

    async def touch_row(self, symbol, e, archived=None):
        ts, level = e["event_ts"], float(e["level_price"])
        bars = await level_book.load_bars(self.pool, symbol, ts - timedelta(minutes=20),
                                          ts + timedelta(minutes=TOUCH_HORIZON))
        before = [b for b in bars if b["ts"] <= ts]
        ref = float(before[-1]["close"]) if before else level
        from_side = 1 if ref > level else -1 if ref < level else (1 if e["level_kind"] == "LOW" else -1)
        if archived:
            snaps, source = archived, "orderbook_archive"
        else:
            snaps = await level_book.load_book(self.pool, symbol, ts - timedelta(minutes=TOUCH_WINDOW), ts)
            source = "market_events.orderbook_snapshot"
        r = level_book.level_touch_reaction(level, from_side, ts, bars, snaps, book_source=source,
                                            window_minutes=TOUCH_WINDOW, horizon_minutes=TOUCH_HORIZON)
        zones = level_book.merge_zones(await level_book.levels_known_at(self.pool, symbol, ts, level))
        zone = next((z for z in zones if z["low"] * 0.999 <= level <= z["high"] * 1.001), None)
        r.update({"level_timeframe": e["timeframe"], "level_kind": e["level_kind"],
                  "level_source_ts": e["source_ts"], "from_side": from_side,
                  "confluence": zone})
        p = pl.Pattern("level_touch", r["direction"], zone["score"] if zone else 0.0, level, r)
        return event_row(symbol, e["timeframe"], ts, ts + timedelta(minutes=TOUCH_HORIZON + 1), p)

    async def run_once(self):
        """One bounded pass over every symbol. Returns {symbol: (book, touch)}."""
        out = {}
        async with self.pool.acquire() as con:
            if not await con.fetchval("SELECT pg_try_advisory_lock($1)", self.lock_key):
                return out
            try:
                for symbol in await self.symbols():
                    allowed, _ = await self.guard(self.pool)
                    if not allowed:
                        break
                    try:
                        now = self.now()
                        out[symbol] = (await self.book_step(symbol, now), await self.touch_step(symbol, now))
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        out[symbol] = (0, 0)
                        log.exception("pattern job failed for symbol", extra={
                            "event": "pattern_job_symbol_failed", "component": symbol})
            finally:
                await con.execute("SELECT pg_advisory_unlock($1)", self.lock_key)
        return out

    async def run(self, stop_event=None, idle_seconds=60):
        while stop_event is None or not stop_event.is_set():
            busy = False
            try:
                result = await self.run_once()
                busy = any(b or t for b, t in result.values())
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("pattern job failed", extra={"event": "pattern_job_failed"})
            await asyncio.sleep(1 if busy else idle_seconds)
