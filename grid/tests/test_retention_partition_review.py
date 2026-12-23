import asyncio
import os
import uuid
import asyncpg
import pytest
from grid.retention_v2 import cleanup_dataset_safe


@pytest.mark.skipif(not os.environ.get('POSTGRES_DSN'), reason='isolated PostgreSQL required')
def test_retention_keeps_held_partition_when_ctids_overlap():
    async def scenario():
        schema='retention_review_'+uuid.uuid4().hex
        admin=await asyncpg.connect(os.environ['POSTGRES_DSN'])
        await admin.execute(f'CREATE SCHEMA {schema}')
        pool=None
        try:
            pool=await asyncpg.create_pool(os.environ['POSTGRES_DSN'],min_size=1,max_size=2,
                                          server_settings={'search_path':schema})
            await pool.execute('''
                CREATE TABLE candles_1m(symbol text, ts timestamptz) PARTITION BY LIST(symbol);
                CREATE TABLE candles_a PARTITION OF candles_1m FOR VALUES IN ('A');
                CREATE TABLE candles_b PARTITION OF candles_1m FOR VALUES IN ('B');
                CREATE TABLE retention_consumers(dataset text, consumer text, required bool, active bool);
                CREATE TABLE consumer_watermarks(dataset text, consumer text, symbol text, consumed_through timestamptz);
                CREATE TABLE retention_holds(dataset text, symbol text, expires_at timestamptz, from_ts timestamptz, through_ts timestamptz);
                INSERT INTO candles_1m VALUES ('A',now()-interval '30 days'),('B',now()-interval '30 days');
                INSERT INTO retention_consumers VALUES ('candles_1m','reader',true,true);
                INSERT INTO consumer_watermarks VALUES ('candles_1m','reader','A',now()),('candles_1m','reader','B',now());
                INSERT INTO retention_holds VALUES ('candles_1m','B',NULL,NULL,NULL);
            ''')
            assert await cleanup_dataset_safe(pool,'candles_1m',7,batch_size=1)==1
            assert await pool.fetchval('SELECT symbol FROM candles_1m')=='B'
        finally:
            if pool:await pool.close()
            await admin.execute(f'DROP SCHEMA {schema} CASCADE')
            await admin.close()
    asyncio.run(scenario())
