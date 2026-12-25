"""A process start must not queue an ACCESS EXCLUSIVE lock on hot tables whose
columns already exist: every later reader and writer would wait behind it."""
import asyncio
import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"), reason="needs POSTGRES_DSN")


def _ensure_functions():
    from grid import footprint_compaction, history_analysis, instrument_lifecycle
    return [("volume_profile_1d", footprint_compaction.ensure_schema),
            ("history_analysis_state", history_analysis.ensure_schema),
            ("instruments", instrument_lifecycle.ensure_instrument_schema)]


@pytest.mark.parametrize("index", range(3))
def test_schema_check_at_start_does_not_queue_behind_an_open_transaction(index):
    import asyncpg
    table, ensure = _ensure_functions()[index]
    dsn = os.environ["POSTGRES_DSN"]
    schema = "ddl_" + uuid.uuid4().hex[:10]

    async def scenario():
        admin = await asyncpg.connect(dsn)
        await admin.execute(f'CREATE SCHEMA "{schema}"')

        async def setup(conn):
            await conn.execute(f'SET search_path TO "{schema}"')
        # A start that would wait for the lock fails here instead of hanging.
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2, setup=setup,
                                         server_settings={"lock_timeout": "1s"})
        holder = await asyncpg.connect(dsn)
        try:
            await ensure(pool)  # first start creates everything
            await holder.execute(f'SET search_path TO "{schema}"')
            async with holder.transaction():
                # e.g. a whole-day footprint delete holding its volume_profile_1d row
                await holder.execute(f"LOCK TABLE {table} IN ROW SHARE MODE")
                await ensure(pool)  # a restart while that transaction runs
        finally:
            await holder.close()
            await pool.close()
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await admin.close()
    asyncio.run(scenario())


def test_add_missing_columns_still_adds_a_missing_column():
    import asyncpg
    from grid.db import add_missing_columns
    dsn = os.environ["POSTGRES_DSN"]
    schema = "ddl_" + uuid.uuid4().hex[:10]

    async def scenario():
        con = await asyncpg.connect(dsn)
        try:
            await con.execute(f'CREATE SCHEMA "{schema}"; SET search_path TO "{schema}"; CREATE TABLE t(a int)')
            await add_missing_columns(con, ["ALTER TABLE t ADD COLUMN IF NOT EXISTS b integer NOT NULL DEFAULT 7"])
            await add_missing_columns(con, ["ALTER TABLE t ADD COLUMN IF NOT EXISTS b integer NOT NULL DEFAULT 7"])
            return await con.fetch("SELECT attname FROM pg_attribute WHERE attrelid='t'::regclass AND attnum>0")
        finally:
            await con.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await con.close()
    assert [r["attname"] for r in asyncio.run(scenario())] == ["a", "b"]
    with pytest.raises(ValueError):
        asyncio.run(add_missing_columns(None, ["CREATE INDEX x ON t(a)"]))
