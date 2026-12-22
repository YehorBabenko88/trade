"""Renamed backtest state tables and the read-only copy of legacy ``strattester_*`` state rows.

``strattester_{nodes,brain_lease,membership,learning_events,learning_log}`` are
``math_backtest_{...}`` in Math (owner decision). Unit tests use a fake
connection that interprets the copier's SQL over in-memory tables and records
every statement. ``test_postgres_*`` run only with ``MATH_BACKTEST_TEST_POSTGRES_DSN``
(throwaway schema per test, only that schema is dropped).
"""
import inspect
import os
import re
import uuid

import pytest

import math_backtest.persistence.postgres_state_store as pg_module
from math_backtest.persistence.legacy_jobs import (LEGACY_STATE_TABLES, STATE_RECEIPT_SCHEMA,
                                                   migrate_legacy_state)

RENAMED = ('nodes', 'brain_lease', 'membership', 'learning_events', 'learning_log')
TARGET_DEFAULTS = {
    'math_backtest_nodes': {'meta': {}, 'generation': 0},
    'math_backtest_learning_events': {'meta': {}, 'status': 'APPLIED', 'claimed_at': None},
}
UNIQUE = {  # extra unique keys in the target (ON CONFLICT DO NOTHING honours all of them)
    'math_backtest_learning_events': (('decision_id', 'horizon'),),
    'math_backtest_learning_log': (('event_id',), ('decision_id', 'horizon')),
}


class Cursor:
    def __init__(self, con):
        self.con = con; self.rowcount = 0; self.result = []

    def __enter__(self): return self

    def __exit__(self, *a): pass

    def fetchone(self): return self.result[0]

    def fetchall(self): return list(self.result)

    def execute(self, sql, args=None):
        con = self.con
        con.sql.append(sql)
        flat = ' '.join(sql.split())
        if flat.startswith(('SET TRANSACTION', 'CREATE TABLE', 'ALTER TABLE')):
            return
        if flat.startswith('INSERT INTO math_backtest_brain_lease(singleton,holder,epoch,expires_at) VALUES'):
            con.tables.setdefault('math_backtest_brain_lease', {}).setdefault(
                True, {'singleton': True, 'holder': '', 'epoch': 0, 'expires_at': 0}); return
        if flat.startswith('INSERT INTO math_backtest_membership(singleton,generation,members) VALUES'):
            con.tables.setdefault('math_backtest_membership', {}).setdefault(
                True, {'singleton': True, 'generation': 0, 'members': []}); return
        m = re.match(r"SELECT to_regclass\('(\w+)'\) IS NOT NULL", flat)
        if m:
            self.result = [(m.group(1) in con.tables,)]; return
        if flat.startswith('SELECT attname FROM pg_attribute'):
            self.result = [(c,) for c in con.columns[args[0]]]; return
        m = re.match(r'SELECT count\(\*\) FROM (\w+)$', flat)
        if m:
            self.result = [(len(con.tables[m.group(1)]),)]; return
        m = re.match(r'INSERT INTO (\w+)\(([\w,]+)\) SELECT (.+?) FROM (\w+) ORDER BY (\w+) (.*)$', flat)
        if m:
            target, cols, select, legacy, key, tail = (m.group(1), m.group(2).split(','), m.group(3),
                                                        m.group(4), m.group(5), m.group(6))
            consts = {c: CONST[e] for e, c in re.findall(r"('[^']*'(?:::jsonb)?|\d+) AS (\w+)", select)}
            rows = con.tables.setdefault(target, {})
            self.rowcount = 0
            for k in sorted(con.tables[legacy], key=str):
                src = {**con.tables[legacy][k], **consts}
                new = {**TARGET_DEFAULTS.get(target, {}), **{c: src[c] for c in cols}}
                if k in rows:
                    if 'DO UPDATE' in tail:
                        cur = rows[k]
                        untouched = (cur['holder'] == '' and cur['epoch'] == 0) if 'brain_lease' in target \
                            else cur['generation'] == 0
                        raw = con.tables[legacy][k]
                        if 'IS NOT DISTINCT FROM (SELECT' in tail and consts \
                                and all(cur[c] == raw[c] for c in cols if c != key) \
                                and any(cur[c] != consts[c] for c in consts):
                            untouched = True  # earlier raw legacy copy: repair to the reset values
                        if untouched:
                            rows[k] = {**cur, **{c: src[c] for c in cols}}; self.rowcount += 1
                    continue
                if any(all(r[u] == new[u] for u in uniq) for uniq in UNIQUE.get(target, ()) for r in rows.values()):
                    continue
                rows[k] = new; self.rowcount += 1
            return
        if flat.startswith("SELECT quote_ident(n.nspname)"):
            name = args[0]
            self.result = [(name+'_sequence_seq', 1, 1, 2**63-1, 1, False)]
            return
        if flat.startswith('SELECT last_value,is_called FROM '):
            name = flat.split()[-1]
            self.result = [con.sequences.get(name, (1, False))]
            return
        if flat.startswith('SELECT GREATEST('):
            self.result = [(max([0, *con.tables['strattester_learning_log'], *con.tables['math_backtest_learning_log']]),)]
            return
        if flat.startswith('ALTER SEQUENCE '):
            name, nxt = flat.split()[2], int(flat.split()[-1])
            con.sequences[name] = (nxt, False); con.sequence = nxt
            return
        m = re.match(r'SELECT l\.(\w+) FROM (\w+) l LEFT JOIN (\w+) m ON m\.\w+=l\.\w+ WHERE m\.\w+ IS NULL ORDER BY', flat)
        if m:
            key, legacy, target = m.groups()
            self.result = [(k,) for k in sorted(con.tables[legacy], key=str) if k not in con.tables.get(target,{})]
            return
        m = re.match(r'SELECT l\.(\w+),m\.\w+ FROM (\w+) l JOIN (\w+) m ON .* WHERE m\.\w+<>l\.\w+ ORDER BY', flat)
        if m:
            key, legacy, target = m.groups()
            self.result = [(a,b) for a,l in con.tables[legacy].items()
                           for b,r in con.tables.get(target,{}).items() if a!=b
                           and any(all(l[u]==r[u] for u in uniq) for uniq in UNIQUE.get(target,()))]
            self.result.sort()
            return
        m = re.match(r'SELECT l\.(\w+) FROM (\w+) l JOIN (\w+) m ON m\.\w+=l\.\w+ WHERE (.*) ORDER BY', flat)
        if m:
            key, legacy, target = m.group(1), m.group(2), m.group(3)
            pairs = re.findall(r"m\.(\w+) IS DISTINCT FROM (l\.\w+|'[^']*'(?:::jsonb)?|\d+)", m.group(4))
            want = lambda k, c, e: con.tables[legacy][k][c] if e.startswith('l.') else CONST[e]
            self.result = [(k,) for k in sorted(con.tables[legacy], key=str) if k in con.tables.get(target, {})
                           and any(con.tables[target][k][c] != want(k, c, e) for c, e in pairs)]
            return
        raise AssertionError(f'unexpected SQL: {flat}')


