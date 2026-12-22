"""One-way, read-only copy of legacy ``strattester_*`` rows into the ``math_backtest_*`` tables.

``migrate_legacy_jobs`` handles the job table; ``migrate_legacy_state`` the
other backtest state tables renamed from Strattester names (owner decision):
``strattester_{nodes,brain_lease,membership,learning_events,learning_log}`` ->
``math_backtest_{...}``. Both follow the same rules (below); ``migrate_legacy_state``
additionally copies only the columns the legacy table actually has (older
legacy tables lack later columns, which then take the target defaults) and
refuses a legacy table that lacks a required column.

The backtest job table was ``strattester_jobs`` in Strattester and in Grid's
``grid/backtest``; in Math it is ``math_backtest_jobs`` (owner decision D7).
``migrate_legacy_jobs`` copies rows from a legacy table if one is visible on
the connection's ``search_path``:

* the legacy table is only read (``to_regclass`` and ``SELECT``); it is never
  updated, deleted, truncated, renamed or dropped;
* it is idempotent: rows whose ``id`` already exists in ``math_backtest_jobs``
  are left untouched (``ON CONFLICT (id) DO NOTHING``), so a re-run copies 0;
* a row whose id exists in both tables with a different payload is reported in
  ``conflicting_ids`` and never overwritten (the Math row wins);
* it runs in one transaction and commits only on success.

The connection is a psycopg (3) connection or anything with the same
``cursor()``/``commit()``/``rollback()`` surface. Nothing calls this
automatically; operators run it once per database and keep the receipt.
"""
from __future__ import annotations

LEGACY_TABLE = 'strattester_jobs'
TARGET_TABLE = 'math_backtest_jobs'
RECEIPT_SCHEMA = 'math.backtest.legacy-jobs-migration.v1'

CREATE_TARGET_SQL = 'CREATE TABLE IF NOT EXISTS math_backtest_jobs(id TEXT PRIMARY KEY,payload JSONB NOT NULL)'
LEGACY_PRESENT_SQL = "SELECT to_regclass('strattester_jobs') IS NOT NULL"
LEGACY_COUNT_SQL = 'SELECT count(*) FROM strattester_jobs'
# Legacy jobs keep their identity (id, inputs, attempts, history), but no legacy
# lease authority: a job that was LEASED/RUNNING under Strattester is copied as
# RETRYABLE without owner/expiry and with ``lease_token`` advanced, exactly as an
# expired lease is recovered. A Math worker that happens to reuse the legacy
# owner name therefore cannot pass ``lease_valid`` with the legacy token and
# finalize work it never ran; the job is claimed afresh instead.
ACTIVE_LEGACY_STATES = ('LEASED', 'RUNNING')
NEUTRALIZED_ERROR = 'LEGACY_LEASE_NEUTRALIZED'
_ACTIVE_SQL = "('LEASED','RUNNING')"


def _neutral_job_sql(p):
    return (f"CASE WHEN {p}->>'state' IN {_ACTIVE_SQL} THEN {p} || jsonb_build_object("
            f"'state','RETRYABLE','lease_owner',NULL::text,'lease_until',NULL::float8,"
            f"'lease_token',COALESCE(({p}->>'lease_token')::bigint,0)+1,"
            f"'error','{NEUTRALIZED_ERROR}') ELSE {p} END")


COPY_SQL = ('INSERT INTO math_backtest_jobs(id,payload) '
            f'SELECT id,{_neutral_job_sql("(payload::jsonb)")} FROM strattester_jobs ORDER BY id '
            'ON CONFLICT(id) DO NOTHING')
CONFLICTS_SQL = ('SELECT l.id FROM strattester_jobs l JOIN math_backtest_jobs m ON m.id=l.id '
                 f'WHERE m.payload IS DISTINCT FROM {_neutral_job_sql("(l.payload::jsonb)")} ORDER BY l.id')
# A target row that is still byte-identical to an active legacy row was copied
# with its legacy lease (e.g. by an earlier migration version): neutralize it in
# place. Rows Math has changed since are never overwritten.
REPAIR_SQL = (f'UPDATE math_backtest_jobs m SET payload={_neutral_job_sql("(l.payload::jsonb)")} '
              'FROM strattester_jobs l WHERE m.id=l.id AND m.payload=(l.payload::jsonb) '
              f"AND (l.payload::jsonb)->>'state' IN {_ACTIVE_SQL}")
# Verified after the copy: active legacy ids whose target row is the neutral form.
NEUTRALIZED_SQL = ('SELECT l.id FROM strattester_jobs l JOIN math_backtest_jobs m ON m.id=l.id '
                   f"WHERE (l.payload::jsonb)->>'state' IN {_ACTIVE_SQL} "
                   f'AND m.payload={_neutral_job_sql("(l.payload::jsonb)")} ORDER BY l.id')
