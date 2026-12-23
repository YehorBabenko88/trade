"""A returned attempt must never identify the next worker's claim."""
import asyncio
import os
from datetime import date

import pytest

from grid.archive_job_queue import (claim_archive_job, release_archive_job,
                                    finish_archive_job, fail_archive_job,
                                    heartbeat_archive_job)
from grid.migrations import MIGRATIONS


@pytest.mark.parametrize('operation', ['finish', 'fail', 'heartbeat', 'release'])
def test_returned_claim_cannot_touch_reclaimed_job(operation):
    dsn=os.environ.get('POSTGRES_DSN')
    if not dsn:pytest.skip('POSTGRES_DSN required')
    import asyncpg
    async def run():
        async def init(con):
            await con.execute('''CREATE TEMP TABLE trade_archive_backfill(
              symbol text,archive_date date,status text,attempts integer DEFAULT 0,
              last_error text,updated_at timestamptz DEFAULT now(),PRIMARY KEY(symbol,archive_date))''')
            for version,_,statements in MIGRATIONS:
                if version==55:
                    for sql in statements:await con.execute(sql)
        pool=await asyncpg.create_pool(dsn,min_size=1,max_size=1,init=init)
        try:
            await pool.execute("INSERT INTO trade_archive_backfill(symbol,archive_date,status) VALUES('BTCUSDT',$1,'queued')",date(2024,1,1))
            old=await claim_archive_job(pool)
            await release_archive_job(pool,old,'provider temporarily refused')
            new=await claim_archive_job(pool)
            assert old['attempts']==new['attempts']==1  # retry budget is not the lease identity
            await pool.execute("UPDATE trade_archive_backfill SET updated_at='2000-01-01'::timestamptz")
            before=dict(await pool.fetchrow('SELECT * FROM trade_archive_backfill'))
            if operation=='finish':await finish_archive_job(pool,old,'done')
            elif operation=='fail':await fail_archive_job(pool,old,'stale error')
            elif operation=='heartbeat':await heartbeat_archive_job(pool,old)
            else:await release_archive_job(pool,old,'stale release')
            assert dict(await pool.fetchrow('SELECT * FROM trade_archive_backfill'))==before
            assert await finish_archive_job(pool,new,'done')
        finally:await pool.close()
    asyncio.run(run())
