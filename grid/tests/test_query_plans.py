"""Hot read paths use indexes and return exactly what the old full-scan queries did."""
import ast
import asyncio
import math
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg
import pytest

from grid import cold_start, market_api
from grid.db_stats import COUNTED_TABLES, database_stats
from grid.migrations import MIGRATIONS

DSN = os.environ.get("POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="POSTGRES_DSN not set")

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SYMBOLS = ("AAAUSDT", "BBBUSDT", "CCCUSDT")
ARCHIVE_MINUTES = 6000
LIVE_MINUTES = 300

TABLES = """
CREATE TABLE candles_1m(symbol text NOT NULL, ts timestamptz NOT NULL, open numeric NOT NULL,
  high numeric NOT NULL, low numeric NOT NULL, close numeric NOT NULL, buy_volume numeric NOT NULL,
  sell_volume numeric NOT NULL, delta numeric NOT NULL, trade_count integer NOT NULL, poc_price numeric,
  quality_status text NOT NULL DEFAULT 'UNKNOWN', quality_reasons jsonb, PRIMARY KEY(symbol, ts));
CREATE TABLE market_features_1m(symbol text NOT NULL, ts timestamptz NOT NULL, eligible boolean NOT NULL,
  quality_status text NOT NULL, features jsonb NOT NULL, capabilities jsonb NOT NULL DEFAULT '{}',
  PRIMARY KEY(symbol, ts));
CREATE INDEX market_features_1m_eligible_idx ON market_features_1m(eligible, ts DESC);
CREATE TABLE ohlcv_1m(symbol text NOT NULL, ts timestamptz NOT NULL, close numeric NOT NULL,
  open numeric, high numeric, low numeric, volume numeric, turnover numeric, PRIMARY KEY(symbol, ts));
CREATE TABLE archive_compaction_manifests(symbol text, archive_date date, status text, derived_candles bigint,
  PRIMARY KEY(symbol, archive_date));
CREATE TABLE poc_lifecycle(symbol text NOT NULL, source_ts timestamptz NOT NULL, first_touch_ts timestamptz);
CREATE TABLE level_events(id bigserial PRIMARY KEY, symbol text NOT NULL);
CREATE TABLE analysis_watermarks(dataset text, symbol text, analyzed_through timestamptz);
"""

# The queries these changes replaced, kept verbatim as the reference results.
OLD_CANDLES_SQL = """
WITH latest AS (SELECT max(ts) AS ts FROM candles_1m WHERE symbol=$1),
rows AS (
  SELECT date_bin($2::interval, c.ts, TIMESTAMPTZ '1970-01-01 00:00:00+00') AS bucket,
         c.ts, c.open, c.high, c.low, c.close, c.buy_volume, c.sell_volume,
         c.delta, c.trade_count, c.poc_price
  FROM candles_1m c, latest
  WHERE c.symbol=$1 AND latest.ts IS NOT NULL
    AND c.ts >= date_bin($2::interval, latest.ts, TIMESTAMPTZ '1970-01-01 00:00:00+00') - $2::interval * ($3::int - 1)
)
SELECT bucket,
       (array_agg(open ORDER BY ts))[1] AS open,
       max(high) AS high, min(low) AS low,
       (array_agg(close ORDER BY ts DESC))[1] AS close,
       sum(buy_volume) AS buy_volume, sum(sell_volume) AS sell_volume,
       sum(delta) AS delta, sum(trade_count) AS trade_count,
       count(*) AS minutes, max(ts) AS last_ts,
       (array_agg(poc_price ORDER BY ts))[1] AS first_poc
FROM rows GROUP BY bucket ORDER BY bucket
"""
OLD_HYDRATE_SQL = """WITH ranked AS (
  SELECT symbol,ts,quality_status,features,
         row_number() OVER(PARTITION BY symbol ORDER BY ts DESC) rn
  FROM market_features_1m
  WHERE eligible=true AND quality_status='GOOD'
    AND ($1::timestamptz IS NULL OR ts<=$1))
  SELECT symbol,ts,quality_status,features FROM ranked WHERE rn<=128
  ORDER BY symbol,ts"""
FRONTIER_SQL = """SELECT min(ts) FROM candles_1m
      WHERE symbol=$1 AND quality_status<>'ARCHIVE'"""


def hydrate_sql():
    tree = ast.parse(Path(__file__).resolve().parents[1].joinpath(
        "grid/scientific_service.py").read_text(encoding="utf-8"))
    hydrate = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)
                   and n.name == "_hydrate_features")
    fetch = next(n for n in ast.walk(hydrate) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and n.func.attr == "fetch")
    return fetch.args[0].value


def frontier_sql_in_source():
    return FRONTIER_SQL in Path(__file__).resolve().parents[1].joinpath(
        "grid/history_analysis.py").read_text(encoding="utf-8")