# Fail closed: an active target that still carries the legacy owner and token
# (changed otherwise, so not repairable without overwriting Math state).
AUTHORITY_CONFLICTS_SQL = ('SELECT l.id FROM strattester_jobs l JOIN math_backtest_jobs m ON m.id=l.id '
                           f"WHERE (l.payload::jsonb)->>'state' IN {_ACTIVE_SQL} "
                           f"AND m.payload->>'state' IN {_ACTIVE_SQL} "
                           "AND m.payload->'lease_owner' IS NOT DISTINCT FROM (l.payload::jsonb)->'lease_owner' "
                           "AND COALESCE(m.payload->'lease_token','0'::jsonb) "
                           "IS NOT DISTINCT FROM COALESCE((l.payload::jsonb)->'lease_token','0'::jsonb) ORDER BY l.id")


def migrate_legacy_jobs(con):
    """Copy legacy ``strattester_jobs`` rows into ``math_backtest_jobs``; return a receipt."""
    try:
        with con.cursor() as cur:
            # COUNT, copy and conflict receipt must observe one source snapshot.
            # READ COMMITTED could copy rows appended after COUNT and report a
            # negative already_present count. Concurrent target conflicts may
            # instead abort this repeatable-read transaction for an explicit retry.
            cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            cur.execute(CREATE_TARGET_SQL)
            cur.execute(LEGACY_PRESENT_SQL)
            present = bool(cur.fetchone()[0])
            if not present:
                receipt = {'schema': RECEIPT_SCHEMA, 'legacy_table': LEGACY_TABLE,
                           'target_table': TARGET_TABLE, 'legacy_present': False,
                           'legacy_rows': 0, 'copied': 0, 'already_present': 0,
                           'conflicting_ids': [], 'lease_neutralized_ids': []}
            else:
                cur.execute(LEGACY_COUNT_SQL)
                legacy_rows = int(cur.fetchone()[0])
                cur.execute(COPY_SQL)
                copied = int(cur.rowcount)
                cur.execute(REPAIR_SQL)
                cur.execute(AUTHORITY_CONFLICTS_SQL)
                stale = [row[0] for row in cur.fetchall()]
                if stale:
                    raise ValueError('LEGACY_LEASE_AUTHORITY_CONFLICT: ' + ','.join(map(str, stale)))
                cur.execute(CONFLICTS_SQL)
                conflicts = [row[0] for row in cur.fetchall()]
                cur.execute(NEUTRALIZED_SQL)
                neutralized = [row[0] for row in cur.fetchall()]
                receipt = {'schema': RECEIPT_SCHEMA, 'legacy_table': LEGACY_TABLE,
                           'target_table': TARGET_TABLE, 'legacy_present': True,
                           'legacy_rows': legacy_rows, 'copied': copied,
                           'already_present': legacy_rows - copied,
                           'conflicting_ids': conflicts,
                           # active legacy ids verified neutral in the target after this run
                           'lease_neutralized_ids': neutralized}
        con.commit()
        return receipt
    except Exception:
        con.rollback()
        raise


STATE_RECEIPT_SCHEMA = 'math.backtest.legacy-state-migration.v1'

# (legacy, target, key, target columns in order, required legacy columns, singleton)
LEGACY_STATE_TABLES = (
    ('strattester_nodes', 'math_backtest_nodes', 'node_id',
     ('node_id', 'last_seen', 'meta', 'generation'), ('node_id', 'last_seen'), False),
    ('strattester_brain_lease', 'math_backtest_brain_lease', 'singleton',
     ('singleton', 'holder', 'epoch', 'expires_at'), ('singleton', 'holder', 'epoch', 'expires_at'), True),
    ('strattester_membership', 'math_backtest_membership', 'singleton',
     ('singleton', 'generation', 'members'), ('singleton', 'generation', 'members'), True),
    ('strattester_learning_events', 'math_backtest_learning_events', 'event_id',
     ('event_id', 'decision_id', 'horizon', 'applied_at', 'meta', 'status', 'claimed_at'),
     ('event_id', 'decision_id', 'horizon', 'applied_at'), False),
    ('strattester_learning_log', 'math_backtest_learning_log', 'sequence',
     ('sequence', 'event_id', 'decision_id', 'horizon', 'payload', 'payload_hash', 'created_at'),
     ('sequence', 'event_id', 'decision_id', 'horizon', 'payload', 'payload_hash', 'created_at'), False),
)

