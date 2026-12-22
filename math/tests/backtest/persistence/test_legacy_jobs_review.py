"""Receipt counts and copied payloads must come from the same source snapshot."""
import os,uuid
import pytest
from math_backtest.persistence.legacy_jobs import migrate_legacy_jobs
from .test_legacy_jobs_migration import Con

def test_source_snapshot_is_selected_before_any_read_or_write():
    con=Con(legacy={'a':{'state':'READY'}})
    migrate_legacy_jobs(con)
    assert con.sql[0]=='SET TRANSACTION ISOLATION LEVEL REPEATABLE READ'

@pytest.mark.skipif(not os.environ.get('MATH_BACKTEST_TEST_POSTGRES_DSN'),reason='Disposable PG DSN not supplied')
def test_concurrent_source_append_cannot_change_count_copy_snapshot():
    import psycopg
    from psycopg.conninfo import make_conninfo
    dsn=os.environ['MATH_BACKTEST_TEST_POSTGRES_DSN'];schema='mbt_review_'+uuid.uuid4().hex[:12]
    admin=psycopg.connect(dsn,autocommit=True)
    admin.execute(f'CREATE SCHEMA {schema}')
    scoped=make_conninfo(dsn,options=f'-c search_path={schema}')
    try:
        admin.execute(f'CREATE TABLE {schema}.strattester_jobs(id TEXT PRIMARY KEY,payload JSONB NOT NULL)')
        admin.execute(f'''INSERT INTO {schema}.strattester_jobs VALUES ('a','{{"value":1}}'::jsonb)''')
        con=psycopg.connect(scoped)
        class Cursor:
            def __init__(self):self.cur=con.cursor()
            def __enter__(self):return self
            def __exit__(self,*args):self.cur.close()
            def execute(self,sql):
                if sql.startswith('INSERT INTO math_backtest_jobs'):
                    admin.execute(f'''INSERT INTO {schema}.strattester_jobs VALUES ('b','{{"value":2}}'::jsonb)''')
                return self.cur.execute(sql)
            def __getattr__(self,key):return getattr(self.cur,key)
        class Connection:
            def cursor(self):return Cursor()
            def commit(self):return con.commit()
            def rollback(self):return con.rollback()
        try:
            receipt=migrate_legacy_jobs(Connection())
            assert (receipt['legacy_rows'],receipt['copied'],receipt['already_present'])==(1,1,0)
            assert admin.execute(f'SELECT id FROM {schema}.math_backtest_jobs ORDER BY id').fetchall()==[('a',)]
            assert admin.execute(f'SELECT id FROM {schema}.strattester_jobs ORDER BY id').fetchall()==[('a',),('b',)]
        finally:con.close()
    finally:
        admin.execute(f'DROP SCHEMA {schema} CASCADE');admin.close()
