"""uni.donor-retirement.meta-export.v1: deterministic, read-only, verified bundles.

Runs entirely on an in-memory SQLite double of the meta_analyse schema; no
PostgreSQL. Terminan delivery from a bundle runs only when Terminan's paper
ledger is importable (installed or UNIFIED_TEST_TERMINAN_ROOT).
"""
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from donor_retirement_doubles import SqliteMetaSource, load_terminan
from unified_system.donor_retirement.meta_export import (
    MANIFEST, MANIFEST_DIGEST, ExportError, export_meta_schema, import_paper_fills_to_terminan,
    read_table_rows, receiver_summary, table_file, verify_export_bundle,
)
from unified_system.donor_retirement.meta_tables import (
    EXPORT_CONTRACT, GRID, MATH, TABLES, TERMINAN, TERMINAN_META_FILLS, receiver_map,
)
from unified_system.donor_retirement.retirement_receipt import (
    APPROVED_STATEMENTS, persisted_state_receipt,
)

TS = datetime(2026, 11, 19, tzinfo=timezone.utc)


def populated(**kwargs):
    source = SqliteMetaSource(**kwargs)
    source.insert("candles", [
        ("BTCUSDT", "1m", TS, Decimal("100.5"), Decimal("101"), Decimal("99.9"),
         Decimal("100.75"), Decimal("12.5"), True),
        ("ETHUSDT", "1m", TS, Decimal("3000"), Decimal("3001"), Decimal("2999"),
         Decimal("3000.5"), Decimal("4"), False),
    ])
    source.insert("executions", [("BTCUSDT", "e-1", TS, TS, Decimal("100.5"),
                                  Decimal("0.01"), "Buy")])
    source.insert("data_gaps", [(1, "BTCUSDT", TS, "ws reconnect", False)])
    source.insert("orderbook_observations", [
        ("BTCUSDT", TS, 10, 1, TS, [["100.5", "1.2"]], [["100.6", "0.4"]])])
    source.insert("open_interest_samples", [("BTCUSDT", "5min", TS, Decimal("12345.6"), TS)])
    if "archive_sources" not in kwargs.get("skip", ()):
        source.insert("archive_sources", [(1, "bybit", "BTCUSDT", "https://example.invalid/a.csv.gz",
                                           "a" * 64, 10, 1, True, False, {"rows": 1}, TS)])
        source.insert("historical_trades", [("bybit", "BTCUSDT", "t-1", TS, Decimal("100"),
                                             Decimal("0.5"), "Sell", 1)])
        source.insert("archive_import_checkpoints", [(1, 1, "imported", TS)])
        source.insert("archive_coverage", [(1, TS, TS.replace(hour=1), False, [])])
    source.insert("profiles", [("BTCUSDT", TS, Decimal("100.5"), Decimal("12.5"),
                                Decimal("7"), Decimal("5.5"), {"100.5": "12.5"}, "complete")])
    source.insert("paper_fills", [
        (1, "BTCUSDT", "short", Decimal("102.0000"), Decimal("100.00"), "target",
         Decimal("1.23"), Decimal("0.10"), Decimal("1.13"), TS),
        (2, "BTCUSDT", "long", Decimal("98.00"), Decimal("95.00"), "stop",
         Decimal("-3.0"), Decimal("0.20"), Decimal("-3.20"), TS.replace(minute=1)),
    ])
    source.insert("level_map", [(1, "BTCUSDT", "meta_analyse:abc", 21)])
    source.insert("level_sync_journal", [(1, "BTCUSDT", "g1", "verified", "", TS)])
    source.insert("checkpoints", [("levels", "cursor-1", TS), ("trades", "cursor-9", None)])
    return source


def rewrite_manifest(root, change):
    manifest = json.loads((root / MANIFEST).read_bytes())
    change(manifest)
    raw = json.dumps(manifest, ensure_ascii=True, sort_keys=True,
                     separators=(",", ":")).encode() + b"\n"
    (root / MANIFEST).write_bytes(raw)
    (root / MANIFEST_DIGEST).write_bytes(sha256(raw).hexdigest().encode() + b"\n")


class MetaExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def export(self, source, name="bundle", **kwargs):
        return export_meta_schema(source, self.tmp / name, source_label="meta-install-1",
                                  **kwargs)

    def test_export_maps_every_table_to_one_receiver_and_matches_receipts(self):
        source = populated()
        before = source.snapshot()
        manifest = self.export(source)
        self.assertEqual(manifest["schema"], EXPORT_CONTRACT)
        self.assertIs(manifest["execution_authority"], False)
        self.assertIs(manifest["trading_authorized"], False)
        mapped = {entry["table"]: entry["receiver"] for entry in manifest["tables"]}
        self.assertEqual(set(mapped), set(TABLES))
        self.assertEqual(manifest["receivers"], receiver_map())
        for table in ("candles", "executions", "data_gaps", "orderbook_observations",
                      "open_interest_samples", "historical_trades", "archive_sources",
                      "archive_import_checkpoints", "archive_coverage"):
            self.assertEqual(mapped[table], GRID, table)
        self.assertEqual(mapped["profiles"], MATH)
        for table in ("paper_fills", "level_map", "level_sync_journal", "checkpoints"):
            self.assertEqual(mapped[table], TERMINAN, table)
        fills = next(e for e in manifest["tables"] if e["table"] == "paper_fills")
        self.assertEqual(fills["receiver_contract"], TERMINAN_META_FILLS)
        self.assertEqual(source.connect_calls, 1)  # one snapshot for all tables
        for entry in manifest["tables"]:
            receipt = persisted_state_receipt(source, entry["table"])
            self.assertEqual((entry["row_count"], entry["sha256"]),
                             (receipt["row_count"], receipt["sha256"]), entry["table"])
            self.assertTrue(entry["present"])
        self.assertEqual(fills["row_count"], 2)
        # Source untouched; only allowlisted read statements were issued.
        self.assertEqual(source.snapshot(), before)
        self.assertTrue(source.statements)
        self.assertTrue(all(s in APPROVED_STATEMENTS for s in source.statements))
        self.assertEqual(source.statements[0],
                         "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        summary = receiver_summary(manifest)
        self.assertEqual(sorted(summary), sorted([GRID, MATH, TERMINAN]))

    def test_export_is_byte_deterministic(self):
        first = self.export(populated(), "a")
        second = self.export(populated(), "b")
        self.assertEqual(first, second)
        files_a = sorted(p.relative_to(self.tmp / "a").as_posix()
                         for p in (self.tmp / "a").rglob("*") if p.is_file())
        files_b = sorted(p.relative_to(self.tmp / "b").as_posix()
                         for p in (self.tmp / "b").rglob("*") if p.is_file())
        self.assertEqual(files_a, files_b)
        for name in files_a:
            self.assertEqual((self.tmp / "a" / name).read_bytes(),
                             (self.tmp / "b" / name).read_bytes(), name)
        self.assertIn("tables/grid/candles.jsonl", files_a)
        self.assertIn("tables/math/profiles.jsonl", files_a)
        self.assertIn("tables/terminan/paper_fills.jsonl", files_a)

    def test_rows_are_readable_by_receivers_in_canonical_form(self):
        self.export(populated())
        rows = list(read_table_rows(self.tmp / "bundle", "paper_fills"))
        self.assertEqual(rows[0], [1, "BTCUSDT", "short", "102.0000", "100.00", "target",
                                   "1.23", "0.10", "1.13", "2026-11-19T00:00:00.000000+00:00"])
        profiles = list(read_table_rows(self.tmp / "bundle", "profiles"))
        self.assertEqual(profiles[0][6], {"100.5": "12.5"})
        candles = list(read_table_rows(self.tmp / "bundle", "candles"))
        self.assertEqual([row[8] for row in candles], [True, False])
        checkpoints = list(read_table_rows(self.tmp / "bundle", "checkpoints"))
        self.assertEqual(checkpoints[1], ["trades", "cursor-9", None])

    def test_missing_optional_tables_recorded_required_tables_refused(self):
        optional = ("archive_sources", "historical_trades", "archive_import_checkpoints",
                    "archive_coverage")
        manifest = self.export(populated(skip=optional))
        absent = {e["table"] for e in manifest["tables"] if not e["present"]}
        self.assertEqual(absent, set(optional))
        self.assertEqual(verify_export_bundle(self.tmp / "bundle"), manifest)
        with self.assertRaisesRegex(ExportError, "TABLE_ABSENT:historical_trades"):
            list(read_table_rows(self.tmp / "bundle", "historical_trades"))
        with self.assertRaisesRegex(ExportError, "MISSING_TABLE:archive_coverage"):
            self.export(populated(skip=optional), "strict", allow_missing_optional=False)
        with self.assertRaisesRegex(ExportError, "MISSING_TABLE:paper_fills"):
            self.export(SqliteMetaSource(skip=("paper_fills",)), "nofills")
        self.assertFalse((self.tmp / "nofills").exists())
        self.assertFalse((self.tmp / "nofills.partial").exists())

    def test_schema_drift_is_refused_before_any_row_is_read(self):
        drifts = {
            "added column": ("candles", lambda cols: cols + [("turnover", "numeric")]),
            "dropped column": ("paper_fills", lambda cols: cols[:-1]),
            "retyped column": ("level_map", lambda cols: [(n, "text") for n, _ in cols]),
            "renamed column": ("profiles", lambda cols: [("sym", cols[0][1])] + cols[1:]),
            "reordered": ("executions", lambda cols: list(reversed(cols))),
        }
        for label, (table, change) in drifts.items():
            with self.subTest(label):
                source = SqliteMetaSource(drift=(table, change))
                with self.assertRaisesRegex(ExportError, "SCHEMA_DRIFT:" + table):
                    self.export(source, "drift")
                self.assertFalse(any(" FROM meta_analyse." in s for s in source.statements))
                self.assertFalse((self.tmp / "drift").exists())
                self.assertFalse((self.tmp / "drift.partial").exists())

    def test_unmapped_table_in_source_schema_is_refused(self):
        with self.assertRaisesRegex(ExportError, "UNMAPPED_TABLE:user_settings"):
            self.export(SqliteMetaSource(extra_table="user_settings"))

    def test_digest_mismatch_and_tampering_are_detected(self):
        self.export(populated(), "golden")
        golden = self.tmp / "golden"

        def case(name, mutate, error):
            root = self.tmp / name
            shutil.copytree(golden, root)
            mutate(root)
            with self.assertRaisesRegex(ExportError, error):
                verify_export_bundle(root)

        fills = table_file("paper_fills")

        def edit_row(root):
            path = root / fills
            path.write_bytes(path.read_bytes().replace(b'"target"', b'"tarGet"'))

        case("row-edit", edit_row, "FILE_DIGEST_MISMATCH:paper_fills")

        def edit_row_and_file_digest(root):
            edit_row(root)
            new = sha256((root / fills).read_bytes()).hexdigest()
            rewrite_manifest(root, lambda m: next(
                e for e in m["tables"] if e["table"] == "paper_fills").update(file_sha256=new))

        case("row-and-file-digest", edit_row_and_file_digest, "ROW_DIGEST_MISMATCH:paper_fills")

        def drop_row(root):
            path = root / fills
            path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
            new = sha256(path.read_bytes()).hexdigest()
            rewrite_manifest(root, lambda m: next(
                e for e in m["tables"] if e["table"] == "paper_fills").update(file_sha256=new))

        case("drop-row", drop_row, "ROW_COUNT_MISMATCH:paper_fills")

        def manifest_edit(root):
            path = root / MANIFEST
            path.write_bytes(path.read_bytes().replace(b'"meta-install-1"', b'"meta-install-2"'))

        case("manifest-edit", manifest_edit, "MANIFEST_DIGEST_MISMATCH")
        case("reroute", lambda root: rewrite_manifest(root, lambda m: next(
            e for e in m["tables"] if e["table"] == "profiles").update(receiver="grid")),
            "MANIFEST_MAPPING_MISMATCH")
        case("drop-entry", lambda root: rewrite_manifest(
            root, lambda m: m["tables"].pop()), "MANIFEST_MAPPING_MISMATCH")
        case("authority", lambda root: rewrite_manifest(
            root, lambda m: m.update(trading_authorized=True)), "MANIFEST_MAPPING_MISMATCH")
        case("extra-file", lambda root: (root / "tables" / "notes.txt").write_text("x"),
             "UNEXPECTED_BUNDLE_FILE:tables/notes.txt")
        case("missing-file", lambda root: (root / fills).unlink(),
             "TABLE_FILE_MISSING:paper_fills")
        case("no-manifest", lambda root: (root / MANIFEST).unlink(), "MANIFEST_MISSING")

        def noncanonical(root):
            path = root / table_file("level_map")
            path.write_bytes(b'[1, "BTCUSDT", "meta_analyse:abc", 21]\n')
            new = sha256(path.read_bytes()).hexdigest()
            rewrite_manifest(root, lambda m: next(
                e for e in m["tables"] if e["table"] == "level_map").update(file_sha256=new))

        case("noncanonical", noncanonical, "NONCANONICAL_ROW:level_map")
        self.assertTrue(verify_export_bundle(golden))

    def test_existing_target_and_bad_label_are_refused_without_reading(self):
        source = populated()
        (self.tmp / "taken").mkdir()
        with self.assertRaisesRegex(ExportError, "TARGET_EXISTS"):
            self.export(source, "taken")
        with self.assertRaisesRegex(ExportError, "INVALID_SOURCE_LABEL"):
            export_meta_schema(source, self.tmp / "x", source_label="../etc")
        no_cluster = populated()
        no_cluster.expected_cluster = None
        with self.assertRaisesRegex(ValueError, "EXPECTED_CLUSTER_REQUIRED"):
            self.export(no_cluster, "y")
        self.assertEqual(source.connect_calls, 0)
        self.assertEqual(no_cluster.connect_calls, 0)

    def test_invalid_source_row_aborts_export_and_leaves_nothing(self):
        source = populated()
        source.db.execute("UPDATE meta_analyse.paper_fills SET exit_ts='2026-11-19T00:00:00' "
                          "WHERE id = 2")  # fixture setup: naive timestamp in the source
        before = source.snapshot()
        with self.assertRaisesRegex(ValueError, "NAIVE_PERSISTED_TIMESTAMP"):
            self.export(source)
        self.assertFalse((self.tmp / "bundle").exists())
        self.assertFalse((self.tmp / "bundle.partial").exists())
        self.assertEqual(source.snapshot(), before)

    def test_bundle_delivers_paper_fills_to_terminan_archive(self):
        if not load_terminan():
            self.skipTest("Terminan paper ledger not importable "
                          "(set UNIFIED_TEST_TERMINAN_ROOT)")
        from terminan.paper_ledger import PaperReplayLedger

        manifest = self.export(populated())
        ledger = PaperReplayLedger(self.tmp / "terminan.sqlite")
        result = import_paper_fills_to_terminan(self.tmp / "bundle", ledger, "meta-install-1")
        fills = next(e for e in manifest["tables"] if e["table"] == "paper_fills")
        self.assertEqual((result["row_count"], result["sha256"]),
                         (fills["row_count"], fills["sha256"]))
        restored = list(PaperReplayLedger(self.tmp / "terminan.sqlite")
                        .restore_meta_fills("meta-install-1"))
        self.assertEqual(restored, list(read_table_rows(self.tmp / "bundle", "paper_fills")))
        # Retry is idempotent; a tampered bundle never reaches Terminan.
        self.assertEqual(import_paper_fills_to_terminan(self.tmp / "bundle", ledger,
                                                        "meta-install-1"), result)
        path = self.tmp / "bundle" / table_file("paper_fills")
        path.write_bytes(path.read_bytes().replace(b'"stop"', b'"stoP"'))
        with self.assertRaisesRegex(ExportError, "FILE_DIGEST_MISMATCH"):
            import_paper_fills_to_terminan(self.tmp / "bundle", ledger, "meta-install-2")


class CliMapTests(unittest.TestCase):
    def test_map_command_needs_no_database(self):
        from unified_system.donor_retirement.__main__ import run

        mapping = run(["map"])
        self.assertEqual(mapping["paper_fills"]["receiver"], TERMINAN)
        self.assertEqual(mapping["profiles"]["receiver"], MATH)
        self.assertEqual(mapping["candles"]["receiver"], GRID)
        self.assertEqual(mapping["checkpoints"]["disposition"], "ARCHIVE_ONLY")
        self.assertEqual(mapping["_receivers"], receiver_map())

    def test_verify_command_round_trip(self):
        from unified_system.donor_retirement.__main__ import run

        with tempfile.TemporaryDirectory() as tmp:
            export_meta_schema(populated(), Path(tmp) / "b", source_label="cli")
            summary = run(["verify", str(Path(tmp) / "b")])
        self.assertEqual(summary["math"][0]["table"], "profiles")


if __name__ == "__main__":
    unittest.main()


class ReviewManifestTypeTests(unittest.TestCase):
    setUp = MetaExportTests.setUp
    export = MetaExportTests.export
    def test_review_manifest_bool_and_integer_are_distinct(self):
        self.export(populated())
        root = self.tmp / 'bundle'
        rewrite_manifest(root, lambda m: m.update(execution_authority=0))
        with self.assertRaises(ExportError):
            verify_export_bundle(root)
