"""No production credentials or database needed for migration readback proof.

Ported from donor meta_analyse gpt/f-meta-artifact-guard-20261126 (902db7e)
tests/test_retirement_receipt.py, blob 93db656d973d51591dc8d72886c6a1f22224a92a:
pytest functions converted to unittest (UNI CI runs unittest discovery),
imports moved to unified_system.donor_retirement. The donor's disposable
PostgreSQL test needs UNIFIED_TEST_META_PG_ADMIN_DSN and is skipped without
it; the Terminan archive test needs Terminan's paper ledger (installed or via
UNIFIED_TEST_TERMINAN_ROOT) and is skipped without it. UNI negative tests
(write refusal, extended tables, Terminan digest vector) follow the port.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from donor_retirement_doubles import SqliteMetaSource, load_terminan
from unified_system.donor_retirement.meta_tables import TABLES
from unified_system.donor_retirement.retirement_receipt import (
    APPROVED_STATEMENTS, archive_paper_fills, check_statement, persisted_state_receipt,
    read_only_connect,
)


class Cursor:
    def __init__(self, rows):
        self.rows = list(rows)
        self.index = 0

    def fetchmany(self, size):
        assert size == 256
        batch = self.rows[self.index:self.index + size]
        self.index += len(batch)
        return batch


class Connection:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []
        self.opened = False

    def __enter__(self):
        self.opened = True
        return self

    def __exit__(self, *args):
        return False

    def transaction(self):
        return self

    def execute(self, statement):
        self.statements.append(statement)
        if statement == "SET TRANSACTION READ ONLY":
            return self
        assert statement.startswith("SELECT ")
        assert "ORDER BY " in statement
        assert all(word not in statement for word in ("INSERT ", "UPDATE ", "DELETE ", "CREATE "))
        return Cursor(self.rows)


class Store:
    def __init__(self, rows):
        self.expected_cluster = object()
        self.connection = Connection(rows)
        self.connect_calls = 0

    def connect(self):
        self.connect_calls += 1
        return self.connection


def paper_row(identity, *, timestamp=None):
    timestamp = timestamp or datetime(2026, 11, 19, tzinfo=timezone.utc)
    return (identity, "BTCUSDT", "short", Decimal("102.0000"),
            Decimal("100.00"), "target", Decimal("1.23"),
            Decimal("0.10"), Decimal("1.13"), timestamp)


class DonorRetirementReceiptTests(unittest.TestCase):
    def test_paper_digest_is_deterministic_read_only_and_contains_no_trade_data(self):
        state = Store([paper_row(1), paper_row(2)])
        result = persisted_state_receipt(state, "paper_fills")
        self.assertEqual(result, persisted_state_receipt(
            Store([paper_row(1), paper_row(2)]), "paper_fills"))
        self.assertEqual(result["row_count"], 2)
        self.assertEqual(len(result["sha256"]), 64)
        self.assertEqual(result["source_status"], "UNVERIFIED_LOCAL_READBACK")
        self.assertIs(result["execution_authority"], False)
        self.assertIs(result["trading_authorized"], False)
        self.assertNotIn("BTCUSDT", repr(result))
        self.assertEqual(state.connection.statements[0], "SET TRANSACTION READ ONLY")
        self.assertEqual(len(state.connection.statements), 2)
        self.assertEqual(state.connect_calls, 1)

        altered = persisted_state_receipt(Store([paper_row(1), paper_row(3)]), "paper_fills")
        self.assertNotEqual(altered["sha256"], result["sha256"])

    def test_level_ids_and_checkpoints_have_independent_exact_state_digests(self):
        levels = Store([(1, "BTCUSDT", "source-a", 21),
                        (2, "BTCUSDT", "source-b", 22)])
        paper = persisted_state_receipt(levels, "level_map")
        self.assertEqual(paper["row_count"], 2)
        self.assertEqual(paper["table"], "level_map")
        self.assertEqual(len(levels.connection.statements), 2)
        stamps = [("levels", "cursor-1", datetime(2026, 11, 19, tzinfo=timezone.utc))]
        checkpoint = persisted_state_receipt(Store(stamps), "checkpoints")
        self.assertEqual(checkpoint["table"], "checkpoints")
        self.assertNotEqual(checkpoint["sha256"], paper["sha256"])

    def test_unauthorized_table_refused_without_connecting(self):
        for table in ["missing", "", "__class__", "paper_fills;DROP TABLE X"]:
            with self.subTest(table=table):
                state = Store([])
                with self.assertRaisesRegex(ValueError, "UNAPPROVED_STATE_TABLE"):
                    persisted_state_receipt(state, table)
                self.assertEqual(state.connect_calls, 0)

    def test_missing_expected_cluster_and_invalid_budget_refused_before_sql(self):
        state = Store([])
        state.expected_cluster = None
        with self.assertRaisesRegex(ValueError, "EXPECTED_CLUSTER_REQUIRED"):
            persisted_state_receipt(state, "paper_fills")
        self.assertEqual(state.connect_calls, 0)
        for value in (0, -1, True, 10_000_001):
            with self.assertRaisesRegex(ValueError, "INVALID_ROW_BUDGET"):
                persisted_state_receipt(Store([]), "paper_fills", max_rows=value)

    def test_duplicate_or_unsorted_paper_identity_does_not_issue_receipt(self):
        for rows in ([paper_row(2), paper_row(1)],
                     [paper_row(1), paper_row(1)]):
            with self.assertRaisesRegex(ValueError, "INVALID_STATE_ORDER"):
                persisted_state_receipt(Store(rows), "paper_fills")

    def test_truncated_result_and_nonfinite_value_are_rejected_not_hashed(self):
        with self.assertRaisesRegex(ValueError, "STATE_ROW_BUDGET_EXCEEDED"):
            persisted_state_receipt(Store([paper_row(1), paper_row(2)]), "paper_fills",
                                    max_rows=1)
        broken = list(paper_row(1))
        broken[6] = Decimal("NaN")
        with self.assertRaisesRegex(ValueError, "NONFINITE_PERSISTED_VALUE"):
            persisted_state_receipt(Store([broken]), "paper_fills")

    def test_timezone_offset_normalization_and_naive_refusal(self):
        offset = paper_row(1, timestamp=datetime(
            2026, 11, 19, 1, 0, tzinfo=timezone(timedelta(hours=1))))
        reference = paper_row(1, timestamp=datetime(2026, 11, 19, tzinfo=timezone.utc))
        self.assertEqual(persisted_state_receipt(Store([offset]), "paper_fills")["sha256"],
                         persisted_state_receipt(Store([reference]), "paper_fills")["sha256"])
        naive = paper_row(1, timestamp=datetime(2026, 11, 19))
        with self.assertRaisesRegex(ValueError, "NAIVE_PERSISTED_TIMESTAMP"):
            persisted_state_receipt(Store([naive]), "paper_fills")

    def test_archive_uses_named_cursors_and_checks_second_scan(self):
        if not load_terminan():
            self.skipTest("Terminan paper ledger not importable "
                          "(set UNIFIED_TEST_TERMINAN_ROOT)")
        from terminan.paper_ledger import PaperReplayLedger

        for second_id in (1, 2):
            with self.subTest(second_id=second_id), tempfile.TemporaryDirectory() as tmp:
                state = Store([])
                scans = iter(([paper_row(1)], [paper_row(second_id)]))
                names = []

                def assert_paper_select(sql):
                    self.assertTrue(sql.startswith("SELECT id,"))
                    self.assertTrue(sql.endswith("FROM meta_analyse.paper_fills ORDER BY id"))

                @contextmanager
                def cursor(*, name):
                    names.append(name)
                    self.assertEqual(state.connection.statements,
                                     ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"])
                    result = Cursor(next(scans))
                    result.execute = assert_paper_select
                    yield result

                state.connection.cursor = cursor
                state.connection.execute = state.connection.statements.append
                path = Path(tmp) / "terminan.sqlite"
                ledger = PaperReplayLedger(path)

                if second_id == 1:
                    receipt = archive_paper_fills(state, ledger, "snapshot")
                    self.assertEqual(receipt, persisted_state_receipt(
                        Store([paper_row(1)]), "paper_fills"))
                    self.assertEqual(list(ledger.restore_meta_fills("snapshot"))[0][3:5],
                                     ["102.0000", "100.00"])
                else:
                    with self.assertRaisesRegex(ValueError, "receipt|digest"):
                        archive_paper_fills(state, ledger, "snapshot")
                    with closing(sqlite3.connect(path)) as connection:
                        self.assertIsNone(connection.execute(
                            "SELECT name FROM sqlite_schema WHERE name = 'meta_fill_archives'"
                        ).fetchone())
                self.assertEqual(len(names), 2)
                self.assertTrue(all(names))
                self.assertEqual(state.connect_calls, 1)


@unittest.skipUnless(os.environ.get("UNIFIED_TEST_META_PG_ADMIN_DSN"),
                     "Set UNIFIED_TEST_META_PG_ADMIN_DSN for disposable PostgreSQL integration")
class DisposablePostgresArchiveTests(unittest.TestCase):
    """Donor test_disposable_pg_archive_keeps_snapshot_across_concurrent_source_update."""

    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo

        if not load_terminan():
            self.skipTest("Terminan paper ledger not importable")
        admin = os.environ["UNIFIED_TEST_META_PG_ADMIN_DSN"]
        name = "uni_meta_retire_" + uuid.uuid4().hex
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))

        def drop():
            with psycopg.connect(admin, autocommit=True) as conn:
                conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
        self.addCleanup(drop)
        self.dsn = make_conninfo(admin, dbname=name)
        self.database = name
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA meta_analyse")
            conn.execute(
                "CREATE TABLE meta_analyse.paper_fills ("
                "id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, symbol TEXT NOT NULL, "
                "side TEXT NOT NULL, entry NUMERIC NOT NULL, exit NUMERIC NOT NULL, "
                "reason TEXT NOT NULL, gross NUMERIC NOT NULL, fees NUMERIC NOT NULL, "
                "net NUMERIC NOT NULL, exit_ts TIMESTAMPTZ NOT NULL)")

    def test_disposable_pg_archive_keeps_snapshot_across_concurrent_source_update(self):
        import psycopg
        from terminan.paper_ledger import PaperReplayLedger
        from unified_system.donor_retirement.pg_source import PostgresReadOnlySource

        timestamp = datetime(2026, 11, 19, 12, 0, 0, 123456, tzinfo=timezone.utc)
        with psycopg.connect(self.dsn, autocommit=True) as connection:
            connection.execute(
                "INSERT INTO meta_analyse.paper_fills "
                "(symbol,side,entry,exit,reason,gross,fees,net,exit_ts) "
                "VALUES ('BTCUSDT','short',102.0000,100.00,'target',1.23,0.10,1.13,%s)",
                (timestamp,),
            )
        source = PostgresReadOnlySource(self.dsn, self.database)
        expected = persisted_state_receipt(source, "paper_fills")
        ledger = PaperReplayLedger(self.tmp / "terminan.sqlite")
        dsn = self.dsn

        class ConcurrentUpdate:
            def import_meta_fills(self, source_id, rows, receipt):
                assert receipt == expected
                with psycopg.connect(dsn, autocommit=True) as writer:
                    writer.execute("UPDATE meta_analyse.paper_fills SET reason='concurrent-fixture'")
                return ledger.import_meta_fills(source_id, rows, receipt)

        self.assertEqual(archive_paper_fills(source, ConcurrentUpdate(), "snapshot"), expected)
        restored = PaperReplayLedger(self.tmp / "terminan.sqlite")
        self.assertEqual(list(restored.restore_meta_fills("snapshot")), [[
            1, "BTCUSDT", "short", "102.0000", "100.00", "target", "1.23", "0.10", "1.13",
            "2026-11-19T12:00:00.123456+00:00",
        ]])
        self.assertNotEqual(persisted_state_receipt(source, "paper_fills")["sha256"],
                            expected["sha256"])

    def test_source_session_is_read_only_and_wrong_database_refused(self):
        from unified_system.donor_retirement.pg_source import PostgresReadOnlySource

        with self.assertRaisesRegex(PermissionError, "UNEXPECTED_SOURCE_DATABASE"):
            PostgresReadOnlySource(self.dsn, "some_other_db").connect()
        raw = PostgresReadOnlySource(self.dsn, self.database).connect()
        with raw:
            import psycopg
            with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
                raw.execute("DELETE FROM meta_analyse.paper_fills")


class UniReadOnlyGuardTests(unittest.TestCase):
    """UNI negative tests: the tool cannot write the source schema."""

    WRITES = (
        "DROP TABLE meta_analyse.paper_fills",
        "DROP SCHEMA meta_analyse CASCADE",
        "DELETE FROM meta_analyse.paper_fills",
        "UPDATE meta_analyse.paper_fills SET reason='x'",
        "INSERT INTO meta_analyse.level_map VALUES (1,'A','s',1)",
        "TRUNCATE meta_analyse.candles",
        "ALTER TABLE meta_analyse.profiles ADD COLUMN x int",
        TABLES["paper_fills"].select_sql + "; DROP TABLE meta_analyse.paper_fills",
        "select id from meta_analyse.paper_fills order by id",
    )

    def test_write_statements_are_refused_before_reaching_the_source(self):
        source = SqliteMetaSource()
        source.insert("paper_fills", [paper_row(1)])
        before = source.snapshot()
        for statement in self.WRITES:
            with self.subTest(statement=statement):
                with self.assertRaisesRegex(PermissionError, "SOURCE_STATEMENT_REFUSED"):
                    check_statement(statement)
                with read_only_connect(source) as connection:
                    with self.assertRaisesRegex(PermissionError, "SOURCE_STATEMENT_REFUSED"):
                        connection.execute(statement)
                    with connection.cursor(name="probe") as cursor:
                        with self.assertRaisesRegex(PermissionError, "SOURCE_STATEMENT_REFUSED"):
                            cursor.execute(statement)
        self.assertEqual(source.snapshot(), before)
        self.assertEqual(source.statements, [])

    def test_allowlist_is_only_reads_of_the_mapped_schema(self):
        for statement in APPROVED_STATEMENTS:
            head = statement.split(" ", 1)[0]
            self.assertIn(head, ("SELECT", "SET"))
            if head == "SET":
                self.assertTrue(statement.endswith("READ ONLY"))
        selects = [s for s in APPROVED_STATEMENTS if " FROM meta_analyse." in s]
        self.assertEqual(len(selects), len(TABLES))

    def test_every_mapped_table_has_a_deterministic_receipt_over_sqlite_double(self):
        source = SqliteMetaSource()
        ts = datetime(2026, 11, 19, tzinfo=timezone.utc)
        source.insert("candles", [("BTCUSDT", "1m", ts, Decimal("1"), Decimal("2"),
                                   Decimal("0.5"), Decimal("1.5"), Decimal("10"), True)])
        source.insert("profiles", [("BTCUSDT", ts, Decimal("100"), Decimal("3"), Decimal("2"),
                                    Decimal("1"), {"100": "3", "b": [1, 2.5, None]}, "ok")])
        before = source.snapshot()
        for table in TABLES:
            with self.subTest(table=table):
                first = persisted_state_receipt(source, table)
                self.assertEqual(first, persisted_state_receipt(source, table))
                self.assertEqual(first["table"], table)
        self.assertEqual(source.snapshot(), before)
        self.assertTrue(all(s in APPROVED_STATEMENTS for s in source.statements))

    def test_boolean_and_json_only_in_their_typed_columns(self):
        ts = datetime(2026, 11, 19, tzinfo=timezone.utc)
        good = ("BTCUSDT", "1m", ts, Decimal("1"), Decimal("2"), Decimal("0.5"),
                Decimal("1.5"), Decimal("10"), True)
        persisted_state_receipt(Store([good]), "candles")
        with self.assertRaisesRegex(ValueError, "INVALID_ROW_VALUE"):
            persisted_state_receipt(Store([good[:-1] + (1,)]), "candles")
        with self.assertRaisesRegex(ValueError, "INVALID_ROW_VALUE"):
            persisted_state_receipt(Store([(True, "BTCUSDT", "s", 1)]), "level_map")
        with self.assertRaisesRegex(ValueError, "NONFINITE_PERSISTED_VALUE"):
            persisted_state_receipt(Store([("BTCUSDT", ts, Decimal("1"), Decimal("1"),
                                            Decimal("1"), Decimal("0"), {"x": float("inf")},
                                            "ok")]), "profiles")

    def test_paper_digest_matches_terminan_pinned_import_vector(self):
        # Terminan main 91c7f5e tests/test_meta_fill_migration.py pins this
        # digest (from Meta #81 c25fd2c) for its import_meta_fills contract.
        rows = [
            (1, "BTCUSDT", "short", Decimal("102.0000"), Decimal("100.00"), "target",
             Decimal("1.23"), Decimal("0.10"), Decimal("1.13"),
             datetime(2026, 11, 19, 0, 0, 0, 123456, tzinfo=timezone.utc)),
            (7, "BTCUSDT", "long", Decimal("98.00"), Decimal("95.00"), "stop",
             Decimal("-3.0"), Decimal("0.20"), Decimal("-3.20"),
             datetime(2026, 11, 19, 0, 1, tzinfo=timezone.utc)),
        ]
        receipt = persisted_state_receipt(Store(rows), "paper_fills")
        self.assertEqual(receipt["sha256"],
                         "5ecbdef3159f295330f024b6cbc7982acdb07aea61522d67c393104ca6d62770")
        self.assertEqual(receipt["row_count"], 2)
        self.assertEqual(json.loads(json.dumps(receipt)), receipt)

    def test_text_keys_use_binary_collation_matching_python_order(self):
        sql = TABLES["level_map"].select_sql
        self.assertTrue(sql.endswith('ORDER BY connection_id,symbol COLLATE "C",'
                                     'signature COLLATE "C"'))
        persisted_state_receipt(Store([(1, "BTCUSDT", "Z", 1), (1, "BTCUSDT", "a", 2)]),
                                "level_map")
        with self.assertRaisesRegex(ValueError, "INVALID_STATE_ORDER"):
            persisted_state_receipt(Store([(1, "BTCUSDT", "a", 1), (1, "BTCUSDT", "Z", 2)]),
                                    "level_map")


if __name__ == "__main__":
    unittest.main()