# A singleton target row is replaced only while it still holds the value the
# store seeds it with (never advanced by a Math node) or is still the raw legacy
# row left by an earlier copy; otherwise the Math row wins and the legacy row is
# reported as a conflict.
_SINGLETON_UNTOUCHED = {
    'math_backtest_brain_lease': "math_backtest_brain_lease.holder='' AND math_backtest_brain_lease.epoch=0",
    'math_backtest_membership': 'math_backtest_membership.generation=0',
}

# Legacy leadership and liveness are not authority in Math: the brain lease keeps
# its epoch (so the next Math leader's epoch is strictly greater and fences any
# legacy holder) but not its holder/expiry; copied nodes keep identity, meta and
# generation but are not considered alive until they heartbeat to Math.
LEGACY_AUTHORITY_RESET = {
    'math_backtest_brain_lease': {'holder': "''", 'expires_at': '0'},
    'math_backtest_nodes': {'last_seen': '0'},
    # The roster gates acquire/renew_brain_lease(membership_generation=...): a
    # legacy member list would let a node reusing a legacy name lead without a
    # Math heartbeat. Generation is kept (monotonic); the next
    # replace_membership(expected_generation=...) installs the Math roster.
    'math_backtest_membership': {'members': "'[]'::jsonb"},
}

LEGACY_COLUMNS_SQL = ('SELECT attname FROM pg_attribute WHERE attrelid=to_regclass(%s) '
                      'AND attnum>0 AND NOT attisdropped ORDER BY attnum')


def _state_table_sql(legacy, target, key, columns, singleton):
    cols = ','.join(columns)
    reset = LEGACY_AUTHORITY_RESET.get(target, {})
    select = ','.join(f'{reset[c]} AS {c}' if c in reset else c for c in columns)
    copy = f'INSERT INTO {target}({cols}) SELECT {select} FROM {legacy} ORDER BY {key} '
    if singleton:
        updates = ','.join(f'{c}=excluded.{c}' for c in columns if c != key)
        where = _SINGLETON_UNTOUCHED[target]
        reset_cols = [c for c in columns if c in reset]
        if reset_cols:
            # A target that still holds the raw legacy row (copied by an earlier
            # migration version without the authority reset) is not Math state:
            # repair it to the reset values. Equal-to-reset rows are left alone,
            # so a rerun copies nothing.
            raw = ' AND '.join(f'{target}.{c} IS NOT DISTINCT FROM '
                               f'(SELECT l.{c} FROM {legacy} l WHERE l.{key}={target}.{key})'
                               for c in columns if c != key)
            changed = ' OR '.join(f'{target}.{c} IS DISTINCT FROM excluded.{c}' for c in reset_cols)
            where = f'({where}) OR ({raw} AND ({changed}))'
        copy += f'ON CONFLICT({key}) DO UPDATE SET {updates} WHERE {where}'
    else:
        copy += 'ON CONFLICT DO NOTHING'
    differs = ' OR '.join(f'm.{c} IS DISTINCT FROM {reset[c] if c in reset else "l." + c}' for c in columns)
    conflicts = (f'SELECT l.{key} FROM {legacy} l JOIN {target} m ON m.{key}=l.{key} '
                 f'WHERE {differs} ORDER BY l.{key}')
    return copy, conflicts


def _sequence_state(cur, table):
    """Read an owned, ascending, unit-step, uncached sequence under writer quiescence."""
    cur.execute("SELECT quote_ident(n.nspname)||'.'||quote_ident(c.relname),"
                "s.seqincrement,s.seqmin,s.seqmax,s.seqcache,s.seqcycle "
                "FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE s.seqrelid=pg_get_serial_sequence(%s,'sequence')::regclass", (table,))
    row = cur.fetchone()
    if row is None:
        raise ValueError('LEGACY_SEQUENCE_MISSING: ' + table)
    name, step, low, high, cache, cycle = row
    if step != 1 or cache != 1 or cycle:
        raise ValueError('LEGACY_SEQUENCE_POLICY_UNSUPPORTED: ' + table)
    # name is a schema-qualified identifier quoted by the PostgreSQL catalog.
    cur.execute(f'SELECT last_value,is_called FROM {name}')
    last, called = cur.fetchone()
    nxt = int(last) + int(called)
    if not int(low) <= nxt <= int(high):
        raise ValueError('LEGACY_SEQUENCE_EXHAUSTED: ' + table)
    return name, int(low), int(high), int(last), bool(called), nxt