async def plan(con, sql, *args):
    return "\n".join(r[0] for r in await con.fetch("EXPLAIN " + sql, *args))


async def populate(con):
    await con.execute(TABLES)
    for sql in next(sqls for version, _, sqls in MIGRATIONS if version == 54):
        await con.execute(sql)
    total = ARCHIVE_MINUTES + LIVE_MINUTES
    for k, symbol in enumerate(SYMBOLS):
        await con.execute("""INSERT INTO candles_1m
          SELECT $1, $2::timestamptz + make_interval(mins => i), 100+i%7, 101+i%11, 99-i%5, 100+i%13,
                 i%3, i%4, i%3-i%4, i, CASE WHEN i%9=0 THEN NULL ELSE 100+i%5 END,
                 CASE WHEN i < $3 THEN 'ARCHIVE' ELSE 'GOOD' END
          FROM generate_series(0, $4 - 1) i WHERE i%17<>5""", symbol, T0, ARCHIVE_MINUTES, total - k * 10)
        await con.execute("""INSERT INTO market_features_1m(symbol,ts,eligible,quality_status,features)
          SELECT $1, $2::timestamptz + make_interval(mins => i), i%5<>0,
                 CASE WHEN i%7=0 THEN 'PARTIAL' ELSE 'GOOD' END, jsonb_build_object('i', i)
          FROM generate_series(0, $3 - 1) i""", symbol, T0, 2000 if k < 2 else 100)
        await con.execute("""INSERT INTO ohlcv_1m SELECT $1, $2::timestamptz + make_interval(mins => i), i
          FROM generate_series(0, $3 - 1) i""", symbol, T0, (1500, 1440, 1439)[k])
    await con.execute("""INSERT INTO poc_lifecycle SELECT 'AAAUSDT', $1::timestamptz,
      CASE WHEN i%2=0 THEN $1::timestamptz END FROM generate_series(1, 41) i""", T0)
    await con.execute("INSERT INTO level_events(symbol) SELECT 'AAAUSDT' FROM generate_series(1, 20)")
    await con.execute("ANALYZE")


def with_schema(scenario):
    async def run():
        schema = "qp_" + uuid.uuid4().hex[:8]
        admin = await asyncpg.connect(DSN)
        await admin.execute(f"CREATE SCHEMA {schema}")
        try:
            pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2,
                                             server_settings={"search_path": schema})
            try:
                async with pool.acquire() as con:
                    await populate(con)
                await scenario(pool)
            finally:
                await pool.close()
        finally:
            await admin.execute(f"DROP SCHEMA {schema} CASCADE")
            await admin.close()
    asyncio.run(run())


def test_frontier_live_minute_uses_partial_index():
    assert frontier_sql_in_source()

    async def scenario(pool):
        async with pool.acquire() as con:
            await con.execute("SET enable_seqscan=off")  # tiny table: only the index choice matters
            text = await plan(con, FRONTIER_SQL, "AAAUSDT")
            assert "candles_1m_live_idx" in text, text
            await con.execute("RESET enable_seqscan")
            for symbol in SYMBOLS:
                expected = await con.fetchval("""SELECT min(ts) FROM candles_1m
                  WHERE symbol=$1 AND quality_status IS DISTINCT FROM 'ARCHIVE'""", symbol)
                assert await con.fetchval(FRONTIER_SQL, symbol) == expected
                assert expected == T0 + timedelta(minutes=ARCHIVE_MINUTES)
    with_schema(scenario)


def test_candles_match_old_query_and_bound_is_an_index_condition():
    """Without klines or quiet days the merged minute source (grid.minute_source)
    returns exactly the old candles_1m-only roll-up (the old columns)."""
    async def scenario(pool):
        async with pool.acquire() as con:
            await con.execute("DELETE FROM ohlcv_1m")
            latest = await con.fetchval(market_api.LATEST_CANDLE_SQL, "AAAUSDT", market_api._FAR_FUTURE)
            text = await plan(con, market_api.CANDLES_SQL, "AAAUSDT", timedelta(minutes=60), 3, latest)
            assert "Index Cond" in text and "ts >=" in text.split("Index Cond", 1)[1], text
            assert "Seq Scan on candles_1m" not in text and "Seq Scan on ohlcv_1m" not in text, text
            for symbol in SYMBOLS + ("NONEUSDT",):
                for minutes in (1, 5, 15, 60, 240, 1440):
                    for count in (1, 2, 7, 500):
                        step = timedelta(minutes=minutes)
                        old = await con.fetch(OLD_CANDLES_SQL, symbol, step, count)
                        new = await market_api.fetch_candle_rows(con, symbol, step, count)
                        keys = list(old[0].keys()) if old else []
                        assert [tuple(r[k] for k in keys) for r in new] == [tuple(r) for r in old], (
                            symbol, minutes, count)
                        assert all(set(keys) <= set(r) for r in new)
                        cache = {}
                        for _ in range(2):  # filling the cache, then answering from it
                            assert await market_api.fetch_candle_rows_cached(con, symbol, step, count, cache) == new
    with_schema(scenario)


