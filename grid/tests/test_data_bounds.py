"""Bounds of derived and paper tables (docs/SYSTEM-CONSISTENCY-AUDIT.md D-2, G-3)."""
import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(days=4000)


@pytest.fixture
def pg():
    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        pytest.skip("POSTGRES_DSN required")
    import asyncpg
    from grid.db import Database
    from grid.migrations import apply_migrations
    from grid.runtime_gate import ensure_runtime_gate, set_runtime_state
    schema = "bounds_" + uuid.uuid4().hex[:10]
    loop = asyncio.new_event_loop()

    async def setup():
        admin = await asyncpg.connect(dsn)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        await admin.close()

        async def search_path(conn):
            await conn.execute(f'SET search_path TO "{schema}"')
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3, setup=search_path)
        db = Database(); db.pool = pool
        await db.ensure_schema()
        await apply_migrations(pool)
        await ensure_runtime_gate(pool)
        await set_runtime_state(pool, "ACTIVE", "test")
        return pool
    pool = loop.run_until_complete(setup())
    yield loop, pool

    async def teardown():
        await pool.close()
        admin = await asyncpg.connect(dsn)
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()
    loop.run_until_complete(teardown())
    loop.close()


async def _gate_open(_):
    return True


async def _gate_closed(_):
    return False


def test_positions_of_is_an_index_only_scan_on_the_symbol_index(pg):
    """G-3: the matcher's 2-second query has an index that starts with symbol."""
    from grid import paper_trading
    loop, pool = pg

    async def scenario():
        await pool.execute("""INSERT INTO paper_orders(id,account,client_id,symbol,side,type,qty,status,placed_ms)
          SELECT i,'default','client-'||i,'S'||(i%50)||'USDT','buy','market',1,'FILLED',i
          FROM generate_series(1,5000) i""")
        await pool.execute("""INSERT INTO paper_fills(order_id,account,symbol,side,qty,price,fee,liquidity,role,
          exchange_ts_ms,basis) SELECT id,account,symbol,'buy',1,100,0,'taker','entry',placed_ms,'trade'
          FROM paper_orders""")
        await pool.execute("ANALYZE paper_fills")
        sql = "SELECT account,sum(CASE side WHEN 'buy' THEN qty ELSE -qty END) AS q FROM paper_fills WHERE symbol=$1 GROUP BY account"
        source = open(paper_trading.__file__, encoding="utf-8").read()
        assert "FROM paper_fills WHERE symbol=$1 GROUP BY account" in source
        async with pool.acquire() as con:
            plan = "\n".join(r[0] for r in await con.fetch("EXPLAIN " + sql, "S7USDT"))
        positions = await paper_trading.positions_of(pool, "S7USDT")
        return plan, positions
    plan, positions = loop.run_until_complete(scenario())
    assert "paper_fills_symbol_idx" in plan and "Seq Scan" not in plan, plan
    assert positions == {"default": 100}


def test_terminal_paper_orders_retention_keeps_fills_parents_and_recent(pg):
    from grid import paper_trading
    loop, pool = pg
    old_ts = NOW - timedelta(days=800)

    async def order(oid, status, updated, parent=None):
        await pool.execute("""INSERT INTO paper_orders(id,account,client_id,symbol,side,type,qty,status,placed_ms,
          parent_id,updated_at) VALUES($1,'default',$2,'XUSDT','buy','market',1,$3,1,$4,$5)""",
                           oid, f"client-{oid:04d}", status, parent, updated)

    async def scenario():
        await order(1, "CANCELLED", old_ts)               # old, never filled -> deleted
        await order(2, "FILLED", old_ts)                  # has a fill -> kept
        await pool.execute("""INSERT INTO paper_fills(order_id,account,symbol,side,qty,price,fee,liquidity,role,
          exchange_ts_ms,basis) VALUES(2,'default','XUSDT','buy',1,1,0,'taker','entry',1,'trade')""")
        await order(3, "CANCELLED", old_ts)               # parent of a kept order -> kept
        await order(4, "WORKING", NOW, parent=3)
        await order(5, "CANCELLED", NOW)                  # recent -> kept
        await pool.execute("""INSERT INTO paper_audit(account,order_id,action,client_id,actor)
          VALUES('default',1,'place','client-0001','terminal')""")
        paused = await paper_trading.prune_terminal_orders(pool, 730, gate=_gate_closed)
        done = await paper_trading.prune_terminal_orders(pool, 730, gate=_gate_open)
        ids = [r["id"] for r in await pool.fetch("SELECT id FROM paper_orders ORDER BY id")]
        audit = await pool.fetchval("SELECT count(*) FROM paper_audit")
        # The deleted order's client_id is still guarded by its audit row.
        with pytest.raises(paper_trading.Rejected) as e:
            await paper_trading.place_order(pool, "default", {
                "client_id": "client-0001", "symbol": "XUSDT", "side": "buy", "type": "market", "qty": "1"})
        return paused, done, ids, audit, e.value
    paused, done, ids, audit, refused = loop.run_until_complete(scenario())
    assert paused == 0 and done == 1 and ids == [2, 3, 4, 5] and audit == 1
    assert str(refused) == "CLIENT_ID_REUSED" or getattr(refused, "code", None) == "CLIENT_ID_REUSED"


