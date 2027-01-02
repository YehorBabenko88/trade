"""Every entry and exit of the simulated strategies over the whole stored history.

Compute jobs (``math.backtest.v1``) cover one bounded window and return totals.
This coordinator task walks ``ohlcv_1m`` from its first minute to the present
through ``python -m math_backtest journal-step`` and stores each simulated
trade: when and at what price a variant entered, at which level, and when, at
what price and why it left. Between steps the complete strategy state (levels,
open positions) is stored with the trades in one transaction, so the result is
that of one uninterrupted run, a restart repeats nothing, and new minutes only
append.

* The walk starts once the exchange has no older 1m candles to give
  (``market_backfill_state`` is ``done``); a start that could still move would
  change every later trade.
* It uses exchange klines only: one source for the whole range. It stops before
  the first missing minute and continues when that minute has been filled.
* Two strategies are walked this way: ``legacy_grid`` (levels) and
  ``volatility_harvest``. The trades of ``density_bounce`` come from the order
  book archive (``orderbook_archive``); they share the tables, the search for
  patterns and the read API.
* When the walk is current, ``journal-patterns`` looks for market conditions
  under which a variant made money after fees, found on the older 60 % of the
  history and checked on the newer 40 % (``strategy_journal_reports``).

Simulation only: nothing here creates orders, signals or permissions.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Header, HTTPException

from .compute_history import dt_of
from .config import settings
from .market_api import validate_symbol
from . import minute_source
from .runtime_gate import market_work_allowed

log = logging.getLogger("strategy_journal")

# Entry semantics changed. Never resume the checkpoint or mix the old fills with these journals.
STRATEGY = ("legacy_grid", "2.0")
HARVEST = ("volatility_harvest", "3.0")
DENSITY = ("density_bounce", "2.0")
POC = ("poc_reversion", "2.0")
SCALP = ("book_tape_scalp", "2.0")
BOOK_STRATEGIES = (DENSITY, SCALP)
WALKED = (STRATEGY, HARVEST, POC)
# Written once by math/scripts/strategy_audit/publish.py: nothing here walks it.
AUDIT = ("strategy_audit", "1.0")
# The same for math/scripts/strategy_audit/run_untouched.py, with a detail row per trade.
UNTOUCHED = ("untouched_levels", "1.0")
# And for math/scripts/strategy_audit/run_scalper.py: seconds of the archived book and tape.
SCALPER = ("second_scalper", "1.0")
# math/scripts/strategy_audit/publish_research.py: level situations without stops, grids and baskets, neural networks.
RESEARCH = (("level_situations", "1.0"), ("grid_baskets", "1.0"), ("neural_walk", "1.0"), ("math_hypotheses", "1.0"),
            ("moving_exits", "1.0"), ("learned_filter", "1.0"), ("smart_money", "1.0"), ("known_methods", "1.0"),
            ("footprint_scalp", "1.0"), ("flow_scalp", "1.0"), ("level_liquidation", "1.0"), ("trader_rules", "1.0"),
            ("winners_losers", "1.0"), ("hedge_pairs", "1.0"), ("auto_search", "1.0"), ("tape_patterns", "1.0"), ("market_models", "1.0"), ("phase_sphere", "1.0"),
            ("more_methods", "1.0"), ("price_action", "1.0"), ("accounts", "1.0"), ("news_trading", "1.0"), ("conductor", "1.0"), ("economy_trading", "1.0"),
            ("channel_sweep", "1.0"), ("pattern_timeframes", "1.0"), ("chaos_trading", "1.0"), ("quantum_trading", "1.0"), ("designed_strategies", "1.0"))
# The accounts of all settings (math/scripts/strategy_audit/every_rating.py): one record, no journal of its own.
RATING = ("every_trade", "1.0")
GLOBE = ("knowledge_globe", "1.0")                                  # layers for a page; no verdicts of strategies
VERSIONS = dict((*WALKED, *BOOK_STRATEGIES, AUDIT, UNTOUCHED, SCALPER, *RESEARCH, RATING, GLOBE))
LOCK_KEY = 0x534A4E31          # one walk at a time across the fleet
STEP_MINUTES = 60 * 1440
MIN_NEW_MINUTES = 10           # do not start a process for every new minute
CLOSED_AFTER = timedelta(minutes=2)
REPORT_EVERY = timedelta(days=1)       # the archive keeps adding trade-side context to older hours
DENSITY_REPORT_EVERY = timedelta(hours=6)
DENSITY_REPORT_DAYS = 28               # fewer days cannot show anything
SUMMARY_TIMEOUT = 180                  # seconds for one computation, also from a cold disk
SUMMARY_SECONDS = 600                  # totals over millions of trades are not recomputed more often
MAX_TRADES = 1000
MINUTE = timedelta(minutes=1)
AUTHORITY = {"trading_authorized": False, "execution_authority": False, "qualified": False}

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS strategy_journal_state(
    strategy_id text NOT NULL, strategy_version text NOT NULL, symbol text NOT NULL,
    first_ts timestamptz, through timestamptz, minutes bigint NOT NULL DEFAULT 0,
    state bytea, status text NOT NULL, waiting_for timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(strategy_id,strategy_version,symbol))""",
    # exit_* and the results stay NULL while the simulated position is open.
    """CREATE TABLE IF NOT EXISTS strategy_journal_trades(
    strategy_id text NOT NULL, strategy_version text NOT NULL, symbol text NOT NULL, variant text NOT NULL,
    level_id bigint NOT NULL, timeframe text NOT NULL, level_type text NOT NULL, level_price double precision NOT NULL,
    level_start timestamptz NOT NULL, direction text NOT NULL, entry_ts timestamptz NOT NULL,
    entry_price double precision NOT NULL, notional double precision NOT NULL, take_profit double precision NOT NULL,
    stop_loss double precision NOT NULL, exit_ts timestamptz, exit_price double precision, exit_reason text,
    gross_pnl double precision, fees double precision, net_pnl double precision,
    vol_24h double precision, trend_7d double precision,
    PRIMARY KEY(symbol,variant,entry_ts,level_id,strategy_id,strategy_version))""",
    """CREATE TABLE IF NOT EXISTS strategy_journal_reports(
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, strategy_id text NOT NULL, strategy_version text NOT NULL,
    symbol text NOT NULL, through timestamptz NOT NULL, report jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now())""",
    """CREATE INDEX IF NOT EXISTS strategy_journal_reports_latest_idx
    ON strategy_journal_reports(symbol,strategy_id,strategy_version,id DESC)""",
]