def _advance_learning_sequence(cur, legacy, target):
    source = _sequence_state(cur, legacy)
    receiver = _sequence_state(cur, target)
    cur.execute(f'SELECT GREATEST(COALESCE((SELECT max(sequence) FROM {legacy}),0),'
                f'COALESCE((SELECT max(sequence) FROM {target}),0))')
    row_max = int(cur.fetchone()[0])
    nxt = max(row_max + 1, source[5], receiver[5])
    if not receiver[1] <= nxt <= receiver[2]:
        raise ValueError('LEGACY_SEQUENCE_EXHAUSTED: ' + target)
    # RESTART is transactional (unlike setval). Do not alter an already
    # adequate sequence. Both writers and outstanding allocations must be
    # quiesced externally; this function cannot establish an original cut.
    if nxt != receiver[5]:
        cur.execute(f'ALTER SEQUENCE {receiver[0]} RESTART WITH {nxt}')
    return {'source_last_value': source[3], 'source_is_called': source[4],
            'target_last_value_before': receiver[3], 'target_is_called_before': receiver[4],
            'row_high_water': row_max, 'next_value': nxt}


def _identity_disposition(cur, legacy, target, key):
    cur.execute(f'SELECT l.{key} FROM {legacy} l LEFT JOIN {target} m '
                f'ON m.{key}=l.{key} WHERE m.{key} IS NULL ORDER BY l.{key}')
    missing = [row[0] for row in cur.fetchall()]
    alternatives = []
    if target in ('math_backtest_learning_events', 'math_backtest_learning_log'):
        match = 'm.decision_id=l.decision_id AND m.horizon=l.horizon'
        if target == 'math_backtest_learning_log':
            match = f'm.event_id=l.event_id OR ({match})'
        cur.execute(f'SELECT l.{key},m.{key} FROM {legacy} l JOIN {target} m '
                    f'ON ({match}) WHERE m.{key}<>l.{key} ORDER BY l.{key},m.{key}')
        alternatives = [{'legacy_key': a, 'target_key': b} for a,b in cur.fetchall()]
    return missing, alternatives


def migrate_legacy_state(con):
    """Copy legacy ``strattester_*`` state rows into ``math_backtest_*``; return a receipt.

    One transaction (REPEATABLE READ) for all tables; the legacy tables are
    only read (``to_regclass``, ``pg_attribute``, ``SELECT``). Idempotent:
    rows already present (same key or another unique key) are left untouched.
    Operators must quiesce source and target writers and discard outstanding\n    sequence allocations before copying. The next log sequence preserves both\n    sequence high-waters and both row high-waters. Unresolved identity\n    dispositions remain explicit; a receipt is not a retirement authorization.
    """
    from math_backtest.persistence.postgres_state_store import SCHEMA_SQL
    try:
        tables = []
        with con.cursor() as cur:
            cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            for statement in SCHEMA_SQL:
                cur.execute(statement)
            for legacy, target, key, columns, required, singleton in LEGACY_STATE_TABLES:
                cur.execute(f"SELECT to_regclass('{legacy}') IS NOT NULL")
                if not bool(cur.fetchone()[0]):
                    tables.append({'legacy_table': legacy, 'target_table': target, 'legacy_present': False,
                                   'legacy_rows': 0, 'copied': 0, 'already_present': 0,
                                   'conflicting_keys': []})
                    continue
                cur.execute(LEGACY_COLUMNS_SQL, (legacy,))
                present = {row[0] for row in cur.fetchall()}
                missing = [c for c in required if c not in present]
                if missing:
                    raise ValueError(f'LEGACY_COLUMNS_MISSING: {legacy}: {",".join(missing)}')
                copy_cols = tuple(c for c in columns if c in present)
                copy_sql, conflicts_sql = _state_table_sql(legacy, target, key, copy_cols, singleton)
                cur.execute(f'SELECT count(*) FROM {legacy}')
                legacy_rows = int(cur.fetchone()[0])
                cur.execute(copy_sql)
                copied = int(cur.rowcount)
                cur.execute(conflicts_sql)
                conflicts = [row[0] for row in cur.fetchall()]
                absent, alternatives = _identity_disposition(cur, legacy, target, key)
                receipt = {'legacy_table': legacy, 'target_table': target, 'legacy_present': True,
                           'legacy_rows': legacy_rows, 'copied': copied,
                           'already_present': legacy_rows - copied, 'conflicting_keys': conflicts,
                           'missing_keys': absent, 'alternate_key_collisions': alternatives,
                           'identity_complete': not (conflicts or absent or alternatives)}
                if target == 'math_backtest_learning_log':
                    receipt['sequence_high_water'] = _advance_learning_sequence(cur, legacy, target)
                tables.append(receipt)
        con.commit()
        return {'schema': STATE_RECEIPT_SCHEMA, 'tables': tables}
    except Exception:
        con.rollback()
        raise
