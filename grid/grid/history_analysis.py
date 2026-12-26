"""Analyze downloaded history with the same causal pipeline as the live stream.

The live ingest path builds, for every closed minute, the unified features
(``market_features_1m``), the higher-timeframe levels and their events
(``historical_levels``, ``level_events``) and the minute-POC lifecycle
(``poc_lifecycle``). Research readiness (``cold_start``), the historical
experiments (``historical_signal_source``) and the Markov/ML training data read
those tables. Without this module they were filled only by live collection, so
years of downloaded archives taught the system nothing.

This job replays stored minutes per symbol in time order through fresh
instances of the same builders, from a durable cursor
(``history_analysis_state``), and stops at a frontier it can prove settled:

- archive discovery for the symbol finished (``done`` or ``unavailable``);
- no archive day at or after the cursor is still ``queued``/``retry``/``running``
  (the replay never runs ahead of a day that may still change: features are
  stateful, and a consumed minute is immutable for the archive materializer);
- the first live (non-archive) minute: from there the live pipeline owns the
  symbol, with the state the replay persisted.

Archive minutes are stored with ``quality_status='ARCHIVE'``. They enter the
feature builder as ``GOOD`` only when their day has a VERIFIED or COMPACTED
archive manifest (the exchange's complete trade file, checked by SHA-256 and
row counts); otherwise as ``ARCHIVE``, which stays ineligible. The features
carry ``source='ARCHIVE'`` and no order book or derivatives capability, so
nothing downstream can mistake them for live microstructure.

Every write is idempotent (upserts and ``ON CONFLICT DO NOTHING``), so a crash
between cursor checkpoints only repeats work. The job honours the fleet pause.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, time, timedelta, timezone

from . import minute_source
from .derived_pipeline import DerivedPipeline
from .control_state import set_consumer_watermarks
from .db import add_missing_columns
from .retention_v2 import DERIVED_CONSUMER, DERIVED_DATASETS, register_consumer
from .runtime_gate import market_work_allowed
from .unified_features import UnifiedFeatureBuilder

log = logging.getLogger("history_analysis")

LOCK_KEY = 0x48414E31  # one replay at a time across the fleet
PENDING_ARCHIVE = ("queued", "retry", "running", "failed")
DISCOVERY_FINISHED = ("done", "unavailable")
VERIFIED_MANIFEST = minute_source.VERIFIED_MANIFEST
CHECKPOINT_EVERY = 1440
# Raise when the level or POC rules change: a symbol analyzed with older rules is
# replayed from its first minute. Stored rows stay; the replay adds what is missing.
# 2: bounces (REJECTION) exist and a level that held a false break stays armed.
# 3: closed-bar candle/cluster patterns (pattern_events) are recorded on every
#    timeframe; the replay attaches each minute's stored footprint.
RULES_VERSION = 3

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS history_analysis_state(
    symbol text PRIMARY KEY, analyzed_through timestamptz NOT NULL,
    minutes bigint NOT NULL DEFAULT 0, frontier timestamptz, frontier_reason text,
    updated_at timestamptz NOT NULL DEFAULT now())""",
]
RULES_SCHEMA = ["ALTER TABLE history_analysis_state ADD COLUMN IF NOT EXISTS rules_version integer NOT NULL DEFAULT 1"]

_CANDLES = """SELECT c.symbol,c.ts,c.open,c.high,c.low,c.close,c.buy_volume,c.sell_volume,c.delta,
  c.trade_count,c.poc_price,c.quality_status,c.quality_reasons,
  (c.quality_status='ARCHIVE' AND m.status IS NOT NULL AND m.status=ANY($4::text[])) AS verified_archive
  FROM candles_1m c
  LEFT JOIN archive_compaction_manifests m
    ON m.symbol=c.symbol AND m.archive_date=(c.ts AT TIME ZONE 'UTC')::date
  WHERE c.symbol=$1 AND {window}
  ORDER BY c.ts {order} LIMIT $5"""
# Minutes after the cursor, oldest first.
CANDLES_SQL = _CANDLES.format(window="c.ts>$2 AND c.ts<$3", order="ASC")
# The minutes up to and including the cursor, newest first (feature warm-up).
WARMUP_SQL = _CANDLES.format(window="c.ts>$2 AND c.ts<=$3", order="DESC")


async def ensure_schema(pool):
    async with pool.acquire() as c:
        for sql in SCHEMA:
            await c.execute(sql)
        await add_missing_columns(c, RULES_SCHEMA)


def _day_start(day):
    return datetime.combine(day, time(0), tzinfo=timezone.utc)