DETAIL_SCHEMA = [
    # Why a trade was entered: the rule, the target, the values known at the entry and the checks of the entry.
    # Variants that traded the same signal share its row: ``signal_id`` is the ``level_id`` of their trades.
    """CREATE TABLE IF NOT EXISTS strategy_signal_details(
    strategy_id text NOT NULL, strategy_version text NOT NULL, symbol text NOT NULL, signal_id bigint NOT NULL,
    detail jsonb NOT NULL, PRIMARY KEY(symbol,strategy_id,strategy_version,signal_id))""",
    # Results of the entries by the value of one indicator at the entry (one row per range of values).
    """CREATE TABLE IF NOT EXISTS strategy_entry_stats(
    strategy_id text NOT NULL, strategy_version text NOT NULL, symbol text NOT NULL, family text NOT NULL,
    feature text NOT NULL, bucket smallint NOT NULL, lo double precision, hi double precision,
    trades integer NOT NULL, win_rate double precision, net_bps double precision, ci_low_bps double precision,
    ci_high_bps double precision, rest_bps double precision, q double precision,
    sealed_trades integer NOT NULL DEFAULT 0, sealed_win_rate double precision, sealed_net_bps double precision,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(symbol,strategy_id,strategy_version,family,feature,bucket))""",
]

# Trades without a stop or a target; every setting of a strategy that was tried, '*' = the record of the strategy.
CONFIG_SCHEMA = [
    "ALTER TABLE strategy_journal_trades ALTER COLUMN stop_loss DROP NOT NULL, ALTER COLUMN take_profit DROP NOT NULL",
    """CREATE TABLE IF NOT EXISTS strategy_config_stats(
    strategy_id text NOT NULL, strategy_version text NOT NULL, symbol text NOT NULL, name text NOT NULL,
    config text NOT NULL, metrics jsonb NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(symbol,strategy_id,strategy_version,name,config))""",
]

# Length of the unbroken run of minutes after $2: with one minute missing, every
# later row is ahead of its position, so the matches are exactly the prefix.
CONTIGUOUS_SQL = """SELECT count(*) FILTER (WHERE ts=$2::timestamptz + n*interval '1 minute') AS usable, max(ts) AS newest
  FROM (SELECT ts,row_number() OVER (ORDER BY ts) AS n FROM ohlcv_1m
        WHERE symbol=$1 AND ts>$2 AND ts<=$3) x"""
CANDLES_SQL = """SELECT (extract(epoch FROM ts)*1000)::bigint,open,high,low,close FROM ohlcv_1m
  WHERE symbol=$1 AND ts>$2 AND ts<=$3 ORDER BY ts"""
POC_SQL = """SELECT (extract(epoch FROM t.ts)*1000)::bigint,c.open,c.high,c.low,c.close,
    CASE WHEN c.quality_status='ARCHIVE' AND m.status IN ('VERIFIED','COMPACTED')
                  AND c.poc_price>0 AND c.buy_volume+c.sell_volume>0 THEN 'bar'
         WHEN c.ts IS NULL AND (t.ts AT TIME ZONE 'UTC')::date=ANY($4::date[])
                  AND k.ts IS NULL THEN 'quiet'
         ELSE 'missing' END,
    c.poc_price,c.buy_volume+c.sell_volume,c.delta
  FROM generate_series($2::timestamptz+interval '1 minute',$3::timestamptz,interval '1 minute') t(ts)
  LEFT JOIN candles_1m c ON c.symbol=$1 AND c.ts=t.ts
  LEFT JOIN ohlcv_1m k ON k.symbol=$1 AND k.ts=t.ts AND c.ts IS NULL
  LEFT JOIN archive_compaction_manifests m ON m.symbol=$1 AND m.archive_date=(t.ts AT TIME ZONE 'UTC')::date
  ORDER BY t.ts"""
STAGE = ("variant", "level_id", "timeframe", "level_type", "level_price", "level_start", "direction", "entry_ms",
         "entry_price", "notional", "take_profit", "stop_loss", "exit_ms", "exit_price", "exit_reason", "gross_pnl",
         "fees", "net_pnl", "vol_24h", "trend_7d")
_TEXT = {"variant", "timeframe", "level_type", "direction", "exit_reason"}
_BIG = {"level_id", "level_start", "entry_ms", "exit_ms"}
STAGE_SQL = "CREATE TEMP TABLE strategy_journal_stage({}) ON COMMIT DROP".format(",".join(
    f"{c} {'text' if c in _TEXT else 'bigint' if c in _BIG else 'double precision'}" for c in STAGE))
STORE_SQL = """INSERT INTO strategy_journal_trades(strategy_id,strategy_version,symbol,variant,level_id,timeframe,
    level_type,level_price,level_start,direction,entry_ts,entry_price,notional,take_profit,stop_loss,exit_ts,
    exit_price,exit_reason,gross_pnl,fees,net_pnl,vol_24h,trend_7d)
  SELECT $1,$2,$3,variant,level_id,timeframe,level_type,level_price,to_timestamp(level_start/1000.0),direction,
    to_timestamp(entry_ms/1000.0),entry_price,notional,take_profit,stop_loss,to_timestamp(exit_ms/1000.0),
    exit_price,exit_reason,gross_pnl,fees,net_pnl,vol_24h,trend_7d FROM strategy_journal_stage
  ON CONFLICT(symbol,variant,entry_ts,level_id,strategy_id,strategy_version) DO UPDATE SET
    exit_ts=EXCLUDED.exit_ts,exit_price=EXCLUDED.exit_price,exit_reason=EXCLUDED.exit_reason,
    gross_pnl=EXCLUDED.gross_pnl,fees=EXCLUDED.fees,net_pnl=EXCLUDED.net_pnl"""