CONST = {"''": '', '0': 0, "'[]'::jsonb": []}


class Con:
    def __init__(self, tables=None, columns=None):
        self.tables = tables or {}; self.columns = columns or {}; self.sql = []
        self.commits = 0; self.rollbacks = 0; self.sequence = None; self.sequences = {}

    def cursor(self): return Cursor(self)

    def commit(self): self.commits += 1

    def rollback(self): self.rollbacks += 1


FULL_COLUMNS = {legacy: list(cols) for legacy, _t, _k, cols, _r, _s in LEGACY_STATE_TABLES}


def legacy_tables():
    return {
        'strattester_nodes': {'n1': {'node_id': 'n1', 'last_seen': 5.0, 'meta': {'a': 1}, 'generation': 3},
                              'n2': {'node_id': 'n2', 'last_seen': 6.0, 'meta': {}, 'generation': 1}},
        'strattester_brain_lease': {True: {'singleton': True, 'holder': 'n1', 'epoch': 7, 'expires_at': 9.0}},
        'strattester_membership': {True: {'singleton': True, 'generation': 4, 'members': ['n1', 'n2']}},
        'strattester_learning_events': {'e1': {'event_id': 'e1', 'decision_id': 'd1', 'horizon': '1h',
                                               'applied_at': 1.0, 'meta': {}, 'status': 'APPLIED', 'claimed_at': None}},
        'strattester_learning_log': {1: {'sequence': 1, 'event_id': 'e1', 'decision_id': 'd1', 'horizon': '1h',
                                         'payload': {'x': 1}, 'payload_hash': 'h1', 'created_at': 1.0},
                                     2: {'sequence': 2, 'event_id': 'e2', 'decision_id': 'd2', 'horizon': '1h',
                                         'payload': {'x': 2}, 'payload_hash': 'h2', 'created_at': 2.0}},
    }


def snapshot(tables, prefix):
    import copy
    return copy.deepcopy({k: v for k, v in tables.items() if k.startswith(prefix)})


def writes_legacy(sql):
    return re.search(r'\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM|DROP|TRUNCATE|ALTER\s+TABLE|CREATE\s+TABLE(\s+IF\s+NOT\s+EXISTS)?)'
                     r'\s+(TABLE\s+)?(IF\s+EXISTS\s+)?strattester_\w+', sql, re.I) is not None


def by_table(receipt):
    return {t['legacy_table']: t for t in receipt['tables']}


def test_store_uses_only_math_backtest_state_tables():
    source = inspect.getsource(pg_module)
    for name in RENAMED:
        assert not re.search(rf'\bstrattester_{name}\b', source), name
        assert re.search(rf'CREATE TABLE IF NOT EXISTS math_backtest_{name}\(', source), name
    # SQL never names a legacy table (docstrings of the migrate_* methods may).
    assert not re.search(r'(FROM|INTO|UPDATE|EXISTS|TABLE|JOIN)\s+strattester_', source)


