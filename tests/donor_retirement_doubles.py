"""In-memory doubles for the Meta retirement tool (no PostgreSQL needed).

``SqliteMetaSource`` emulates the ``meta_analyse`` PostgreSQL schema on an
attached in-memory SQLite database: tables are created from the pinned map,
``information_schema.columns`` is answered from ``PRAGMA table_info`` and rows
are returned with psycopg-like Python types (Decimal, aware datetime, bool,
decoded JSON). Every executed statement is recorded; the SQLite connection is
switched to ``query_only`` inside transactions so a write would also fail at
the storage layer.
"""
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
import json
import os
import sqlite3
import sys

from unified_system.donor_retirement.meta_tables import (
    BIGINT, BOOLEAN, INTEGER, JSONB, NUMERIC, SCHEMA_SQL, TABLES, TEXT, TIMESTAMPTZ,
)

_DECLARED = {TEXT: "TEXT", INTEGER: "INTEGER", BIGINT: "BIGINT", NUMERIC: "NUMERIC_TEXT",
             BOOLEAN: "BOOLEAN", JSONB: "JSONB", TIMESTAMPTZ: "TIMESTAMPTZ"}
_PG = {value: key for key, value in _DECLARED.items()}


def _to_sql(kind, value):
    if value is None:
        return None
    if kind == NUMERIC:
        return str(value)
    if kind == TIMESTAMPTZ:
        return value.isoformat()
    if kind == BOOLEAN:
        return 1 if value else 0
    if kind == JSONB:
        return json.dumps(value)
    return value


def _from_sql(kind, value):
    if value is None:
        return None
    if kind == NUMERIC:
        return Decimal(value)
    if kind == TIMESTAMPTZ:
        return datetime.fromisoformat(value)
    if kind == BOOLEAN:
        return bool(value)
    if kind == JSONB:
        return json.loads(value)
    return value


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)
        self._index = 0

    def fetchmany(self, size):
        batch = self._rows[self._index:self._index + size]
        self._index += len(batch)
        return batch


class _Connection:
    def __init__(self, source):
        self.source = source

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @contextmanager
    def transaction(self):
        db = self.source.db
        db.execute("PRAGMA query_only = ON")
        try:
            yield self
        finally:
            db.execute("PRAGMA query_only = OFF")

    def execute(self, statement, *args):
        self.source.statements.append(statement)
        if statement.startswith("SET TRANSACTION"):
            return self
        if statement == SCHEMA_SQL:
            return _Cursor(self.source.catalog())
        for name, spec in TABLES.items():
            if statement == spec.select_sql:
                sqlite_sql = statement.replace(' COLLATE "C"', "")
                kinds = [kind for _, kind in spec.columns]
                rows = self.source.db.execute(sqlite_sql).fetchall()
                return _Cursor(tuple(_from_sql(k, v) for k, v in zip(kinds, row))
                               for row in rows)
        # Anything else reaches SQLite unchanged (what a raw driver would do).
        return _Cursor(self.source.db.execute(statement, *args).fetchall())

    @contextmanager
    def cursor(self, name=None):
        connection = self

        class Named:
            def execute(self, statement):
                self._inner = connection.execute(statement)

            def fetchmany(self, size):
                return self._inner.fetchmany(size)

        yield Named()


class SqliteMetaSource:
    def __init__(self, *, skip=(), drift=None, extra_table=None):
        self.expected_cluster = "meta_fixture"
        self.statements = []
        self.connect_calls = 0
        self.db = sqlite3.connect(":memory:")
        self.db.execute("ATTACH DATABASE ':memory:' AS meta_analyse")
        for name, spec in TABLES.items():
            if name in skip:
                continue
            columns = list(spec.columns)
            if drift and drift[0] == name:
                columns = drift[1](columns)
            body = ",".join(f"{column} {_DECLARED[kind]}" for column, kind in columns)
            self.db.execute(f"CREATE TABLE meta_analyse.{name} ({body})")
        if extra_table:
            self.db.execute(f"CREATE TABLE meta_analyse.{extra_table} (value TEXT)")
        self.db.commit()

    def connect(self):
        self.connect_calls += 1
        return _Connection(self)

    def insert(self, table, rows):
        spec = TABLES[table]
        kinds = [kind for _, kind in spec.columns]
        marks = ",".join("?" * len(kinds))
        self.db.executemany(
            f"INSERT INTO meta_analyse.{table} VALUES ({marks})",
            [tuple(_to_sql(k, v) for k, v in zip(kinds, row)) for row in rows])
        self.db.commit()

    def catalog(self):
        names = sorted(row[0] for row in self.db.execute(
            "SELECT name FROM meta_analyse.sqlite_master WHERE type='table'"))
        result = []
        for name in names:
            for _, column, declared, *_ in self.db.execute(
                    f"PRAGMA meta_analyse.table_info({name})"):
                result.append((name, column, _PG.get(declared, declared.lower())))
        return result

    def snapshot(self):
        """Full source content, for proving the tool changed nothing."""
        return {name: self.db.execute(f"SELECT * FROM meta_analyse.{name}").fetchall()
                for name, in self.db.execute(
                    "SELECT name FROM meta_analyse.sqlite_master WHERE type='table'")}


def load_terminan():
    """Import Terminan's paper journal from UNIFIED_TEST_TERMINAN_ROOT if given."""
    root = os.environ.get("UNIFIED_TEST_TERMINAN_ROOT")
    if root and root not in sys.path:
        sys.path.insert(0, root)
    try:
        import terminan.paper_journal  # noqa: F401
        import terminan.paper_ledger  # noqa: F401
    except ImportError:
        return False
    return True