PATTERN_TRADES_SQL = """SELECT variant,timeframe,direction,(extract(epoch FROM entry_ts)*1000)::bigint,
  (extract(epoch FROM exit_ts)*1000)::bigint,net_pnl,gross_pnl,notional,vol_24h,trend_7d
  FROM strategy_journal_trades WHERE symbol=$1 AND strategy_id=$2 AND strategy_version=$3 AND exit_ts IS NOT NULL"""
# The last value stored inside each hour; it is known when the next hour starts.
HOURLY_SQL = """SELECT extract(epoch FROM date_trunc('hour',ts,'UTC'))::bigint*1000 AS hour,
  (array_agg(funding_rate ORDER BY ts DESC) FILTER (WHERE funding_rate IS NOT NULL))[1]::float8 AS funding_rate,
  (array_agg(open_interest ORDER BY ts DESC) FILTER (WHERE open_interest IS NOT NULL))[1]::float8 AS open_interest,
  (array_agg((extra->>'premium_index')::float8 ORDER BY ts DESC)
     FILTER (WHERE extra->>'premium_index' IS NOT NULL))[1] AS premium_index,
  (array_agg((extra->>'long_short_buy_ratio')::float8 ORDER BY ts DESC)
     FILTER (WHERE extra->>'long_short_buy_ratio' IS NOT NULL))[1] AS long_short_ratio
  FROM derivatives_metrics WHERE symbol=$1 GROUP BY 1 ORDER BY 1"""
TAKER_SQL = """SELECT extract(epoch FROM date_trunc('hour',ts,'UTC'))::bigint*1000 AS hour,
  (sum(buy_volume-sell_volume)/NULLIF(sum(buy_volume+sell_volume),0))::float8 AS taker_imbalance_1h,
  avg(buy_volume+sell_volume)::float8 AS volume_per_minute,
  avg(trade_count)::float8 AS trades_per_minute
  FROM candles_1m WHERE symbol=$1 GROUP BY 1"""
HOURLY_CANDLES_SQL = """SELECT extract(epoch FROM date_trunc('hour',ts,'UTC'))::bigint*1000 AS hour,
  (array_agg(open::float8 ORDER BY ts))[1] AS open,max(high)::float8 AS high,min(low)::float8 AS low,
  (array_agg(close::float8 ORDER BY ts DESC))[1] AS close
  FROM ohlcv_1m WHERE symbol=$1 GROUP BY 1 HAVING count(*)=60 ORDER BY 1"""
HOUR_MS = 3_600_000
# A stored value describes the market for a limited time; older ones are unknown.
CARRY_HOURS = {"funding_rate": 9, "premium_index": 2, "long_short_ratio": 2}


def hourly_context(derivatives, taker):
    """``{feature: [[hour start ms, value known at that hour], ...]}``."""
    out = {f: [] for f in (*CARRY_HOURS, "oi_change_24h", "taker_imbalance_1h")}
    rows = {int(r["hour"]): r for r in derivatives}
    if rows:
        last = {}
        for hour in range(min(rows), max(rows) + HOUR_MS, HOUR_MS):
            r = rows.get(hour)
            for f, keep in CARRY_HOURS.items():
                if r is not None and r[f] is not None:
                    last[f] = (hour, r[f])
                if f in last and hour - last[f][0] < keep * HOUR_MS:
                    out[f].append([hour + HOUR_MS, last[f][1]])
            before = rows.get(hour - 24 * HOUR_MS)
            if r is not None and before is not None and r["open_interest"] and before["open_interest"]:
                out["oi_change_24h"].append([hour + HOUR_MS, r["open_interest"] / before["open_interest"] - 1])
    for feature in ("taker_imbalance_1h", "volume_per_minute", "trades_per_minute"):
        out[feature] = [[int(r["hour"]) + HOUR_MS, r[feature]] for r in taker if r.get(feature) is not None]
    return {f: v for f, v in out.items() if v}


async def run_math(command, directory):
    from .compute_jobs import MATH_ENTRY, math_python
    from .ml_process_supervisor import run_supervised_process
    await run_supervised_process(
        [math_python(), "-m", MATH_ENTRY, command, "--dir", str(directory)],
        timeout_seconds=settings.math_job_timeout_seconds, ram_limit_mb=settings.math_job_ram_limit_mb,
        poll_seconds=.2, grace_seconds=5, env=dict(os.environ), cwd=str(directory))
    return json.loads((pathlib.Path(directory) / "result.json").read_bytes())


async def store_trades(con, strategy, symbol, path):
    """Store a ``trades.csv`` of Math; to be called inside a transaction."""
    await con.execute(STAGE_SQL)
    await con.copy_to_table("strategy_journal_stage", source=str(path), columns=STAGE, format="csv")
    await con.execute(STORE_SQL, *strategy, symbol)