def test_candle_bounds_do_not_follow_the_clock_changes_of_the_session():
    async def scenario(pool):
        async with pool.acquire() as con:
            async with con.transaction():
                await con.execute("SET LOCAL timezone='Europe/Berlin'")
                for latest in (datetime(2026, 11, 10, tzinfo=timezone.utc), datetime(2026, 4, 10, tzinfo=timezone.utc),
                               datetime(2026, 10, 25, tzinfo=timezone.utc)):
                    lo, hi = await con.fetchrow(
                        f"SELECT {market_api._LO}, {market_api._HI} WHERE $1::text<>''", "x", timedelta(days=1), 61, latest)
                    assert (lo, hi) == (latest - timedelta(days=60), latest + timedelta(days=1))
    with_schema(scenario)


def test_feature_hydration_matches_window_query_without_sorting_all_rows():
    sql = hydrate_sql()

    async def scenario(pool):
        async with pool.acquire() as con:
            # Checkpoint before, inside and after the data; NULL means no checkpoint.
            for checkpoint in (None, T0 - timedelta(days=1), T0 + timedelta(minutes=50),
                               T0 + timedelta(minutes=1500), T0 + timedelta(days=30)):
                old = await con.fetch(OLD_HYDRATE_SQL, checkpoint)
                new = await con.fetch(sql, checkpoint)
                assert [tuple(r) for r in new] == [tuple(r) for r in old], checkpoint
            assert len(await con.fetch(sql, None)) == 128 * 2 + 68  # CCC: i<100 with i%5 and i%7 nonzero
            text = await plan(con, sql, None)
            assert "WindowAgg" not in text and "market_features_1m_hydrate_idx" in text, text
            assert "Seq Scan on market_features_1m" not in text, text
    with_schema(scenario)


async def exact_readiness(pool, policy):
    """The pre-change full-count readiness, as the reference."""
    rows = await pool.fetch("""SELECT c.symbol,count(*) candles,
      (SELECT count(*) FROM market_features_1m f WHERE f.symbol=c.symbol) features
      FROM ohlcv_1m c GROUP BY c.symbol""")
    mature = [r for r in rows if r["candles"] >= policy.min_candles_per_symbol
              and r["features"] >= policy.min_feature_rows_per_symbol]
    poc = await pool.fetchval("SELECT count(*) FROM poc_lifecycle WHERE first_touch_ts IS NOT NULL")
    levels = await pool.fetchval("SELECT count(*) FROM level_events")
    ready = (len(mature) >= policy.min_symbols and poc >= policy.min_poc_events
             and levels >= policy.min_level_events)
    return {"ready": ready, "symbols": len(rows), "mature_symbols": len(mature),
            "poc": poc, "levels": levels}


class SchemaPool:
    """readiness() checks table_schema='public'; point it at the test schema."""

    def __init__(self, pool):
        self.pool = pool

    async def fetch(self, sql, *args):
        if "information_schema.tables" in sql:
            sql = sql.replace("table_schema='public'", "table_schema=current_schema()")
        return await self.pool.fetch(sql, *args)

    async def fetchval(self, sql, *args):
        return await self.pool.fetchval(sql, *args)


def test_cold_start_bounded_probes_keep_readiness_exact():
    policies = [cold_start.ColdStartPolicy()]
    for candles in (0, 1439, 1440, 1441, 1500, 1501):
        for features in (-1, 99, 100, 2000, 2001):
            for symbols in (1, 2, 3):
                policies.append(cold_start.ColdStartPolicy(candles, features, symbols, 21, 20))
    for poc, levels in ((20, 20), (21, 20), (22, 20), (21, 21), (0, 0), (21, 19.5), (20.5, 20)):
        policies.append(cold_start.ColdStartPolicy(1440, 720, 1, poc, levels))

    async def scenario(raw):
        pool = SchemaPool(raw)
        outcomes = set()
        for policy in policies:
            snap = await cold_start.readiness(pool, policy)
            ref = await exact_readiness(pool, policy)
            assert snap["ready"] == ref["ready"], policy
            outcomes.add((ref["ready"], ref["mature_symbols"]))
            assert snap["state"] == (cold_start.RESEARCH_READY if ref["ready"] else cold_start.WARMING)
            assert (snap["symbols"], snap["mature_symbols"]) == (ref["symbols"], ref["mature_symbols"]), policy
            assert snap["poc_events"] == min(ref["poc"], max(math.ceil(policy.min_poc_events), 0))
            assert snap["level_events"] == min(ref["levels"], max(math.ceil(policy.min_level_events), 0))
            assert (snap["poc_events"] >= policy.min_poc_events) == (ref["poc"] >= policy.min_poc_events)
            assert (snap["level_events"] >= policy.min_level_events) == (ref["levels"] >= policy.min_level_events)
        assert {ready for ready, _ in outcomes} == {True, False}
        assert {mature for _, mature in outcomes} == {0, 1, 2, 3}
        await raw.execute("TRUNCATE ohlcv_1m")
        snap = await cold_start.readiness(pool)
        assert snap == {"state": cold_start.COLLECTING, "ready": False, "symbols": 0, "reason": "no_market_data"}
    with_schema(scenario)