def test_no_legacy_tables_is_a_noop_receipt():
    con = Con()
    receipt = migrate_legacy_state(con)
    assert receipt['schema'] == STATE_RECEIPT_SCHEMA and con.commits == 1
    assert [t['legacy_table'] for t in receipt['tables']] == [f'strattester_{n}' for n in RENAMED]
    assert all(t['legacy_present'] is False and t['copied'] == 0 for t in receipt['tables'])
    assert con.sql[0] == 'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ'
    assert not any(k.startswith('strattester_') for k in con.tables)


def test_copy_is_read_only_idempotent_and_reports_conflicts():
    tables = legacy_tables()
    # The Math side already advanced node n2 and the brain lease; it must win.
    tables['math_backtest_nodes'] = {'n2': {'node_id': 'n2', 'last_seen': 60.0, 'meta': {}, 'generation': 9}}
    tables['math_backtest_brain_lease'] = {True: {'singleton': True, 'holder': 'm1', 'epoch': 11, 'expires_at': 99.0}}
    con = Con(tables, FULL_COLUMNS)
    legacy_before = snapshot(tables, 'strattester_')
    first = by_table(migrate_legacy_state(con))
    assert (first['strattester_nodes']['copied'], first['strattester_nodes']['already_present']) == (1, 1)
    assert first['strattester_nodes']['conflicting_keys'] == ['n2']
    assert con.tables['math_backtest_nodes']['n2']['generation'] == 9
    # identity, meta and generation are kept; legacy liveness is not (alive only after a Math heartbeat)
    assert con.tables['math_backtest_nodes']['n1'] == {**tables['strattester_nodes']['n1'], 'last_seen': 0}
    assert first['strattester_brain_lease']['copied'] == 0
    assert first['strattester_brain_lease']['conflicting_keys'] == [True]
    assert con.tables['math_backtest_brain_lease'][True]['epoch'] == 11
    # membership target was only the seeded default row: legacy state is taken over
    assert first['strattester_membership']['copied'] == 1
    # generation continues; the legacy roster is not a Math roster (no leadership by name)
    assert con.tables['math_backtest_membership'][True] == {'singleton': True, 'generation': 4, 'members': []}
    assert first['strattester_learning_log']['copied'] == 2 and con.sequence == 3
    assert first['strattester_learning_events']['copied'] == 1
    second = by_table(migrate_legacy_state(con))
    assert all(t['copied'] == 0 and t['already_present'] == t['legacy_rows'] for t in second.values())
    assert snapshot(con.tables, 'strattester_') == legacy_before
    assert not any(writes_legacy(sql) for sql in con.sql)
    assert con.commits == 2 and con.rollbacks == 0


def test_singleton_default_row_is_replaced_but_advanced_row_is_not():
    tables = {'strattester_brain_lease': legacy_tables()['strattester_brain_lease']}
    con = Con(tables, FULL_COLUMNS)
    receipt = by_table(migrate_legacy_state(con))
    assert receipt['strattester_brain_lease']['copied'] == 1
    # epoch continues (the next Math leader gets epoch 8 and fences the legacy holder);
    # the legacy holder and expiry are not leadership in Math
    assert con.tables['math_backtest_brain_lease'][True] == {'singleton': True, 'holder': '', 'epoch': 7,
                                                              'expires_at': 0}
    assert receipt['strattester_brain_lease']['conflicting_keys'] == []
    assert by_table(migrate_legacy_state(con))['strattester_brain_lease']['conflicting_keys'] == []


def test_raw_copied_legacy_singletons_are_repaired_but_math_rows_are_not():
    # An earlier migration version copied the legacy singletons verbatim.
    tables = {k: v for k, v in legacy_tables().items()
              if k in ('strattester_brain_lease', 'strattester_membership')}
    tables['strattester_membership'] = {True: {'singleton': True, 'generation': 4, 'members': ['n1', 'n2']}}
    con = Con(tables, FULL_COLUMNS)
    con.tables['math_backtest_brain_lease'] = {True: dict(tables['strattester_brain_lease'][True])}
    con.tables['math_backtest_membership'] = {True: dict(tables['strattester_membership'][True])}
    receipt = by_table(migrate_legacy_state(con))
    assert con.tables['math_backtest_membership'][True] == {'singleton': True, 'generation': 4, 'members': []}
    lease = con.tables['math_backtest_brain_lease'][True]
    assert (lease['holder'], lease['expires_at']) == ('', 0)
    assert receipt['strattester_membership']['copied'] == 1
    assert receipt['strattester_membership']['conflicting_keys'] == []
    assert receipt['strattester_brain_lease']['conflicting_keys'] == []
    again = by_table(migrate_legacy_state(con))
    assert again['strattester_membership']['copied'] == 0 and again['strattester_brain_lease']['copied'] == 0
    # A roster a Math node installed is never replaced.
    con.tables['math_backtest_membership'][True] = {'singleton': True, 'generation': 5, 'members': ['m1']}
    third = by_table(migrate_legacy_state(con))
    assert con.tables['math_backtest_membership'][True]['members'] == ['m1']
    assert third['strattester_membership']['conflicting_keys'] == [True]