class StrategyJournal:
    def __init__(self, pool, step_minutes=STEP_MINUTES, lock_key=LOCK_KEY, math=run_math, strategies=WALKED):
        self.pool, self.step_minutes, self.lock_key, self.math = pool, int(step_minutes), lock_key, math
        self.strategies = strategies

    async def symbols(self):
        return [r["symbol"] for r in await self.pool.fetch(
            "SELECT symbol FROM market_backfill_state WHERE timeframe='1' AND status='done' ORDER BY symbol")]

    async def _wait(self, strategy, symbol, status, waiting_for=None):
        await self.pool.execute("""INSERT INTO strategy_journal_state(strategy_id,strategy_version,symbol,status,waiting_for)
          VALUES($1,$2,$3,$4,$5) ON CONFLICT(strategy_id,strategy_version,symbol) DO UPDATE
          SET status=EXCLUDED.status,waiting_for=EXCLUDED.waiting_for,updated_at=now()""",
                                *strategy, symbol, status, waiting_for)

    async def step(self, strategy, symbol, now):
        """Advance one strategy and symbol by at most ``step_minutes``; returns the minutes consumed."""
        row = await self.pool.fetchrow("""SELECT first_ts,through,state FROM strategy_journal_state
          WHERE strategy_id=$1 AND strategy_version=$2 AND symbol=$3""", *strategy, symbol)
        cursor = row["through"] if row else None
        if cursor is None:
            table = "candles_1m" if strategy == POC else "ohlcv_1m"
            first = await self.pool.fetchval(f"SELECT min(ts) FROM {table} WHERE symbol=$1", symbol)
            if first is None:
                return 0
            cursor = first - MINUTE
        end = min(now - CLOSED_AFTER, cursor + self.step_minutes * MINUTE)
        if strategy == POC:
            from .history_analysis import frontier
            settled, reason = await frontier(self.pool, symbol, cursor + MINUTE, now)
            if settled is None:
                await self._wait(strategy, symbol, "WAITING_ARCHIVE")
                return 0
            usable = max(0, (min(end, settled - MINUTE) - cursor) // MINUTE)
            gap = reason == "archive_pending" and cursor + usable * MINUTE >= settled - MINUTE
        else:
            found = await self.pool.fetchrow(CONTIGUOUS_SQL, symbol, cursor, end)
            usable = int(found["usable"])
            gap = found["newest"] is not None and found["newest"] > cursor + usable * MINUTE
        if usable < MIN_NEW_MINUTES:
            status = ("WAITING_ARCHIVE" if strategy == POC else "MISSING_MINUTE") if gap else "CURRENT"
            await self._wait(strategy, symbol, status,
                             cursor + (usable + 1) * MINUTE if gap else None)
            return 0
        through = cursor + usable * MINUTE
        work = pathlib.Path(tempfile.mkdtemp(prefix="strategy-journal-"))
        try:
            (work / "step.json").write_text(json.dumps({"schema": "math.journal.step.v1", "symbol": symbol,
                                                        "strategy": strategy[0]}))
            if row and row["state"]:
                (work / "state.in").write_bytes(row["state"])
            async with self.pool.acquire() as con:
                if strategy == POC:
                    async with con.transaction(isolation="repeatable_read", readonly=True):
                        quiet = await minute_source.quiet_days(con, symbol, cursor + MINUTE, through)
                        await con.copy_from_query(POC_SQL, symbol, cursor, through, sorted(quiet),
                                                  output=str(work / "candles.csv"), format="csv")
                else:
                    await con.copy_from_query(CANDLES_SQL, symbol, cursor, through,
                                              output=str(work / "candles.csv"), format="csv")
            result = await self.math("journal-step", work)
            if (result["strategy_id"], result["strategy_version"]) != strategy or dt_of(result["through"]) != through \
                    or result["minutes"] != usable:
                raise RuntimeError("journal step answered for another strategy or window")
            async with self.pool.acquire() as con:
                async with con.transaction():
                    await store_trades(con, strategy, symbol, work / "trades.csv")
                    await con.execute("""INSERT INTO strategy_journal_state(strategy_id,strategy_version,symbol,
                      first_ts,through,minutes,state,status) VALUES($1,$2,$3,$4,$5,$6,$7,$8)
                      ON CONFLICT(strategy_id,strategy_version,symbol) DO UPDATE SET
                      first_ts=COALESCE(strategy_journal_state.first_ts,EXCLUDED.first_ts),through=EXCLUDED.through,
                      minutes=strategy_journal_state.minutes+EXCLUDED.minutes,state=EXCLUDED.state,
                      status=EXCLUDED.status,waiting_for=NULL,updated_at=now()""",
                                      *strategy, symbol, cursor + MINUTE, through, usable,
                                      (work / "state.out").read_bytes(),
                                      "RUNNING" if gap or usable >= self.step_minutes else "CURRENT")
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return usable

    async def report(self, strategy, symbol):
        """Search for patterns when the last search is ``REPORT_EVERY`` old. True when one was made."""
        through = await self.pool.fetchval("""SELECT through FROM strategy_journal_state
          WHERE strategy_id=$1 AND strategy_version=$2 AND symbol=$3""", *strategy, symbol)
        latest = await self.pool.fetchval("""SELECT max(through) FROM strategy_journal_reports
          WHERE strategy_id=$1 AND strategy_version=$2 AND symbol=$3""", *strategy, symbol)
        if through is None or latest is not None and through - latest < REPORT_EVERY:
            return False
        await self.search(strategy, symbol, through)
        return True

    async def density_report(self, symbol, strategy=DENSITY):
        """The same search for the order book days, which arrive in no particular order."""
        days = await self.pool.fetchrow("""SELECT count(*) AS n,max(day) AS newest,max(updated_at) AS changed
          FROM orderbook_archive_days WHERE strategy_id=$1 AND strategy_version=$2 AND symbol=$3 AND status='done'""",
                                        *strategy, symbol)
        if days["n"] < DENSITY_REPORT_DAYS or await self.pool.fetchval("""SELECT EXISTS(
              SELECT 1 FROM strategy_journal_reports WHERE strategy_id=$1 AND strategy_version=$2 AND symbol=$3
              AND (created_at>=$4 OR created_at>now()-$5::interval))""",
                                                                       *strategy, symbol, days["changed"],
                                                                       DENSITY_REPORT_EVERY):
            return False
        end = datetime.combine(days["newest"], datetime.min.time(), timezone.utc) + timedelta(days=1)
        await self.search(strategy, symbol, end)
        return True

    async def search(self, strategy, symbol, through):
        work = pathlib.Path(tempfile.mkdtemp(prefix="strategy-journal-"))
        try:
            async with self.pool.acquire() as con:
                derivatives = await con.fetch(HOURLY_SQL, symbol)
                taker = await con.fetch(TAKER_SQL, symbol)
                candles = await con.fetch(HOURLY_CANDLES_SQL, symbol)
                await con.copy_from_query(PATTERN_TRADES_SQL, symbol, *strategy, output=str(work / "trades.csv"),
                                          format="csv")
            hourly = await asyncio.to_thread(hourly_context, derivatives, taker)
            closed = [[r[f] for f in ("hour", "open", "high", "low", "close")] for r in candles]
            (work / "patterns.json").write_text(json.dumps({"schema": "math.journal.patterns.v1",
                                                            "hourly": hourly, "closed_candles": closed}))
            report = await self.math("journal-patterns", work)
            await self.pool.execute("""INSERT INTO strategy_journal_reports(strategy_id,strategy_version,symbol,
              through,report) VALUES($1,$2,$3,$4,$5::jsonb)""", *strategy, symbol, through, json.dumps(report))
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def run_once(self, now=None):
        """One step per symbol and strategy. Returns {(strategy id, symbol): minutes consumed}."""
        now = now or datetime.now(timezone.utc)
        out = {}
        async with self.pool.acquire() as con:
            if not await con.fetchval("SELECT pg_try_advisory_lock($1)", self.lock_key):
                return out
            try:
                for strategy, symbol in [(s, x) for x in await self.symbols() for s in (*self.strategies, *BOOK_STRATEGIES)]:
                    if not await market_work_allowed(self.pool):
                        break
                    key = strategy[0], symbol
                    try:
                        if strategy in BOOK_STRATEGIES:
                            await self.density_report(symbol, strategy)
                            continue
                        out[key] = await self.step(strategy, symbol, now)
                        # Caught up: a live symbol has new minutes in every pass, so waiting for
                        # a pass without any would postpone the search forever.
                        if out[key] < self.step_minutes and await self.report(strategy, symbol):
                            log.info("strategy patterns searched", extra={
                                "event": "strategy_journal_report", "component": " ".join(key)})
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        out[key] = 0
                        log.exception("strategy journal failed for symbol", extra={
                            "event": "strategy_journal_symbol_failed", "component": " ".join(key)})
            finally:
                await con.execute("SELECT pg_advisory_unlock($1)", self.lock_key)
        return out

    async def run(self, idle_seconds=600):
        while True:
            busy = False
            try:
                result = await self.run_once()
                busy = any(n >= self.step_minutes for n in result.values())
                if busy:
                    log.info("strategy journal pass", extra={"event": "strategy_journal", "component": str(result)})
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("strategy journal failed", extra={"event": "strategy_journal_failed"})
            await asyncio.sleep(1 if busy else idle_seconds)


# ------------------------------------------------------------------ read API

SUMMARY_SQL = """SELECT variant,extract(year FROM entry_ts AT TIME ZONE 'UTC')::int AS year,
  count(*) FILTER (WHERE exit_ts IS NOT NULL) AS trades,count(*) FILTER (WHERE exit_ts IS NULL) AS open,
  count(*) FILTER (WHERE net_pnl>0) AS wins,sum(gross_pnl) AS gross_pnl,sum(fees) AS fees,sum(net_pnl) AS net_pnl,
  sum(notional) FILTER (WHERE exit_ts IS NOT NULL) AS notional,min(entry_ts) AS first_entry,max(entry_ts) AS last_entry
  FROM strategy_journal_trades WHERE symbol=$1 AND strategy_id=$2 AND strategy_version=$3
  GROUP BY 1,2 ORDER BY 1,2"""
VARIANT_STATS_SQL = """WITH closed AS MATERIALIZED (
    SELECT entry_ts,exit_ts,level_id,net_pnl,fees,exit_reason FROM strategy_journal_trades
    WHERE symbol=$1 AND strategy_id=$2 AND strategy_version=$3 AND variant=$4 AND exit_ts IS NOT NULL
  ), curve AS (
    SELECT exit_ts,entry_ts,level_id,sum(net_pnl) OVER w AS equity,
      ntile(160) OVER w AS bucket FROM closed
    WINDOW w AS (ORDER BY exit_ts,entry_ts,level_id ROWS UNBOUNDED PRECEDING)
  ), drawdowns AS (
    SELECT *,greatest(0,max(equity) OVER (ORDER BY exit_ts,entry_ts,level_id ROWS UNBOUNDED PRECEDING))
      -equity AS drawdown FROM curve
  ), points AS (
    SELECT DISTINCT ON(bucket) bucket,(extract(epoch FROM exit_ts)*1000)::bigint AS t,equity FROM drawdowns
    ORDER BY bucket,exit_ts DESC,entry_ts DESC,level_id DESC
  )
  SELECT count(*) AS trades,count(*) FILTER(WHERE net_pnl>0) AS wins,
    sum(net_pnl) AS net_pnl,sum(fees) AS fees,avg(net_pnl) AS average_net,
    (sum(net_pnl) FILTER(WHERE net_pnl>0))/nullif(-(sum(net_pnl) FILTER(WHERE net_pnl<0)),0) AS profit_factor,
    (SELECT max(drawdown) FROM drawdowns) AS max_drawdown,
    (SELECT jsonb_agg(jsonb_build_array(t,equity) ORDER BY bucket) FROM points) AS equity,
    (SELECT jsonb_object_agg(reason,n) FROM (
      SELECT coalesce(exit_reason,'UNKNOWN') reason,count(*) n FROM closed GROUP BY 1
    ) r) AS exit_reasons FROM closed"""


def _ms(value):
    return None if value is None else int(value.timestamp() * 1000)


def _totals(rows):
    trades, notional = sum(r["trades"] for r in rows), sum(r["notional"] or 0 for r in rows)
    net, gross = sum(r["net_pnl"] or 0 for r in rows), sum(r["gross_pnl"] or 0 for r in rows)
    return {"trades": trades, "open": sum(r["open"] for r in rows),
            "win_rate": sum(r["wins"] for r in rows) / trades if trades else None,
            "gross_pnl": gross, "fees": sum(r["fees"] or 0 for r in rows), "net_pnl": net,
            "gross_bps": 1e4 * gross / notional if notional else None,
            "net_bps": 1e4 * net / notional if notional else None}


def summarize(rows):
    variants = {}
    for r in rows:
        variants.setdefault(r["variant"], []).append(r)
    return [{"variant": v, **_totals(rs), "first_entry_ms": _ms(min(r["first_entry"] for r in rs)),
             "last_entry_ms": _ms(max(r["last_entry"] for r in rs)),
             "years": [{"year": r["year"], **_totals([r])} for r in rs]} for v, rs in variants.items()]


def trade_view(r):
    return {"variant": r["variant"], "timeframe": r["timeframe"], "level_type": r["level_type"],
            "level_id": r["level_id"], "chart_timeframe": "1m", "notional": r["notional"],
            "level_price": r["level_price"], "level_start_ms": _ms(r["level_start"]), "direction": r["direction"],
            "entry_ts_ms": _ms(r["entry_ts"]), "entry_price": r["entry_price"], "take_profit": r["take_profit"],
            "stop_loss": r["stop_loss"], "exit_ts_ms": _ms(r["exit_ts"]), "exit_price": r["exit_price"],
            "exit_reason": r["exit_reason"], "gross_pnl": r["gross_pnl"], "fees": r["fees"], "net_pnl": r["net_pnl"],
            "net_bps": None if r["net_pnl"] is None else 1e4 * r["net_pnl"] / r["notional"]}


SUMMARY_FORMAT = "1"           # of ``summarize``; kept totals of another format are counted again
KEPT_SQL = "SELECT mark,variants FROM strategy_journal_summaries WHERE strategy_id=$1 AND strategy_version=$2 AND symbol=$3"
KEEP_SQL = """INSERT INTO strategy_journal_summaries(strategy_id,strategy_version,symbol,mark,variants) VALUES($1,$2,$3,$4,$5::jsonb)
  ON CONFLICT(strategy_id,strategy_version,symbol) DO UPDATE SET mark=EXCLUDED.mark,variants=EXCLUDED.variants,counted_at=now()"""
RECORDS_SQL = """SELECT strategy_id,name,metrics->>'verdict' verdict,metrics->>'words' words,metrics->'walk_forward' walk,metrics->'holdout' sealed
  FROM strategy_config_stats WHERE symbol=$1 AND config='*' AND name NOT IN ('ENGINE','RATING','PORTFOLIO') AND strategy_id<>'knowledge_globe' AND (strategy_id,strategy_version) IN (SELECT * FROM unnest($2::text[],$3::text[]))"""
BEST = 5


def records_view(rows):
    """Per strategy family: how many have which verdict and the best by the LOW end of the likely range before 2026."""
    out = {}
    for r in rows:
        walk, sealed = ((json.loads(x) if isinstance(x, str) else x) or {} for x in (r["walk"], r["sealed"]))
        yearly = walk.get("year_ci") is not None                    # grids and baskets: % a year instead of a trade
        kind, ci = ("year_pct", "year_ci") if yearly else ("net_bps", "net_ci")
        value = walk.get("valued_bps", walk.get(kind)) if not yearly else walk.get(kind)
        journal = out.setdefault(r["strategy_id"], {"strategy": r["strategy_id"], "unit": kind, "total": 0, "verdicts": {}, "best": []})
        journal["total"] += 1
        journal["verdicts"][r["verdict"]] = journal["verdicts"].get(r["verdict"], 0) + 1
        low, high = (walk.get(ci) or [None, None])[:2]
        if low is not None and r["verdict"] != "мало данных":
            journal["unit"] = kind
            journal["best"].append({"name": r["name"], "words": r["words"], "verdict": r["verdict"], "trades": walk.get("trades"), "value": value, "low": low, "high": high,
                                    "sealed_trades": sealed.get("trades"), "sealed": sealed.get(kind)})
    for journal in out.values():
        journal["best"] = sorted(journal["best"], key=lambda x: -x["low"])[:BEST]
    return sorted(out.values(), key=lambda x: x["strategy"])


def models_view(rows):
    out = []
    for r in rows:
        m, h = ((json.loads(x) if isinstance(x, str) else x) or {} for x in (r["metrics"], r["hyperparameters"]))
        out.append({"family": r["model_family"], "status": r["status"], "created_ms": _ms(r["created_at"]), "target": h.get("target_key"), "samples": m.get("training_samples"),
                    "correlations": [f.get("correlation") for f in m.get("fold_metrics") or [] if isinstance(f, dict)][:20], "passed": r["passed"]})
    return out


def build_router(get_pool, read_auth):
    router = APIRouter(prefix="/market/v1/strategy-journal")
    cache, running = {}, {}

    def identity(strategy, symbol):
        """The common head of every answer; refuses unknown strategies and symbols."""
        validate_symbol(symbol)
        if strategy not in VERSIONS:
            raise HTTPException(400, "unknown strategy")
        key = strategy, VERSIONS[strategy]
        return key, {"schema": "grid.strategy-journal.v1", "simulation": True, "strategy_id": key[0],
                     "strategy_version": key[1], **AUTHORITY, "symbol": symbol}

    async def variants(key, symbol, mark):
        """Totals per variant, computed again when ``mark`` moved and they are old enough.

        One computation serves everybody who asks and outlives a client that gave up waiting
        (the first read of a large journal from a cold disk). Known totals are answered at
        once while newer ones are computed; they are kept in the database over a restart."""
        mark = f"{SUMMARY_FORMAT}|{mark!r}"
        if (key, symbol) not in cache:
            kept = await get_pool().fetchrow(KEPT_SQL, *key, symbol)
            if kept is not None and kept["mark"].startswith(f"{SUMMARY_FORMAT}|"):
                found = kept["variants"]
                cache.setdefault((key, symbol), (float("-inf"), kept["mark"], json.loads(found) if isinstance(found, str) else found))

        async def compute():
            async with get_pool().acquire() as con, con.transaction(readonly=True):
                # The rows of one strategy lie together: its index beats reading the
                # whole journal, which the default cost of a random page suggests.
                await con.execute("SET LOCAL random_page_cost=1.1")
                rows = summarize(await con.fetch(SUMMARY_SQL, symbol, *key, timeout=SUMMARY_TIMEOUT))
            cache[key, symbol] = time.monotonic(), mark, rows
            try:
                await get_pool().execute(KEEP_SQL, *key, symbol, mark, json.dumps(rows, default=float, allow_nan=False))
            except Exception:                                            # the answer is there; the next start counts again
                log.warning("journal summary not kept", exc_info=True, extra={"event": "strategy_journal_summary_not_kept", "component": key[0]})

        def done(task):
            running.pop((key, symbol), None)
            if not task.cancelled() and task.exception():
                log.warning("journal summary failed", exc_info=task.exception(),
                            extra={"event": "strategy_journal_summary_failed", "component": key[0]})

        at, seen, rows = cache.get((key, symbol), (0, None, None))
        if rows is None or seen != mark and time.monotonic() - at > SUMMARY_SECONDS:
            task = running.get((key, symbol))
            if task is None:
                task = running[key, symbol] = asyncio.create_task(compute())
                task.add_done_callback(done)
            if rows is None:
                await asyncio.shield(task)
                rows = cache[key, symbol][2]
        return rows

    async def density_summary(key, base, symbol):
        d = await get_pool().fetchrow("""SELECT count(*) AS total,count(*) FILTER (WHERE status='done') AS done,
          count(*) FILTER (WHERE status='unavailable') AS unavailable,count(*) FILTER (WHERE status='failed') AS failed,
          min(day) FILTER (WHERE status='done') AS first,max(day) FILTER (WHERE status='done') AS last,
          sum(densities) AS densities,sum(reached) AS reached,sum(pulled) AS pulled,max(updated_at) AS updated,
          count(*) FILTER (WHERE updated_at>now()-interval '1 hour' AND status='done') AS recent,
          extract(epoch FROM now()-min(updated_at) FILTER (WHERE updated_at>now()-interval '1 hour' AND status='done'))
            ::float8 AS seconds
          FROM orderbook_archive_days WHERE strategy_id=$1 AND strategy_version=$2 AND symbol=$3""", *key, symbol)
        files = await get_pool().fetchrow("""SELECT count(*) AS retained_days,COALESCE(sum(bytes),0)::bigint AS retained_bytes
          FROM orderbook_archive_files WHERE symbol=$1""", symbol)
        base = {**base, "book_archive": dict(files)}
        awaiting = 0
        if key == SCALP:
            awaiting = await get_pool().fetchval("""SELECT count(*) FROM orderbook_archive_days b
              WHERE b.strategy_id=$1 AND b.strategy_version=$2 AND b.symbol=$3
                AND b.status NOT IN ('unavailable','failed') AND NOT EXISTS (
                  SELECT 1 FROM orderbook_archive_days s WHERE s.strategy_id=$4 AND s.strategy_version=$5
                    AND s.symbol=b.symbol AND s.day=b.day)""", *DENSITY, symbol, *SCALP)
        left = d["total"] - d["done"] - d["unavailable"] - d["failed"]
        day = lambda x: x.isoformat() if x is not None else None
        status = "RUNNING" if left else "WAITING_INPUT" if awaiting else "CURRENT" if d["total"] else "NOT_STARTED"
        return {**base, "status": status, "updated_ms": _ms(d["updated"]),
                "days": {**{k: d[k] for k in ("done", "unavailable", "failed")}, "total": d["total"] + awaiting,
                         "ready": d["total"], "awaiting_inputs": awaiting,
                         # The oldest of the recent days only marks the start of the measured time.
                         "per_hour": 3600 * (d["recent"] - 1) / d["seconds"] if d["recent"] > 1 and d["seconds"] else None,
                         "first": day(d["first"]), "last": day(d["last"])},
                "densities": {k: d[k] for k in ("densities", "reached", "pulled")},
                "variants": await variants(key, symbol, d["done"]) if d["done"] else []}

    @router.get("")
    async def summary(symbol: str, strategy: str = STRATEGY[0], x_grid_token: str = Header(default="")):
        """Progress and results per variant and year of entry."""
        read_auth(x_grid_token)
        key, base = identity(strategy, symbol)
        if key in BOOK_STRATEGIES:
            return await density_summary(key, base, symbol)
        state = await get_pool().fetchrow("""SELECT first_ts,through,minutes,status,waiting_for,updated_at
          FROM strategy_journal_state WHERE strategy_id=$1 AND strategy_version=$2 AND symbol=$3""", *key, symbol)
        if state is None:
            return {**base, "status": "NOT_STARTED", "variants": []}
        return {**base, "status": state["status"], "first_ms": _ms(state["first_ts"]),
                "through_ms": _ms(state["through"]), "minutes": state["minutes"],
                "waiting_for_ms": _ms(state["waiting_for"]), "updated_ms": _ms(state["updated_at"]),
                # A walked journal changes with its minutes; a published one also with every publication.
                "variants": await variants(key, symbol, state["minutes"] if key in WALKED else (state["minutes"], state["updated_at"]))}

    @router.get("/trades")
    async def trades(symbol: str, variant: str, start_ms: int | None = None, end_ms: int | None = None,
                     limit: int = 200, strategy: str = STRATEGY[0], x_grid_token: str = Header(default=""),
                     overlap: bool = False):
        """Positions opened or closed in the visible period, newest entry first."""
        read_auth(x_grid_token)
        key, base = identity(strategy, symbol)
        try:
            lo, hi = dt_of(start_ms or 0), dt_of(end_ms if end_ms is not None else 253_402_214_400_000)
        except (OverflowError, ValueError):
            raise HTTPException(400, "invalid window") from None
        limit = max(1, min(int(limit), MAX_TRADES))
        rows = await get_pool().fetch("""SELECT * FROM strategy_journal_trades WHERE symbol=$1 AND variant=$2
          AND entry_ts<$4 AND (entry_ts>=$3 OR (exit_ts>=$3 AND exit_ts<$4) OR ($8 AND (exit_ts IS NULL OR exit_ts>=$3)))
          AND strategy_id=$5 AND strategy_version=$6
          ORDER BY entry_ts DESC,level_id DESC LIMIT $7""", symbol, variant, lo, hi, *key, limit + 1, overlap, timeout=5)
        return {**base, "variant": variant, "truncated": len(rows) > limit,
                "trades": [trade_view(r) for r in rows[:limit]]}

    @router.get("/detail")
    async def detail(symbol: str, level_id: int, strategy: str = STRATEGY[0], x_grid_token: str = Header(default="")):
        """The reason of one entry; ``detail`` is null for strategies that store none."""
        read_auth(x_grid_token)
        key, base = identity(strategy, symbol)
        if not 0 <= level_id < 2**63:
            raise HTTPException(400, "invalid level_id")
        value = await get_pool().fetchval("""SELECT detail FROM strategy_signal_details WHERE symbol=$1
          AND strategy_id=$2 AND strategy_version=$3 AND signal_id=$4""", symbol, *key, level_id)
        return {**base, "level_id": level_id, "detail": json.loads(value) if isinstance(value, str) else value}

    @router.get("/entry-stats")
    async def entry_stats(symbol: str, family: str = "", strategy: str = STRATEGY[0], x_grid_token: str = Header(default="")):
        """Results of the entries by the value of each indicator at the entry."""
        read_auth(x_grid_token)
        key, base = identity(strategy, symbol)
        rows = await get_pool().fetch("""SELECT family,feature,bucket,lo,hi,trades,win_rate,net_bps,ci_low_bps,ci_high_bps,
          rest_bps,q,sealed_trades,sealed_win_rate,sealed_net_bps FROM strategy_entry_stats WHERE symbol=$1
          AND strategy_id=$2 AND strategy_version=$3 AND ($4='' OR family=$4) ORDER BY family,feature,bucket LIMIT 5000""",
                                      symbol, *key, family)
        return {**base, "rows": [dict(r) for r in rows]}

    @router.get("/configs")
    async def configs(symbol: str, name: str, strategy: str = STRATEGY[0], x_grid_token: str = Header(default="")):
        """Every setting tried of one strategy, and its record (``*``)."""
        read_auth(x_grid_token)
        key, base = identity(strategy, symbol)
        rows = await get_pool().fetch("""SELECT config,metrics FROM strategy_config_stats WHERE symbol=$1 AND strategy_id=$2
          AND strategy_version=$3 AND name=$4 ORDER BY config LIMIT 1000""", symbol, *key, name)
        read = {r["config"]: json.loads(r["metrics"]) if isinstance(r["metrics"], str) else r["metrics"] for r in rows}
        return {**base, "name": name, "record": read.pop("*", None), "rows": [{"config": k, **v} for k, v in read.items()]}

    @router.get("/records")
    async def records(symbol: str, x_grid_token: str = Header(default="")):
        """Verdicts of every researched strategy together, and the models trained on the journals."""
        read_auth(x_grid_token)
        _, base = identity(STRATEGY[0], symbol)
        rows = await get_pool().fetch(RECORDS_SQL, symbol, list(VERSIONS), list(VERSIONS.values()))
        models = await get_pool().fetch("""SELECT r.model_family,r.status,r.created_at,r.hyperparameters,e.metrics,e.passed FROM model_registry r
          LEFT JOIN LATERAL (SELECT metrics,passed FROM model_evaluations WHERE model_id=r.id ORDER BY created_at DESC LIMIT 1) e ON true
          ORDER BY r.created_at DESC LIMIT 20""")
        return {**{k: v for k, v in base.items() if not k.startswith("strategy_")}, "journals": records_view(rows), "models": models_view(models)}

    @router.get("/patterns")
    async def patterns(symbol: str, strategy: str = STRATEGY[0], x_grid_token: str = Header(default="")):
        """The latest search for conditions under which a variant made money."""
        read_auth(x_grid_token)
        key, base = identity(strategy, symbol)
        row = await get_pool().fetchrow("""SELECT through,created_at,report FROM strategy_journal_reports
          WHERE symbol=$1 AND strategy_id=$2 AND strategy_version=$3 ORDER BY id DESC LIMIT 1""", symbol, *key)
        if row is None:
            return {**base, "report": None}
        return {**base, "through_ms": _ms(row["through"]), "created_ms": _ms(row["created_at"]),
                "report": json.loads(row["report"]) if isinstance(row["report"], str) else row["report"]}

    @router.get("/stats")
    async def stats(symbol: str, variant: str, strategy: str = STRATEGY[0], x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        key, base = identity(strategy, symbol)
        row = dict(await get_pool().fetchrow(VARIANT_STATS_SQL, symbol, *key, variant))
        for field, empty in (("equity", []), ("exit_reasons", {})):
            value = row[field]
            row[field] = json.loads(value) if isinstance(value, str) else value or empty
        return {**base, "variant": variant, **row}

    return router
