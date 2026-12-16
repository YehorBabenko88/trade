"""Read-only PostgreSQL source for the Meta retirement tool (psycopg 3).

The connection is opened with ``default_transaction_read_only=on`` and every
statement still passes the allowlist in :mod:`.retirement_receipt`. The
operator names the expected database; a connection to any other database is
refused before a single source row is read. The DSN is taken from an
environment variable by the CLI and is never printed.
"""
from __future__ import annotations

from .retirement_receipt import IDENTITY_SQL, check_statement


class PostgresSourceDependencyUnavailable(RuntimeError):
    """Optional read-only PostgreSQL driver is unavailable."""


class PostgresReadOnlySource:
    def __init__(self, dsn, expected_database):
        if type(expected_database) is not str or not expected_database:
            raise ValueError("EXPECTED_CLUSTER_REQUIRED")
        self._dsn = dsn
        self.expected_cluster = expected_database

    def connect(self):
        try:
            import psycopg  # lazy: only operator hosts with a source DB need it
        except ImportError:
            raise PostgresSourceDependencyUnavailable("POSTGRES_SOURCE_PSYCOPG_UNAVAILABLE") from None

        connection = psycopg.connect(self._dsn, autocommit=True,
                                     options="-c default_transaction_read_only=on")
        try:
            row = connection.execute(check_statement(IDENTITY_SQL)).fetchone()
            if row is None or row[0] != self.expected_cluster:
                raise PermissionError("UNEXPECTED_SOURCE_DATABASE")
            connection.autocommit = False
        except BaseException:
            connection.close()
            raise
        return connection