async def frontier(con, symbol, cursor, now):
    """(exclusive end of settled history, reason) or (None, reason)."""
    discovery = await con.fetchval("SELECT status FROM trade_archive_discovery WHERE symbol=$1", symbol)
    if discovery not in DISCOVERY_FINISHED:
        return None, "archive_discovery_" + (discovery or "missing")
    end, reason = now - timedelta(hours=1), "recent_minutes"
    cursor_day = cursor.astimezone(timezone.utc).date() if cursor else None
    pending = await con.fetchval("""SELECT min(archive_date) FROM trade_archive_backfill
      WHERE symbol=$1 AND status=ANY($2::text[]) AND ($3::date IS NULL OR archive_date>=$3)""",
                                 symbol, list(PENDING_ARCHIVE), cursor_day)
    if pending is not None and _day_start(pending) < end:
        end, reason = _day_start(pending), "archive_pending"
    live = await con.fetchval("""SELECT min(ts) FROM candles_1m
      WHERE symbol=$1 AND quality_status<>'ARCHIVE'""", symbol)
    if live is not None and live < end:
        end, reason = live, "live_pipeline"
    return end, reason


def with_quiet(symbol, rows, quiet, last_close):
    """Rows (ascending) with the confirmed quiet minutes between them inserted.

    A minute between two stored minutes whose UTC day is quiet-confirmed
    (grid.minute_source: verified archive day, trade candles still stored) is
    a real minute without trades: a flat row at the previous close, zero
    volume. Feeding it keeps the rolling state continuous (S-4); a missing
    minute of any other day stays a gap. Only gaps *before* a stored minute
    are filled: trailing minutes wait for the next stored one.
    """
    out, prev_ts, last = [], None, last_close
    for row in rows:
        ts = row["ts"]
        if prev_ts is not None and last is not None:
            t = prev_ts + minute_source.MINUTE
            while t < ts:
                # Same rule as Math's document: per minute, its day must be quiet-confirmed.
                if minute_source.day_of(t) in quiet:
                    out.append(dict(minute_source.quiet_trade_row(symbol, t, last), verified_archive=False))
                t += minute_source.MINUTE
        out.append(row)
        prev_ts, last = ts, row["close"]
    return out


async def _quiet_between(pool, symbol, first, last):
    if first is None or last is None:
        return set()
    return await minute_source.quiet_days(pool, symbol, first, last)


FOOTPRINT_SQL = """SELECT ts,price,buy_volume,sell_volume FROM footprint_1m
  WHERE symbol=$1 AND ts>=$2 AND ts<=$3 ORDER BY ts,price"""


async def attach_footprint(pool, symbol, rows):
    """Each stored minute gets its stored footprint as ``levels`` (the live
    row's shape) when footprint_1m still holds it; pattern_events needs it for
    cluster patterns. Quiet minutes have no trades and no footprint."""
    stored = [r for r in rows if not r.get("quiet")]
    if not stored:
        return
    by = {}
    for r in await pool.fetch(FOOTPRINT_SQL, symbol, stored[0]["ts"], stored[-1]["ts"]):
        by.setdefault(r["ts"], []).append(
            {"price": r["price"], "buy_volume": r["buy_volume"], "sell_volume": r["sell_volume"]})
    for r in stored:
        if r["ts"] in by:
            r["levels"] = by[r["ts"]]


def _feature_row(row):
    out = dict(row)
    verified = out.pop("verified_archive", False)
    if out.get("quality_status") == "ARCHIVE":
        out["quality_status"] = "GOOD" if verified else "ARCHIVE"
        out["source"] = "ARCHIVE"
    return out


FEATURES_SQL = """INSERT INTO market_features_1m(symbol,ts,eligible,quality_status,regime,regime_score,features,capabilities)
  VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,$8::jsonb)
  ON CONFLICT(symbol,ts) DO UPDATE SET eligible=EXCLUDED.eligible,
  quality_status=EXCLUDED.quality_status,regime=EXCLUDED.regime,
  regime_score=EXCLUDED.regime_score,features=EXCLUDED.features,
  capabilities=EXCLUDED.capabilities,built_at=now()"""

POC_INSERT_SQL = """INSERT INTO poc_lifecycle
  (symbol,source_ts,poc_price,source_close,source_regime,source_features,status,last_checked_ts)
  VALUES($1,$2,$3,$4,$5,$6::jsonb,'NAKED',$2)
  ON CONFLICT(symbol,source_ts) DO UPDATE SET poc_price=EXCLUDED.poc_price,
  source_close=EXCLUDED.source_close,source_regime=EXCLUDED.source_regime,
  source_features=EXCLUDED.source_features"""

POC_UPDATE_SQL = """UPDATE poc_lifecycle SET status=$3,first_touch_ts=$4,
  first_touch_minutes=$5,first_touch_kind=$6,cross_ts=$7,acceptance_ts=$8,
  touch_count=$9,max_distance_pct=$10,last_checked_ts=$11
  WHERE symbol=$1 AND source_ts=$2"""