def test_db_stats_uses_catalog_estimates():
    async def scenario(pool):
        async with pool.acquire() as con:
            await con.execute("CREATE TABLE footprint_1m(symbol text, ts timestamptz)")
            await con.execute("INSERT INTO footprint_1m SELECT 'A', now() FROM generate_series(1, 1000)")
            await con.execute("CREATE TABLE market_events(id int)")  # never analyzed: reltuples = -1
            await con.execute("ANALYZE footprint_1m")
            exact = await con.fetchval("SELECT count(*) FROM candles_1m")
        st = await database_stats(pool)
        assert st["counts_estimated"] is True
        assert set(st["counts"]) == set(COUNTED_TABLES)
        assert st["counts"]["footprint_1m"] == 1000
        assert st["counts"]["candles_1m"] == exact
        assert st["counts"]["market_events"] == 0
        assert st["counts"]["orderbook_snapshots"] is None  # missing table
    with_schema(scenario)


def test_db_stats_has_no_full_count_of_big_tables():
    source = Path(__file__).resolve().parents[1].joinpath("grid/db_stats.py").read_text(encoding="utf-8")
    assert 'f"SELECT count(*) FROM {t}"' not in source


OLD_AGENTS_SQL = """WITH scoped AS (
  SELECT symbol,event_ts,agent,state,score,direction,features,
         max(event_ts) OVER(PARTITION BY symbol,agent) newest
  FROM micro_agent_signals
  WHERE (source_event_id IS NULL OR source_event_id<=$1) AND ($2::timestamptz IS NULL OR event_ts<=$2)
), ranked AS (
  SELECT symbol,event_ts,agent,state,score,direction,features,
         row_number() OVER(PARTITION BY symbol,agent ORDER BY event_ts DESC) rn
  FROM scoped WHERE event_ts>newest-interval '7 days')
  SELECT symbol,event_ts,agent,state,score,direction,features
  FROM ranked WHERE rn<=600 ORDER BY symbol,agent,event_ts"""


def test_agent_hydration_matches_window_query_and_reads_only_the_newest_rows():
    from grid.scientific_service import MICRO_AGENTS_SQL

    async def scenario(pool):
        async with pool.acquire() as con:
            await con.execute("""CREATE TABLE micro_agent_signals(symbol text NOT NULL,event_ts timestamptz NOT NULL,
              agent text NOT NULL,state text,score double precision,direction text,features jsonb,source_event_id bigint);
              CREATE INDEX micro_agent_signals_lookup_idx ON micro_agent_signals(symbol,agent,event_ts DESC)""")
            assert await con.fetch(MICRO_AGENTS_SQL, 10, None) == []
            # AAA/oi: dense; AAA/volume: 20 days, so the 7-day bound cuts; BBB/oi: a handful.
            for symbol, agent, seconds, n, first in (("AAA", "oi", 60, 5000, 0), ("AAA", "volume", 3600, 480, 5000),
                                                     ("BBB", "oi", 60, 7, 5480)):
                await con.execute("""INSERT INTO micro_agent_signals SELECT $1,$2::timestamptz+make_interval(secs=>i*$4),$3,'S',i,
                  'UP',jsonb_build_object('i',i),CASE WHEN i%5=0 THEN NULL ELSE $6+i END FROM generate_series(0,$5-1) i""",
                                  symbol, T0, agent, float(seconds), n, first)
            await con.execute("ANALYZE micro_agent_signals")
            for last, at in ((10**9, None), (3000, None), (10**9, T0 + timedelta(hours=30)), (0, T0 - timedelta(days=1))):
                old = await con.fetch(OLD_AGENTS_SQL, last, at)
                new = await con.fetch(MICRO_AGENTS_SQL, last, at)
                assert [tuple(r) for r in new] == [tuple(r) for r in old], (last, at)
            assert len(await con.fetch(MICRO_AGENTS_SQL, 10**9, None)) == 600 + 168 + 7
            text = await plan(con, MICRO_AGENTS_SQL, 10**9, None)
            assert "Seq Scan on micro_agent_signals" not in text, text
    with_schema(scenario)