def test_older_legacy_schema_copies_only_existing_columns():
    tables = {'strattester_nodes': {'n1': {'node_id': 'n1', 'last_seen': 5.0, 'meta': {'a': 1}}},
              'strattester_learning_events': {'e1': {'event_id': 'e1', 'decision_id': 'd1', 'horizon': '1h',
                                                     'applied_at': 1.0, 'meta': {}}}}
    columns = {'strattester_nodes': ['node_id', 'last_seen', 'meta'],
               'strattester_learning_events': ['event_id', 'decision_id', 'horizon', 'applied_at', 'meta']}
    con = Con(tables, columns)
    migrate_legacy_state(con)
    assert con.tables['math_backtest_nodes']['n1']['generation'] == 0
    assert con.tables['math_backtest_learning_events']['e1']['status'] == 'APPLIED'
    inserts = [s for s in con.sql if s.startswith('INSERT INTO math_backtest_nodes(')]
    assert inserts and 'generation' not in inserts[0]


def test_legacy_table_missing_required_column_rolls_back():
    con = Con({'strattester_learning_log': {}}, {'strattester_learning_log': ['sequence', 'event_id']})
    with pytest.raises(ValueError, match='LEGACY_COLUMNS_MISSING'):
        migrate_legacy_state(con)
    assert con.rollbacks == 1 and con.commits == 0


def test_unique_key_collision_in_log_is_not_overwritten():
    tables = legacy_tables()
    tables['math_backtest_learning_log'] = {
        5: {'sequence': 5, 'event_id': 'e2', 'decision_id': 'd2', 'horizon': '1h', 'payload': {'new': 1},
            'payload_hash': 'z', 'created_at': 9.0}}
    con = Con(tables, FULL_COLUMNS)
    receipt = by_table(migrate_legacy_state(con))['strattester_learning_log']
    assert (receipt['copied'], receipt['already_present']) == (1, 1)
    assert con.tables['math_backtest_learning_log'][5]['payload'] == {'new': 1}
    assert 2 not in con.tables['math_backtest_learning_log']
    assert receipt['missing_keys'] == [2]
    assert receipt['alternate_key_collisions'] == [{'legacy_key': 2, 'target_key': 5}]
    assert receipt['identity_complete'] is False


DSN = os.environ.get('MATH_BACKTEST_TEST_POSTGRES_DSN')


@pytest.mark.skipif(not DSN, reason='MATH_BACKTEST_TEST_POSTGRES_DSN not set')
def test_postgres_legacy_state_copy_is_read_only_and_idempotent():
    psycopg = pytest.importorskip('psycopg')
    from psycopg.conninfo import make_conninfo
    from math_backtest.persistence.postgres_state_store import PostgresStateStore
    schema = 'mbt_state_' + uuid.uuid4().hex[:12]
    admin = psycopg.connect(DSN, autocommit=True)
    admin.execute(f'CREATE SCHEMA {schema}')
    try:
        admin.execute(f'CREATE TABLE {schema}.strattester_nodes(node_id TEXT PRIMARY KEY,last_seen DOUBLE PRECISION NOT NULL,'
                      "meta JSONB NOT NULL DEFAULT '{}'::jsonb)")
        admin.execute(f"INSERT INTO {schema}.strattester_nodes VALUES ('n1',5,'{{}}'::jsonb)")
        admin.execute(f'CREATE TABLE {schema}.strattester_learning_log(sequence BIGSERIAL PRIMARY KEY,event_id TEXT NOT NULL UNIQUE,'
                      'decision_id TEXT NOT NULL,horizon TEXT NOT NULL,payload JSONB NOT NULL,payload_hash TEXT NOT NULL,'
                      'created_at DOUBLE PRECISION NOT NULL,UNIQUE(decision_id,horizon))')
        admin.execute(f"INSERT INTO {schema}.strattester_learning_log VALUES (7,'e1','d1','1h','{{}}'::jsonb,'h',1)")
        before = [admin.execute(f'SELECT * FROM {schema}.{t} ORDER BY 1').fetchall()
                  for t in ('strattester_nodes', 'strattester_learning_log')]
        store = PostgresStateStore.connect(make_conninfo(DSN, options=f'-c search_path={schema}'))
        try:
            first = by_table(store.migrate_legacy_state())
            assert first['strattester_nodes']['copied'] == 1 and first['strattester_learning_log']['copied'] == 1
            assert first['strattester_brain_lease']['legacy_present'] is False
            second = by_table(store.migrate_legacy_state())
            assert all(t['copied'] == 0 for t in second.values())
        finally:
            store.close()
        after = [admin.execute(f'SELECT * FROM {schema}.{t} ORDER BY 1').fetchall()
                 for t in ('strattester_nodes', 'strattester_learning_log')]
        assert after == before
        nxt = admin.execute(f"SELECT nextval(pg_get_serial_sequence('{schema}.math_backtest_learning_log','sequence'))").fetchone()[0]
        assert nxt == 8
        assert admin.execute(f'SELECT generation FROM {schema}.math_backtest_nodes').fetchall() == [(0,)]
    finally:
        admin.execute(f'DROP SCHEMA {schema} CASCADE')
        admin.close()