class ReplayFeatures(UnifiedFeatureBuilder):
    """Feature rows are buffered and written once per checkpoint."""

    def __init__(self):
        super().__init__()
        self.started = True       # no hydration from live minutes
        self.read_micro = False   # no live microstructure exists for old minutes
        self.rows = []

    async def persist(self, pool, built):
        self.rows.append((built["symbol"], built["ts"], built["eligible"], built["quality_status"],
                          built["regime"], built["regime_score"], json.dumps(built["features"]),
                          json.dumps(built["capabilities"])))

    async def flush(self, con):
        if self.rows:
            await con.executemany(FEATURES_SQL, self.rows)
        self.rows = []


class ReplayDerived(DerivedPipeline):
    """POC rows are buffered (only the last state of each POC is written).

    Watermarks are not advanced: they mark what the live consumers processed.
    """

    def __init__(self, pool):
        super().__init__(pool)
        self.started = True
        self.inserts = []
        self.updates = {}
        self.patterns.buffered = True

    async def _persist_poc(self, symbol, x, ts):
        self.updates[(symbol, x.source_ts)] = (
            symbol, x.source_ts, x.status, x.first_touch_ts, x.first_touch_minutes, x.first_touch_kind,
            x.cross_ts, x.acceptance_ts, int(x.touch_count), float(x.max_distance_pct), ts)

    async def _insert_poc(self, symbol, ts, row, built):
        features = built.get("features", built)
        self.inserts.append((symbol, ts, row["poc_price"], row["close"], built.get("regime"),
                             json.dumps(features, default=str)))

    async def _set_watermarks(self, symbol, ts):
        return None

    async def flush(self, con):
        if self.inserts:
            await con.executemany(POC_INSERT_SQL, self.inserts)
        if self.updates:
            await con.executemany(POC_UPDATE_SQL, list(self.updates.values()))
        await self.patterns.flush(con)
        self.inserts = []
        self.updates = {}


class SymbolReplay:
    """Fresh builders for one symbol, restored to the durable cursor."""

    def __init__(self, pool, symbol):
        self.pool = pool
        self.symbol = symbol
        self.features = ReplayFeatures()
        self.derived = ReplayDerived(pool)
        self.cursor = None
        self.minutes = 0
        self.last = None  # (ts, close) of the newest minute fed to the builders

    async def restore(self):
        state = await self.pool.fetchrow(
            "SELECT analyzed_through, minutes FROM history_analysis_state WHERE symbol=$1 AND rules_version=$2",
            self.symbol, RULES_VERSION)
        if state is None:
            self.derived.restored.add(self.symbol)
            return
        self.cursor = state["analyzed_through"]
        self.minutes = int(state["minutes"])
        await self.derived.restore_symbol(self.symbol, self.cursor)
        # Rolling feature state: the minutes just before the cursor, not persisted again.
        lookback = max(self.features.engine.lookback, self.features.regime.lookback) + 1
        rows = await self.pool.fetch(WARMUP_SQL, self.symbol, self.cursor - timedelta(minutes=lookback),
                                     self.cursor, list(VERIFIED_MANIFEST), lookback)
        rows = list(reversed(rows))
        quiet = await _quiet_between(self.pool, self.symbol, rows[0]["ts"] if rows else None, self.cursor)
        if rows and rows[-1]["ts"] < self.cursor:
            # A checkpoint can land on a quiet minute: rebuild up to the cursor.
            end = {"ts": self.cursor + timedelta(minutes=1), "close": rows[-1]["close"]}
            rows = with_quiet(self.symbol, rows + [end], quiet, None)[:-1]
        else:
            rows = with_quiet(self.symbol, rows, quiet, None)
        self.last = (rows[-1]["ts"], rows[-1]["close"]) if rows else None
        for raw in rows:
            row = _feature_row(raw)
            base = self.features.engine.on_candle(row)
            self.features.regime.update(self.symbol, base, eligible=bool(base["eligible"]))
            self.features.last_ts[self.symbol] = row["ts"]

    async def current(self):
        """The stored cursor is still the one this state in memory belongs to."""
        stored = await self.pool.fetchval(
            "SELECT analyzed_through FROM history_analysis_state WHERE symbol=$1 AND rules_version=$2",
            self.symbol, RULES_VERSION)
        return stored == self.cursor

    async def checkpoint(self, end, reason):
        # Buffered rows first, then the cursor, in one transaction: the cursor never
        # passes a minute whose results are not stored.
        async with self.pool.acquire() as con:
            async with con.transaction():
                await self.features.flush(con)
                await self.derived.flush(con)
                # D-2: the derived rows up to the cursor are final for this job;
                # retention_v2 may delete them only behind this watermark.
                await set_consumer_watermarks(con, [
                    (ds, DERIVED_CONSUMER, self.symbol, self.cursor, True) for ds in DERIVED_DATASETS])
                await con.execute("""INSERT INTO history_analysis_state
                  (symbol,analyzed_through,minutes,frontier,frontier_reason,rules_version,updated_at)
                  VALUES($1,$2,$3,$4,$5,$6,now()) ON CONFLICT(symbol) DO UPDATE SET
                  analyzed_through=EXCLUDED.analyzed_through,minutes=EXCLUDED.minutes,
                  frontier=EXCLUDED.frontier,frontier_reason=EXCLUDED.frontier_reason,
                  rules_version=EXCLUDED.rules_version,updated_at=now()""",
                                  self.symbol, self.cursor, self.minutes, end, reason, RULES_VERSION)

    async def run(self, end, reason, limit):
        """Analyze up to ``limit`` minutes before ``end``. Returns minutes analyzed."""
        done = 0
        start = self.cursor or datetime(1970, 1, 1, tzinfo=timezone.utc)
        rows = await self.pool.fetch(CANDLES_SQL, self.symbol, start, end, list(VERIFIED_MANIFEST), limit)
        if rows:
            head = [] if self.last is None or self.last[0] != self.cursor else [
                {"ts": self.last[0], "close": self.last[1]}]
            quiet = await _quiet_between(self.pool, self.symbol, (head or rows)[0]["ts"], rows[-1]["ts"])
            rows = with_quiet(self.symbol, head + [dict(r) for r in rows], quiet, None)[len(head):]
            await attach_footprint(self.pool, self.symbol, rows)
        for raw in rows:
            row = _feature_row(raw)
            built = await self.features.build(self.pool, row)
            built["features"]["source"] = row.get("source", "LIVE")
            if row.get("quiet"):
                built["features"]["source"] = "ARCHIVE"
                built["features"]["quiet"] = True
            await self.features.persist(self.pool, built)
            await self.derived.on_candle(row, built)
            self.cursor = row["ts"]; self.minutes += 1; done += 1
            self.last = (row["ts"], row["close"])
            if done % CHECKPOINT_EVERY == 0:
                await self.checkpoint(end, reason)
        if done:
            await self.checkpoint(end, reason)
        return done


