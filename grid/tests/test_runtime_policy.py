import asyncio
import os
from datetime import datetime,timezone
import uuid
import asyncpg
import pytest
from grid.runtime_policy import DEFAULT,validate,allows,save,read

def test_night_and_daytime_windows():
    p={**DEFAULT,'enabled':True}
    assert allows(p,datetime(2026,12,22,18,tzinfo=timezone.utc))
    assert not allows(p,datetime(2026,12,22,5,tzinfo=timezone.utc))
    p.update(start='09:00',stop='17:00')
    assert allows(p,datetime(2026,12,22,12,tzinfo=timezone.utc))
    assert not allows(p,datetime(2026,12,22,18,tzinfo=timezone.utc))
    p['stop']=p['start'];assert not allows(p)

def test_closed_window_never_dispatches_even_without_a_database():
    from grid.ml_dispatcher import MLDispatcher
    async def nodes():return {}
    async def policy():return {'policy':{**DEFAULT,'enabled':True,'start':'00:00','stop':'00:00'}}
    assert asyncio.run(MLDispatcher(None,nodes,policy_provider=policy)(10))==[]

@pytest.mark.parametrize('change',[{'cpu_limit':True},{'ram_limit':100},{'start':'25:00'},{'timezone':'not/a-zone'},{'enabled':1},{'stop':'5:00'}])
def test_policy_validation(change):
    with pytest.raises(ValueError):validate({**DEFAULT,**change})

@pytest.mark.skipif(not os.environ.get('POSTGRES_DSN'),reason='isolated PostgreSQL required')
def test_policy_compare_and_swap_survives_reconnect():
    async def scenario():
        schema='policy_review_'+uuid.uuid4().hex
        admin=await asyncpg.connect(os.environ['POSTGRES_DSN']);await admin.execute(f'CREATE SCHEMA {schema}')
        pool=None
        try:
            pool=await asyncpg.create_pool(os.environ['POSTGRES_DSN'],min_size=1,max_size=2,server_settings={'search_path':schema})
            await pool.execute('CREATE TABLE replicated_control_state(state_key text PRIMARY KEY,value jsonb,version bigint NOT NULL DEFAULT 1,updated_by text,updated_at timestamptz DEFAULT now())')
            assert (await read(pool))['version']==0
            assert (await save(pool,DEFAULT,0,'test'))['version']==1
            with pytest.raises(RuntimeError):await save(pool,DEFAULT,0,'stale')
            results=await asyncio.gather(save(pool,{**DEFAULT,'enabled':True},1,'a'),save(pool,DEFAULT,1,'b'),return_exceptions=True)
            assert sum(isinstance(r,dict) for r in results)==1
            await pool.close();pool=None
            connection=await asyncpg.connect(os.environ['POSTGRES_DSN'],server_settings={'search_path':schema})
            try:assert (await read(connection))['version']==2
            finally:await connection.close()
        finally:
            if pool:await pool.close()
            await admin.execute(f'DROP SCHEMA {schema} CASCADE');await admin.close()
    asyncio.run(scenario())