@pytest.mark.skipif(not DSN, reason='MATH_BACKTEST_TEST_POSTGRES_DSN not set')
def test_postgres_legacy_brain_lease_is_not_leadership_in_math():
    psycopg = pytest.importorskip('psycopg')
    from psycopg.conninfo import make_conninfo
    from math_backtest.persistence.postgres_state_store import PostgresStateStore
    schema = 'mbt_lease_' + uuid.uuid4().hex[:12]
    admin = psycopg.connect(DSN, autocommit=True)
    admin.execute(f'CREATE SCHEMA {schema}')
    try:
        admin.execute(f'CREATE TABLE {schema}.strattester_brain_lease(singleton BOOLEAN PRIMARY KEY,holder TEXT NOT NULL,'
                      'epoch BIGINT NOT NULL,expires_at DOUBLE PRECISION NOT NULL)')
        # an unexpired legacy leader (far-future expiry)
        admin.execute(f"INSERT INTO {schema}.strattester_brain_lease VALUES (TRUE,'pc1',7,9e12)")
        store = PostgresStateStore.connect(make_conninfo(DSN, options=f'-c search_path={schema}'))
        try:
            store.migrate_legacy_state()
            assert store.brain_lease() == {'holder': '', 'epoch': 7, 'expires_at': 0.0}
            assert not store.renew_brain_lease('pc1', 7)          # legacy holder has no authority
            lease = store.acquire_brain_lease('pc1')               # even when a node reuses the name
            assert lease['epoch'] == 8                             # epochs stay monotonic
            assert by_table(store.migrate_legacy_state())['strattester_brain_lease']['copied'] == 0
            assert store.brain_lease()['holder'] == 'pc1' and store.brain_lease()['epoch'] == 8
        finally:
            store.close()
    finally:
        admin.execute(f'DROP SCHEMA {schema} CASCADE')
        admin.close()



@pytest.mark.skipif(not DSN, reason='MATH_BACKTEST_TEST_POSTGRES_DSN not set')
def test_postgres_legacy_membership_cannot_grant_leadership():
    psycopg = pytest.importorskip('psycopg')
    from psycopg.conninfo import make_conninfo
    from math_backtest.persistence.postgres_state_store import PostgresStateStore
    schema = 'mbt_member_' + uuid.uuid4().hex[:12]
    admin = psycopg.connect(DSN, autocommit=True)
    admin.execute(f'CREATE SCHEMA {schema}')
    try:
        admin.execute(f'CREATE TABLE {schema}.strattester_membership(singleton BOOLEAN PRIMARY KEY,'
                      'generation BIGINT NOT NULL,members JSONB NOT NULL)')
        admin.execute(f"""INSERT INTO {schema}.strattester_membership VALUES (TRUE,4,'["n1","n2"]'::jsonb)""")
        store = PostgresStateStore.connect(make_conninfo(DSN, options=f'-c search_path={schema}'))
        try:
            store.migrate_legacy_state()
            assert store.membership() == {'generation': 4, 'members': ()}
            assert store.acquire_brain_lease('n1', membership_generation=4) is None
            assert not store.renew_brain_lease('n1', 1, membership_generation=4)
            roster = store.replace_membership(['m1'], expected_generation=4)
            assert roster == {'generation': 5, 'members': ('m1',)}
            assert store.acquire_brain_lease('m1', membership_generation=5)['holder'] == 'm1'
            assert by_table(store.migrate_legacy_state())['strattester_membership']['copied'] == 0
            assert store.membership()['members'] == ('m1',)
        finally:
            store.close()
    finally:
        admin.execute(f'DROP SCHEMA {schema} CASCADE')
        admin.close()


@pytest.mark.skipif(not DSN, reason='MATH_BACKTEST_TEST_POSTGRES_DSN not set')
def test_postgres_raw_copied_legacy_membership_is_repaired_on_rerun():
    psycopg = pytest.importorskip('psycopg')
    from psycopg.conninfo import make_conninfo
    from math_backtest.persistence.postgres_state_store import PostgresStateStore
    schema = 'mbt_rawcopy_' + uuid.uuid4().hex[:12]
    admin = psycopg.connect(DSN, autocommit=True)
    admin.execute(f'CREATE SCHEMA {schema}')
    try:
        admin.execute(f'CREATE TABLE {schema}.strattester_membership(singleton BOOLEAN PRIMARY KEY,'
                      'generation BIGINT NOT NULL,members JSONB NOT NULL)')
        admin.execute(f"""INSERT INTO {schema}.strattester_membership VALUES (TRUE,4,'["n1","n2"]'::jsonb)""")
        store = PostgresStateStore.connect(make_conninfo(DSN, options=f'-c search_path={schema}'))
        try:
            # Simulate the earlier raw copy (generation 4, legacy roster) in the target.
            store.migrate_legacy_state()
            with store.con.cursor() as cur:
                cur.execute("""UPDATE math_backtest_membership SET members='["n1","n2"]'::jsonb""")
            store.con.commit()
            assert store.membership() == {'generation': 4, 'members': ('n1', 'n2')}
            store.con.rollback()
            receipt = by_table(store.migrate_legacy_state())['strattester_membership']
            assert receipt['copied'] == 1 and receipt['conflicting_keys'] == []
            assert store.membership() == {'generation': 4, 'members': ()}
            assert store.acquire_brain_lease('n1', membership_generation=4) is None
            store.con.rollback()
            assert by_table(store.migrate_legacy_state())['strattester_membership']['copied'] == 0
            assert store.replace_membership(['m1'], expected_generation=4) == {'generation': 5, 'members': ('m1',)}
            store.con.rollback()
            rerun = by_table(store.migrate_legacy_state())['strattester_membership']
            assert rerun['copied'] == 0 and store.membership()['members'] == ('m1',)
        finally:
            store.close()
    finally:
        admin.execute(f'DROP SCHEMA {schema} CASCADE')
        admin.close()

 