class HistoryAnalysis:
    def __init__(self, pool, batch=5000, lock_key=LOCK_KEY):
        # The advisory lock is database-wide; tests sharing one server pass their own.
        self.lock_key = lock_key
        self.pool = pool
        self.batch = int(batch)
        self.replays = {}

    async def symbols(self):
        rows = await self.pool.fetch("SELECT symbol FROM trade_archive_discovery ORDER BY symbol")
        return [r["symbol"] for r in rows]

    async def run_once(self, now=None):
        """One bounded pass over every symbol. Returns {symbol: (minutes, reason)}."""
        now = now or datetime.now(timezone.utc)
        out = {}
        async with self.pool.acquire() as con:
            if not await con.fetchval("SELECT pg_try_advisory_lock($1)", self.lock_key):
                return out
            try:
                for symbol in await self.symbols():
                    if not await market_work_allowed(self.pool):
                        break
                    try:
                        replay = self.replays.get(symbol)
                        if replay is not None and not await replay.current():
                            replay = None  # another process went on from here meanwhile
                        if replay is None:
                            replay = self.replays[symbol] = SymbolReplay(self.pool, symbol)
                            await replay.restore()
                        end, reason = await frontier(con, symbol, replay.cursor, now)
                        if end is None or (replay.cursor is not None and replay.cursor >= end):
                            out[symbol] = (0, reason)
                            continue
                        out[symbol] = (await replay.run(end, reason, self.batch), reason)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # In-memory state may hold minutes past the cursor: rebuild it from
                        # the database next time, and keep the other symbols going.
                        self.replays.pop(symbol, None)
                        out[symbol] = (0, "error")
                        log.exception("history analysis failed for symbol", extra={
                            "event": "history_analysis_symbol_failed", "component": symbol})
            finally:
                await con.execute("SELECT pg_advisory_unlock($1)", self.lock_key)
        return out

    async def run(self, stop_event=None, idle_seconds=300):
        await ensure_schema(self.pool)
        for ds in DERIVED_DATASETS:
            await register_consumer(self.pool, ds, DERIVED_CONSUMER, required=True, active=True)
        while stop_event is None or not stop_event.is_set():
            busy = False
            try:
                result = await self.run_once()
                busy = any(n for n, _ in result.values())
                if busy:
                    log.info("history analysis pass", extra={
                        "event": "history_analysis", "component": str(result)})
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("history analysis failed", extra={"event": "history_analysis_failed"})
            # Keep going while there is settled history; otherwise look again later.
            await asyncio.sleep(1 if busy else idle_seconds)
