import asyncio
import os
import uuid

import pytest

from grid import derivatives_backfill as db


def test_parse_rows_per_dataset_skips_bad_rows():
    assert db.parse_rows("mark_price", [["60000", "1", "2", "0.5", "1.5"], ["x"]]) == [(60000, {"mark_price": "1.5"})]
    assert db.parse_rows("open_interest", [{"timestamp": "300000", "openInterest": "12.5"}, {}]) == [
        (300000, {"open_interest": "12.5"})]
    assert db.parse_rows("funding", [{"fundingRateTimestamp": "1", "fundingRate": "0.0001"}]) == [
        (1, {"funding_rate": "0.0001"})]
    assert db.parse_rows("long_short_ratio", [{"timestamp": "5", "buyRatio": "0.6", "sellRatio": "0.4"}]) == [
        (5, {"long_short_buy_ratio": "0.6", "long_short_sell_ratio": "0.4"})]


@pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"), reason="needs POSTGRES_DSN")
def test_backfill_pages_back_and_merges_datasets_into_one_row():
    import asyncpg
    from grid.compute_history import build_market_history

    schema = "deriv_" + uuid.uuid4().hex[:8]
    dsn = os.environ["POSTGRES_DSN"]

    async def scenario():
        pool = await asyncpg.create_pool(dsn, server_settings={"search_path": schema}, min_size=1, max_size=2)
        await pool.execute(f"CREATE SCHEMA {schema}")
        await pool.execute("""
          CREATE TABLE derivatives_metrics(symbol text, ts timestamptz, open_interest numeric, funding_rate numeric,
            mark_price numeric, index_price numeric, basis numeric, extra jsonb NOT NULL DEFAULT '{}'::jsonb,
            PRIMARY KEY(symbol,ts));
          CREATE TABLE market_backfill_state(symbol text, timeframe text, status text NOT NULL DEFAULT 'queued',
            oldest_loaded_ts timestamptz, newest_loaded_ts timestamptz, next_end_ms bigint,
            attempts integer NOT NULL DEFAULT 0, last_error text, updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY(symbol,timeframe));
          CREATE TABLE instruments(symbol text PRIMARY KEY, status text, metadata jsonb);
          CREATE TABLE ohlcv_1m(symbol text, ts timestamptz, open numeric, high numeric, low numeric, close numeric,
            volume numeric, turnover numeric);
          CREATE TABLE candles_1m(symbol text, ts timestamptz, open numeric, high numeric, low numeric,
            buy_volume numeric, sell_volume numeric, trade_count integer, close numeric,
            delta numeric, poc_price numeric, quality_status text NOT NULL DEFAULT 'GOOD',
            quality_reasons jsonb NOT NULL DEFAULT '[]');
          CREATE TABLE archive_compaction_manifests(symbol text, archive_date date, status text,
            derived_candles bigint);
          INSERT INTO instruments VALUES ('BTCUSDT','Trading','{"launch_time":"0"}');""")
        try:
            await db.seed(pool, ["BTCUSDT"], datasets=("mark_price", "premium_index"))
            # Kline backfill workers share market_backfill_state; they claim only
            # numeric intervals and never take a derivatives dataset row.
            from grid import market_backfill as grid_klines
            from market_data import market_backfill as md_klines
            assert await grid_klines.claim_backfill(pool) is None
            assert await md_klines.claim_backfill(pool) is None
            pages = {"mark_price": [[["120000", "1", "1", "1", "101"]] * 1000, []],
                     "premium_index": [[["120000", "0", "0", "0", "0.001"]]]}
            calls = []

            async def fetch(base, dataset, symbol, end_ms):
                calls.append((dataset, end_ms))
                return pages[dataset].pop(0) if pages[dataset] else []

            while (state := await db.claim(pool)) is not None:
                await db.backfill(pool, "http://x", state, fetch=fetch, pause=0)
            row = await pool.fetchrow("SELECT mark_price, extra FROM derivatives_metrics")
            store = await build_market_history(pool, "BTCUSDT", 0, 200_000)
            states = await pool.fetch("SELECT timeframe, status FROM market_backfill_state ORDER BY 1")
            return calls, row, store, [tuple(s) for s in states]
        finally:
            await pool.execute(f"DROP SCHEMA {schema} CASCADE")
            await pool.close()

    calls, row, store, states = asyncio.run(scenario())
    assert ("mark_price", 119999) in calls
    assert str(row["mark_price"]) == "101" and '"premium_index": "0.001"' in row["extra"]
    # Grid hands this history to Math as math.backtest.market-history.v1: both
    # datasets land in one derivatives row for the same timestamp.
    assert store["derivatives"] == [{"open_time": 120000, "mark_price": "101", "premium_index": "0.001"}]
    assert states == [("mark_price", "done"), ("premium_index", "done")]