@pytest.mark.skipif(not DSN, reason='MATH_BACKTEST_TEST_POSTGRES_DSN not set')
@pytest.mark.parametrize("source_last,source_called,target_last,target_called,expected",
                         [(1000, True, 800, True, 1001),
                          (1000, True, 1500, True, 1501),
                          (1000, False, 800, True, 1000),
                          (1000, True, 1500, False, 1500)])
def test_postgres_sequence_high_water_and_identity_replay(source_last,source_called,target_last,target_called,expected):
    psycopg = pytest.importorskip('psycopg')
    from psycopg.conninfo import make_conninfo
    from math_backtest.persistence.postgres_state_store import PostgresStateStore
    schema = 'mbt_highwater_' + uuid.uuid4().hex[:12]
    admin = psycopg.connect(DSN, autocommit=True)
    admin.execute(f'CREATE SCHEMA {schema}')
    try:
        admin.execute(f'CREATE TABLE {schema}.strattester_learning_log(sequence BIGSERIAL PRIMARY KEY,'
                      'event_id TEXT NOT NULL UNIQUE,decision_id TEXT NOT NULL,horizon TEXT NOT NULL,'
                      'payload JSONB NOT NULL,payload_hash TEXT NOT NULL,created_at DOUBLE PRECISION NOT NULL,'
                      'UNIQUE(decision_id,horizon))')
        admin.execute(f"INSERT INTO {schema}.strattester_learning_log VALUES "
                      "(7,'e1','d1','1h','{}'::jsonb,'h',1),"
                      "(8,'e2','d2','1h','{}'::jsonb,'h2',2)")
        admin.execute(f"SELECT setval(pg_get_serial_sequence('{schema}.strattester_learning_log','sequence'),%s,%s)", (source_last,source_called))
        store = PostgresStateStore.connect(make_conninfo(DSN, options=f'-c search_path={schema}'))
        try:
            admin.execute(f"INSERT INTO {schema}.math_backtest_learning_log VALUES "
                          "(9,'e2','d2','1h','{}'::jsonb,'other',3)")
            admin.execute(f"SELECT setval(pg_get_serial_sequence('{schema}.math_backtest_learning_log','sequence'),%s,%s)", (target_last,target_called))
            first = by_table(store.migrate_legacy_state())['strattester_learning_log']
            # Read the actual sequence without consuming it (also usable against PRE).
            last, called = admin.execute(f"SELECT last_value,is_called FROM {schema}.math_backtest_learning_log_sequence_seq").fetchone()
            assert last + int(called) == expected
            assert first['sequence_high_water']['next_value'] == expected
            assert first['missing_keys'] == [8]
            assert first['alternate_key_collisions'] == [{'legacy_key': 8, 'target_key': 9}]
            assert first['identity_complete'] is False
            second = by_table(store.migrate_legacy_state())['strattester_learning_log']
            assert second['copied'] == 0 and second['sequence_high_water']['next_value'] == expected
            item, created = store.append_learning_log('new','new-decision','1h',{'x':1})
            assert created and item['sequence'] == expected
            assert [v['sequence'] for v in store.learning_log_after(expected-1)] == [expected]
            store.con.rollback()
            again, created = store.append_learning_log('new','new-decision','1h',{'x':1})
            assert not created and again['sequence'] == expected
            third = by_table(store.migrate_legacy_state())['strattester_learning_log']
            assert third['sequence_high_water']['next_value'] == expected+1
            assert admin.execute(f"SELECT last_value,is_called FROM {schema}.strattester_learning_log_sequence_seq").fetchone() == (source_last, source_called)
            assert admin.execute(f"SELECT sequence FROM {schema}.math_backtest_learning_log WHERE event_id='e2'").fetchone() == (9,)
        finally:
            store.close()
    finally:
        admin.execute(f'DROP SCHEMA {schema} CASCADE')
        admin.close()

 
def test_sequence_high_water_fake_source_and_target_floors():
    for source, target, expected in [((1000, True),(800, True),1001),
                                     ((1000, True),(1500, True),1501),
                                     ((1000, False),(800, True),1000)]:
        con = Con(legacy_tables(), FULL_COLUMNS)
        con.sequences = {'strattester_learning_log_sequence_seq': source,
                         'math_backtest_learning_log_sequence_seq': target}
        receipt = by_table(migrate_legacy_state(con))['strattester_learning_log']
        assert receipt['sequence_high_water']['next_value'] == expected
        assert con.sequences['strattester_learning_log_sequence_seq'] == source
        last, called = con.sequences['math_backtest_learning_log_sequence_seq']
        assert last+int(called) == expected
        assert by_table(migrate_legacy_state(con))['strattester_learning_log']['sequence_high_water']['next_value'] == expected


