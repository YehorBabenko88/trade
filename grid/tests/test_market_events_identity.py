"""A large event payload must be storable once, and a replay must stay a no-op."""
import asyncio
import json
import os
import uuid

import asyncpg
import pytest

from grid.migrations import MIGRATIONS

DSN = os.environ.get("POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="POSTGRES_DSN not set")

OLD_TABLE = """CREATE TABLE market_events(id bigserial PRIMARY KEY, symbol text NOT NULL,
  event_ts timestamptz NOT NULL, event_type text NOT NULL, source text NOT NULL DEFAULT 'bybit',
  payload jsonb NOT NULL, ingest_ts timestamptz NOT NULL DEFAULT now(),
  UNIQUE(symbol,event_ts,event_type,payload));
CREATE INDEX market_events_payload_gin_idx ON market_events USING gin(payload)"""
INSERT = """INSERT INTO market_events(symbol,event_ts,event_type,payload)
  VALUES('BTCUSDT','2026-01-01','public_trade_batch',$1::jsonb) ON CONFLICT DO NOTHING"""


def test_migrated_table_takes_large_batches_and_dedupes_replays():
    async def scenario():
        schema = "me_" + uuid.uuid4().hex[:8]
        con = await asyncpg.connect(DSN)
        try:
            await con.execute(f"CREATE SCHEMA {schema}; SET search_path={schema}")
            await con.execute(OLD_TABLE)
            batch = json.dumps({"trades": [{"p": "1.47300000000000008704148513061227", "v": str(i) * 20,
                                             "i": uuid.uuid4().hex} for i in range(100)]})
            with pytest.raises(asyncpg.ProgramLimitExceededError):
                await con.execute(INSERT, batch)
            for sql in next(sqls for version, _, sqls in MIGRATIONS if version == 53):
                await con.execute(sql)
            assert await con.execute(INSERT, batch) == "INSERT 0 1"
            assert await con.execute(INSERT, batch) == "INSERT 0 0"
            indexes = {r["indexname"] for r in await con.fetch(
                "SELECT indexname FROM pg_indexes WHERE schemaname=$1", schema)}
            assert "market_events_payload_gin_idx" not in indexes
            assert "market_events_identity_idx" in indexes
        finally:
            await con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            await con.close()
    asyncio.run(scenario())


def test_floats_are_stored_as_their_shortest_round_trip_decimal():
    from decimal import Decimal
    from grid.exact_numeric import exact, exact_row
    assert exact(1.473) == Decimal("1.473") and exact(0.1 + 0.2) == Decimal("0.30000000000000004")
    assert float(exact(0.1 + 0.2)) == 0.1 + 0.2
    assert exact_row(("BTCUSDT", 3, Decimal("2.5"), 1.5)) == ("BTCUSDT", 3, Decimal("2.5"), Decimal("1.5"))