def test_derived_tables_retention_follows_the_history_analysis_watermark(pg):
    """D-2: market_features_1m, level_events, poc_lifecycle via retention_v2."""
    from grid.retention import RETENTION_DEFAULTS, cleanup_dataset
    from grid.retention_v2 import DERIVED_CONSUMER, DERIVED_DATASETS, register_consumer
    from grid.control_state import set_consumer_watermarks
    loop, pool = pg

    async def scenario():
        for ts in (OLD, NOW - timedelta(days=1)):
            await pool.execute("""INSERT INTO market_features_1m(symbol,ts,eligible,quality_status,features,capabilities)
              VALUES('DUSDT',$1,true,'GOOD','{}','{}')""", ts)
            await pool.execute("""INSERT INTO poc_lifecycle(symbol,source_ts,poc_price,status)
              VALUES('DUSDT',$1,1,'ACCEPTED')""", ts)
        await pool.execute("""INSERT INTO poc_lifecycle(symbol,source_ts,poc_price,status)
          VALUES('DUSDT',$1,1,'NAKED')""", OLD - timedelta(minutes=1))   # open: kept
        for i, kind in enumerate(("HIGH", "LOW")):
            await pool.execute("""INSERT INTO level_events(id,symbol,timeframe,level_kind,source_ts,level_price,
              event_ts,event_type) VALUES($1,'DUSDT','1H',$2,$3,1,$3,'touch')""", i + 1, kind, OLD)
        await pool.execute("""INSERT INTO ml_event_samples(symbol,event_id,sample_type,feature_ts,event_ts,
          features,quality_status) VALUES('DUSDT',1,'x',$1,$1,'{}','GOOD')""", OLD)   # event 1 referenced: kept
        before = {ds: await cleanup_dataset(pool, ds, 3650, gate=_gate_open) for ds in DERIVED_DATASETS}
        for ds in DERIVED_DATASETS:
            await register_consumer(pool, ds, DERIVED_CONSUMER, required=True, active=True)
        await set_consumer_watermarks(pool, [(ds, DERIVED_CONSUMER, "DUSDT", NOW, True) for ds in DERIVED_DATASETS])
        paused = {ds: await cleanup_dataset(pool, ds, 3650, gate=_gate_closed) for ds in DERIVED_DATASETS}
        after = {ds: await cleanup_dataset(pool, ds, 3650, gate=_gate_open) for ds in DERIVED_DATASETS}
        left = {t: await pool.fetchval(f"SELECT count(*) FROM {t}") for t in DERIVED_DATASETS}
        return before, paused, after, left
    before, paused, after, left = loop.run_until_complete(scenario())
    assert all(RETENTION_DEFAULTS[ds] >= RETENTION_DEFAULTS["candles_1m"] for ds in DERIVED_DATASETS)
    assert before == {ds: 0 for ds in DERIVED_DATASETS}      # no consumer registered: blocked
    assert paused == {ds: 0 for ds in DERIVED_DATASETS}
    assert after == {"market_features_1m": 1, "level_events": 1, "poc_lifecycle": 1}
    assert left == {"market_features_1m": 1, "level_events": 1, "poc_lifecycle": 2}


def test_historical_levels_are_bounded_by_count_keeping_active_ones(pg):
    from grid.retention_v2 import bound_historical_levels
    loop, pool = pg

    async def scenario():
        await pool.execute("""INSERT INTO historical_levels(symbol,timeframe,level_kind,source_ts,price,active)
          SELECT 'LUSDT','1H','HIGH',$1::timestamptz + make_interval(hours => i),1,i%10=0
          FROM generate_series(0,99) i""", OLD)
        paused = await bound_historical_levels(pool, 20, gate=_gate_closed)
        n = await bound_historical_levels(pool, 20, batch_size=7, gate=_gate_open)
        rows = await pool.fetch("SELECT source_ts,active FROM historical_levels ORDER BY source_ts")
        return paused, n, rows
    paused, n, rows = loop.run_until_complete(scenario())
    inactive = [r["source_ts"] for r in rows if not r["active"]]
    assert paused == 0 and n == 90 - 20
    assert sum(r["active"] for r in rows) == 10 and len(inactive) == 20
    assert inactive == [OLD + timedelta(hours=i) for i in range(100) if i % 10][-20:]