@pytest.mark.skipif(not DSN, reason='MATH_BACKTEST_TEST_POSTGRES_DSN not set')
@pytest.mark.parametrize('empty_source', [False, True])
@pytest.mark.parametrize('target_wins', [False, True], ids=['source-wins','target-wins'])
def test_postgres_sequence_fault_before_commit_exact_cut_retry(empty_source, target_wins):
    """Fault after sequence adjustment, independent rollback readback and retry."""
    psycopg = pytest.importorskip('psycopg')
    from psycopg.conninfo import make_conninfo
    from math_backtest.persistence.postgres_state_store import PostgresStateStore

    class InjectedBeforeCommit(RuntimeError):
        pass

    schema = 'mbt_fault_' + uuid.uuid4().hex[:12]
    admin = psycopg.connect(DSN, autocommit=True)
    admin.execute(f'CREATE SCHEMA {schema}')
    try:
        admin.execute(f'CREATE TABLE {schema}.strattester_learning_log(sequence BIGSERIAL PRIMARY KEY,'
                      'event_id TEXT NOT NULL UNIQUE,decision_id TEXT NOT NULL,horizon TEXT NOT NULL,'
                      'payload JSONB NOT NULL,payload_hash TEXT NOT NULL,created_at DOUBLE PRECISION NOT NULL,'
                      'UNIQUE(decision_id,horizon))')
        if not empty_source:
            admin.execute(f"INSERT INTO {schema}.strattester_learning_log VALUES "
                          "(7,'old-event','old-decision','1h','{}'::jsonb,'old-hash',1)")
        source_seq = f'{schema}.strattester_learning_log_sequence_seq'
        target_seq = f'{schema}.math_backtest_learning_log_sequence_seq'
        source_table = f'{schema}.strattester_learning_log'
        target_table = f'{schema}.math_backtest_learning_log'
        source_last = 800 if target_wins else 1000
        target_last = 1500 if target_wins else 800
        checkpoint = max(source_last, target_last)
        expected_next = checkpoint + 1
        expected_state = (target_last, True) if target_wins else (expected_next, False)
        admin.execute('SELECT setval(%s::regclass,%s,true)', (source_seq, source_last))
        store = PostgresStateStore.connect(make_conninfo(DSN, options=f'-c search_path={schema}'))
        try:
            admin.execute('SELECT setval(%s::regclass,%s,true)', (target_seq, target_last))

            def snapshot():
                return (admin.execute(f'SELECT * FROM {source_table} ORDER BY sequence').fetchall(),
                        admin.execute(f'SELECT last_value,is_called FROM {source_seq}').fetchone(),
                        admin.execute(f'SELECT * FROM {target_table} ORDER BY sequence').fetchall(),
                        admin.execute(f'SELECT last_value,is_called FROM {target_seq}').fetchone())

            original = snapshot()
            assert original[1:] == ((source_last, True), [], (target_last, True))
            assert len(original[0]) == (0 if empty_source else 1)

            class FaultConnection:
                def __init__(self, con):
                    self.con = con
                    self.observed = None
                    self.rollbacks = 0

                def __getattr__(self, name):
                    return getattr(self.con, name)

                def commit(self):
                    # Prove the fault is after row copy and sequence handling.
                    # A sufficient target floor must not be rewritten.
                    with self.con.cursor() as cur:
                        cur.execute(f'SELECT last_value,is_called FROM {target_seq}')
                        state = cur.fetchone()
                        cur.execute(f'SELECT * FROM {target_table} ORDER BY sequence')
                        rows = cur.fetchall()
                    self.observed = (state, rows)
                    raise InjectedBeforeCommit('Q exact-cut fault before COMMIT')

                def rollback(self):
                    self.rollbacks += 1
                    return self.con.rollback()

            fault = FaultConnection(store.con)
            with pytest.raises(InjectedBeforeCommit, match='Q exact-cut fault'):
                migrate_legacy_state(fault)
            assert fault.rollbacks == 1
            assert fault.observed is not None
            assert fault.observed[1] == original[0]
            # Read on independent, autocommit connection. Old setval implementation
            # leaks its changed sequence here even though copied rows roll back.
            assert snapshot() == original, 'Q sequence/row rollback did not preserve the cut'
            assert fault.observed[0] == expected_state
            assert (fault.observed[0] == original[3]) == target_wins

            first = by_table(store.migrate_legacy_state())['strattester_learning_log']
            assert first['copied'] == len(original[0])
            assert first['identity_complete'] is True
            assert first['sequence_high_water']['next_value'] == expected_next
            assert snapshot() == (original[0], original[1], original[0], expected_state)
            second = by_table(store.migrate_legacy_state())['strattester_learning_log']
            assert second['copied'] == 0
            assert second['sequence_high_water']['next_value'] == expected_next

            item, created = store.append_learning_log('next-event', 'next-decision', '1h', {'x': 1})
            assert created and item['sequence'] == checkpoint + 1
            again, created = store.append_learning_log('next-event', 'next-decision', '1h', {'x': 1})
            assert not created and again == item
            # Independent reader of the retained checkpoint; do not lower the fence.
            rows = admin.execute(f'SELECT sequence,event_id,decision_id,horizon,payload '
                                 f'FROM {target_table} WHERE sequence>%s ORDER BY sequence',
                                 (checkpoint,)).fetchall()
            assert rows == [(expected_next, 'next-event', 'next-decision', '1h', {'x': 1})]
            assert admin.execute(f'SELECT last_value,is_called FROM {source_seq}').fetchone() == original[1]
            assert admin.execute(f'SELECT last_value,is_called FROM {target_seq}').fetchone() == (expected_next, True)

            # Explicit real-PG inverse control: setval on this existing sequence
            # survives rollback. Never expect transactional behavior from setval.
            with store.con.cursor() as cur:
                cur.execute('SELECT setval(%s::regclass,2000,false)', (target_seq,))
            store.con.rollback()
            assert admin.execute(f'SELECT last_value,is_called FROM {target_seq}').fetchone() == (2000, False)
        finally:
            store.close()
    finally:
        admin.execute(f'DROP SCHEMA {schema} CASCADE')
        admin.close()


@pytest.mark.skipif(not DSN, reason='MATH_BACKTEST_TEST_POSTGRES_DSN not set')
@pytest.mark.parametrize('side', ['source', 'target'])
@pytest.mark.parametrize('policy', ['cache', 'increment', 'cycle', 'exhausted'])
def test_postgres_sequence_unsupported_policy_rolls_back_copy(side, policy):
    """Refuse unsupported/exhausted sequences without committing copied rows."""
    psycopg = pytest.importorskip('psycopg')
    from psycopg.conninfo import make_conninfo
    from math_backtest.persistence.postgres_state_store import PostgresStateStore
    schema = 'mbt_policy_' + uuid.uuid4().hex[:12]
    admin = psycopg.connect(DSN, autocommit=True)
    admin.execute(f'CREATE SCHEMA {schema}')
    try:
        source = f'{schema}.strattester_learning_log'
        target = f'{schema}.math_backtest_learning_log'
        source_seq = source + '_sequence_seq'
        target_seq = target + '_sequence_seq'
        admin.execute(f'CREATE TABLE {source}(sequence BIGSERIAL PRIMARY KEY,'
                      'event_id TEXT NOT NULL UNIQUE,decision_id TEXT NOT NULL,horizon TEXT NOT NULL,'
                      'payload JSONB NOT NULL,payload_hash TEXT NOT NULL,created_at DOUBLE PRECISION NOT NULL,'
                      'UNIQUE(decision_id,horizon))')
        admin.execute(f"INSERT INTO {source} VALUES (7,'old','d','1h','{{}}'::jsonb,'h',1)")
        admin.execute('SELECT setval(%s::regclass,7,true)', (source_seq,))
        store = PostgresStateStore.connect(make_conninfo(DSN, options=f'-c search_path={schema}'))
        try:
            admin.execute('SELECT setval(%s::regclass,7,true)', (target_seq,))
            selected = source_seq if side == 'source' else target_seq
            table_name = 'strattester_learning_log' if side == 'source' else 'math_backtest_learning_log'
            if policy == 'exhausted':
                admin.execute(f'ALTER SEQUENCE {selected} MAXVALUE 7')
                error = 'LEGACY_SEQUENCE_EXHAUSTED'
            else:
                clause = {'cache': 'CACHE 2', 'increment': 'INCREMENT BY 2',
                          'cycle': 'CYCLE'}[policy]
                admin.execute(f'ALTER SEQUENCE {selected} {clause}')
                error = 'LEGACY_SEQUENCE_POLICY_UNSUPPORTED'

            def snapshot():
                return (admin.execute(f'SELECT * FROM {source} ORDER BY sequence').fetchall(),
                        admin.execute(f'SELECT last_value,is_called FROM {source_seq}').fetchone(),
                        admin.execute(f'SELECT * FROM {target} ORDER BY sequence').fetchall(),
                        admin.execute(f'SELECT last_value,is_called FROM {target_seq}').fetchone())

            original = snapshot()
            assert len(original[0]) == 1 and original[2] == []
            with pytest.raises(ValueError, match=f'^{error}: {table_name}$'):
                store.migrate_legacy_state()
            assert snapshot() == original
            # Correct the unsupported metadata, then prove the same copy is retryable.
            admin.execute(f'ALTER SEQUENCE {selected} INCREMENT BY 1 CACHE 1 NO CYCLE NO MAXVALUE')
            receipt = by_table(store.migrate_legacy_state())['strattester_learning_log']
            assert receipt['copied'] == 1 and receipt['identity_complete'] is True
            assert receipt['sequence_high_water']['next_value'] == 8
            assert snapshot() == (original[0], original[1], original[0], original[3])
            replay = by_table(store.migrate_legacy_state())['strattester_learning_log']
            assert replay['copied'] == 0 and replay['sequence_high_water']['next_value'] == 8
        finally:
            store.close()
    finally:
        admin.execute(f'DROP SCHEMA {schema} CASCADE')
        admin.close()
