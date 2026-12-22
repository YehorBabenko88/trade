"""Terminan receiver for Meta export v1 level tables (level_map,
level_sync_journal, checkpoints).

Bundles are written by the small writer below, which follows
uni.donor-retirement.meta-export.v1 directly (hashlib/json only); UNI code is
not imported.
"""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from unittest import mock

from terminan import meta_levels_import as mli
from terminan.companion.recovery import decide_recovery
from terminan.metascalp_levels import PREFIX, confirmed_owned_ids
from terminan.paper_ledger import ReplayConflict

SIG_A = "0123456789abcdef01234567"
SIG_B = "fedcba9876543210fedcba98"
ROWS = {
    "level_map": [[1, "BTCUSDT", SIG_A, 9001], [1, "BTCUSDT", SIG_B, 9002],
                  [2, "ETHUSDT", SIG_A, 77]],
    "level_sync_journal": [
        [1, "BTCUSDT", "a" * 64, "verified", "", "2026-11-19T00:00:00.123456+00:00"],
        [2, "ETHUSDT", "b" * 64, "failed", "RuntimeError",
         "2026-11-19T00:01:00.000000+00:00"]],
    "checkpoints": [["bybit:BTCUSDT:trades", "cursor-17", "2026-11-19T00:02:00.000000+00:00"],
                    ["bybit:ETHUSDT:trades", "cursor-3", None]],
    "paper_fills": [[1, "BTCUSDT", "short", "102.0000", "100.00", "target",
                     "1.23", "0.10", "1.13", "2026-11-19T00:00:00.123456+00:00"]],
    "candles": [["BTCUSDT", "1m", "2026-11-19T00:00:00.000000+00:00",
                 "1.0", "2.0", "0.5", "1.5", "10", True]],
    "orderbook_observations": [["BTCUSDT", "2026-11-19T00:00:00.000000+00:00", 5, 1,
                                "2026-11-19T00:00:00.100000+00:00",
                                [["1.0", "2"]], [["1.1", "3"]]]],
    "profiles": [["BTCUSDT", "2026-11-19T00:00:00.000000+00:00", "1.5", "10", "6", "4",
                  {"1.5": "10"}, "complete"]],
}
OPTIONAL_ABSENT = ("archive_coverage",)


def encode(row):
    return json.dumps(row, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode()


def row_digest(table, encoded_rows):
    digest = sha256(b"meta.persisted-state.digest.v1\0" + table.encode() + b"\0")
    for raw in encoded_rows:
        digest.update(len(raw).to_bytes(4, "big"))
        digest.update(raw)
    return digest.hexdigest()


def write_manifest(root, manifest):
    raw = encode(manifest) + b"\n"
    (root / "manifest.json").write_bytes(raw)
    (root / "manifest.json.sha256").write_bytes(sha256(raw).hexdigest().encode() + b"\n")


def write_bundle(root, rows=ROWS, label="meta-ls5-2026-12"):
    """Minimal independent v1 writer (layout, digests, manifest)."""
    root.mkdir()
    order = sorted(mli.TABLES, key=lambda name: (mli.TABLES[name][3], name))
    receivers = {"grid": [], "math": [], "terminan": []}
    entries = []
    for name in order:
        _, columns, order_by, receiver, contract, disposition, optional = mli.TABLES[name]
        receivers[receiver].append(name)
        entry = {"table": name, "receiver": receiver, "receiver_contract": contract,
                 "disposition": disposition, "optional": optional,
                 "columns": [list(column) for column in columns],
                 "order_by": list(order_by)}
        if name in OPTIONAL_ABSENT:
            entry.update(present=False, file=None, row_count=0, sha256=None,
                         file_sha256=None, file_bytes=0)
        else:
            encoded = [encode(row) for row in rows.get(name, [])]
            data = b"".join(raw + b"\n" for raw in encoded)
            relative = f"tables/{receiver}/{name}.jsonl"
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_bytes(data)
            entry.update(present=True, file=relative, row_count=len(encoded),
                         sha256=row_digest(name, encoded),
                         file_sha256=sha256(data).hexdigest(), file_bytes=len(data))
        entries.append(entry)
    manifest = {
        "schema": "uni.donor-retirement.meta-export.v1", "source_schema": "meta_analyse",
        "source_label": label, "digest_schema": "meta.persisted-state.digest.v1",
        "snapshot": "REPEATABLE_READ_READ_ONLY",
        "source_status": "UNVERIFIED_LOCAL_READBACK", "execution_authority": False,
        "trading_authorized": False, "receivers": receivers, "tables": entries,
    }
    write_manifest(root, manifest)
    return manifest


def reseal(root, table, rows):
    """Rewrite one table with consistent digests (a well-formed but different bundle)."""
    manifest = json.loads((root / "manifest.json").read_bytes())
    entry = next(entry for entry in manifest["tables"] if entry["table"] == table)
    encoded = [encode(row) for row in rows]
    data = b"".join(raw + b"\n" for raw in encoded)
    (root / entry["file"]).write_bytes(data)
    entry.update(row_count=len(encoded), sha256=row_digest(table, encoded),
                 file_sha256=sha256(data).hexdigest(), file_bytes=len(data))
    write_manifest(root, manifest)


class Base(unittest.TestCase):
    def setUp(self):
        case = tempfile.TemporaryDirectory()
        self.addCleanup(case.cleanup)
        self.tmp = Path(case.name)
        self.bundle = self.tmp / "bundle"
        self.manifest = write_bundle(self.bundle)
        self.store_path = self.tmp / "levels.sqlite3"
        self.store = mli.MetaLevelArchive(self.store_path)

    def assertCode(self, code, call, *args):
        with self.assertRaises(mli.MetaImportError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)

    def store_counts(self):
        with closing(sqlite3.connect(self.store_path)) as database:
            return tuple(database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("meta_level_imports", "meta_level_table_receipts",
                                       "meta_level_map", "meta_level_sync_journal",
                                       "meta_checkpoint_archive"))


class PinnedMapTests(unittest.TestCase):
    def test_owned_tables_match_donor_ddl(self):
        self.assertEqual(mli.TABLES["level_map"][1:], (
            (("connection_id", "integer"), ("symbol", "text"), ("signature", "text"),
             ("metascalp_id", "bigint")),
            ("connection_id", "symbol", "signature"), "terminan",
            "uni.donor-retirement.meta-export.v1", "INGEST", False))
        self.assertEqual(mli.TABLES["level_sync_journal"][1:3], (
            (("connection_id", "integer"), ("symbol", "text"), ("generation", "text"),
             ("state", "text"), ("detail", "text"),
             ("updated_at", "timestamp with time zone")),
            ("connection_id", "symbol")))
        self.assertEqual(mli.TABLES["checkpoints"][1:], (
            (("stream", "text"), ("cursor_value", "text"),
             ("updated_at", "timestamp with time zone")),
            ("stream",), "terminan", "uni.donor-retirement.meta-export.v1",
            "ARCHIVE_ONLY", False))
        self.assertEqual(len(mli.TABLES), 14)


class HappyPathTests(Base):
    def test_import_receipt_matches_manifest_and_seeds_ownership(self):
        receipt = self.store.import_bundle(self.bundle)
        self.assertEqual(receipt["schema"], "terminan.meta-levels-import-receipt.v1")
        self.assertEqual(receipt["source_id"], "meta-ls5-2026-12")
        self.assertEqual(receipt["manifest_sha256"], sha256(
            (self.bundle / "manifest.json").read_bytes()).hexdigest())
        self.assertIs(receipt["execution_authority"], False)
        self.assertIs(receipt["trading_authorized"], False)
        by_table = {entry["table"]: entry for entry in self.manifest["tables"]}
        self.assertEqual([item["table"] for item in receipt["tables"]],
                         ["level_map", "level_sync_journal", "checkpoints"])
        for item in receipt["tables"]:
            entry = by_table[item["table"]]
            for key in ("row_count", "sha256", "file_sha256", "disposition"):
                self.assertEqual(item[key], entry[key], (item["table"], key))
        self.assertEqual(self.store.receipt("meta-ls5-2026-12"), receipt)

        reopened = mli.MetaLevelArchive(self.store_path)
        ownership = reopened.level_ownership("meta-ls5-2026-12", 1, "BTCUSDT")
        self.assertEqual(dict(ownership), {SIG_A: 9001, SIG_B: 9002})
        with self.assertRaises(TypeError):
            ownership[SIG_A] = 1
        self.assertEqual(dict(reopened.level_ownership("meta-ls5-2026-12", 3, "X")), {})

        terminal = [{"id": 9001, "note": PREFIX + SIG_A, "price": "1"},
                    {"id": 5555, "note": PREFIX + SIG_B, "price": "1"},  # id moved
                    {"id": 9002, "note": "user line", "price": "1"}]
        self.assertEqual(confirmed_owned_ids(terminal, ownership), (9001,))

        record = reopened.sync_record("meta-ls5-2026-12", 1, "BTCUSDT")
        self.assertEqual((record.generation, record.state, record.detail),
                         ("a" * 64, "verified", ""))
        self.assertIsNone(reopened.sync_record("meta-ls5-2026-12", 9, "BTCUSDT"))
        decision = decide_recovery(record, history_verified=False,
                                   connection_verified=True, instrument_verified=True)
        self.assertFalse(decision.can_mutate_terminal)

    def test_explicit_source_id_and_unknown_source(self):
        receipt = self.store.import_bundle(self.bundle, "operator-retry-1")
        self.assertEqual(receipt["source_id"], "operator-retry-1")
        with self.assertRaises(KeyError):
            self.store.receipt("never-imported")
        self.assertCode("INVALID_SOURCE_ID", self.store.import_bundle, self.bundle, "bad id")

    def test_source_bundle_is_not_written(self):
        before = {path: path.read_bytes() for path in self.bundle.rglob("*") if path.is_file()}
        self.store.import_bundle(self.bundle)
        after = {path: path.read_bytes() for path in self.bundle.rglob("*") if path.is_file()}
        self.assertEqual(before, after)


class TamperTests(Base):
    def entry(self, table):
        return next(e for e in self.manifest["tables"] if e["table"] == table)

    def assertRefused(self, code):
        self.assertCode(code, mli.verify_meta_export, self.bundle)
        self.assertCode(code, self.store.import_bundle, self.bundle)
        self.assertEqual(self.store_counts(), (0, 0, 0, 0, 0))

    def test_manifest_digest(self):
        (self.bundle / "manifest.json.sha256").write_bytes(b"0" * 64 + b"\n")
        self.assertRefused("MANIFEST_DIGEST_MISMATCH")

    def test_file_digest(self):
        path = self.bundle / "tables/terminan/level_map.jsonl"
        path.write_bytes(path.read_bytes().replace(b"9001", b"9009"))
        self.assertRefused("FILE_DIGEST_MISMATCH:level_map")

    def test_file_digest_of_another_receivers_table(self):
        path = self.bundle / "tables/grid/candles.jsonl"
        path.write_bytes(path.read_bytes().replace(b'"10"', b'"11"'))
        self.assertRefused("FILE_DIGEST_MISMATCH:candles")

    def test_row_count_and_row_digest(self):
        manifest = json.loads((self.bundle / "manifest.json").read_bytes())
        next(e for e in manifest["tables"] if e["table"] == "checkpoints")["row_count"] = 3
        write_manifest(self.bundle, manifest)
        self.assertRefused("ROW_COUNT_MISMATCH:checkpoints")
        next(e for e in manifest["tables"] if e["table"] == "checkpoints")["row_count"] = 2
        next(e for e in manifest["tables"] if e["table"] == "level_sync_journal")[
            "sha256"] = "0" * 64
        write_manifest(self.bundle, manifest)
        self.assertRefused("ROW_DIGEST_MISMATCH:level_sync_journal")

    def test_noncanonical_row(self):
        reseal(self.bundle, "level_map", ROWS["level_map"])
        path = self.bundle / "tables/terminan/level_map.jsonl"
        data = path.read_bytes().replace(b"[1,", b"[1, ", 1)
        path.write_bytes(data)
        manifest = json.loads((self.bundle / "manifest.json").read_bytes())
        entry = next(e for e in manifest["tables"] if e["table"] == "level_map")
        entry["file_sha256"] = sha256(data).hexdigest()
        entry["file_bytes"] = len(data)
        write_manifest(self.bundle, manifest)
        self.assertRefused("NONCANONICAL_ROW:level_map")

    def test_invalid_owned_values_and_order(self):
        cases = {
            "INVALID_ROW_VALUE:level_map": ("level_map", [[1, "BTCUSDT", SIG_A, "9001"]]),
            "INVALID_ROW_VALUE:level_sync_journal": ("level_sync_journal", [
                [1, "BTCUSDT", "g", "done", "", "2026-11-19T00:00:00.000000+00:00"]]),
            "INVALID_ROW_VALUE:checkpoints": ("checkpoints", [
                ["s", "c", "2026-11-19T00:00:00+00:00"]]),
            "ROW_ORDER_MISMATCH:level_map": ("level_map", [
                [2, "BTCUSDT", SIG_A, 1], [1, "BTCUSDT", SIG_A, 2]]),
        }
        for code, (table, rows) in cases.items():
            with self.subTest(code=code):
                shutil.rmtree(self.bundle)
                write_bundle(self.bundle, dict(ROWS, **{table: rows}))
                self.assertRefused(code)

    def test_extra_file_symlink_and_missing_table(self):
        (self.bundle / "tables/terminan/notes.txt").write_text("x")
        self.assertRefused("UNEXPECTED_BUNDLE_FILE:tables/terminan/notes.txt")
        os.remove(self.bundle / "tables/terminan/notes.txt")
        os.remove(self.bundle / "tables/terminan/checkpoints.jsonl")
        self.assertRefused("TABLE_FILE_MISSING:checkpoints")

    def test_symlink_fixture_is_refused(self):
        try:
            os.symlink(self.bundle / "manifest.json", self.bundle / "link")
        except OSError as exc:
            if getattr(exc, 'winerror', None) == 1314:
                self.skipTest('Windows symlink fixture unavailable: WinError 1314')
            raise
        self.assertRefused("SYMLINK_IN_BUNDLE")
        os.remove(self.bundle / "link")

    def test_manifest_mapping(self):
        manifest = json.loads((self.bundle / "manifest.json").read_bytes())
        next(e for e in manifest["tables"] if e["table"] == "checkpoints")[
            "disposition"] = "INGEST"
        write_manifest(self.bundle, manifest)
        self.assertRefused("MANIFEST_MAPPING_MISMATCH")
        manifest["tables"].reverse()
        write_manifest(self.bundle, manifest)
        self.assertRefused("MANIFEST_MAPPING_MISMATCH")


class IdempotencyAndConflictTests(Base):
    def test_retry_is_idempotent(self):
        first = self.store.import_bundle(self.bundle)
        counts = self.store_counts()
        self.assertEqual(counts, (1, 3, 3, 2, 2))
        self.assertEqual(mli.MetaLevelArchive(self.store_path).import_bundle(self.bundle), first)
        self.assertEqual(self.store_counts(), counts)

    def test_conflicting_bundle_under_same_source_id_changes_nothing(self):
        first = self.store.import_bundle(self.bundle)
        counts = self.store_counts()
        reseal(self.bundle, "level_map", [[1, "BTCUSDT", SIG_A, 1234]])
        with self.assertRaises(ReplayConflict):
            self.store.import_bundle(self.bundle)
        self.assertEqual(self.store_counts(), counts)
        self.assertEqual(self.store.receipt("meta-ls5-2026-12"), first)
        self.assertEqual(dict(self.store.level_ownership("meta-ls5-2026-12", 1, "BTCUSDT")),
                         {SIG_A: 9001, SIG_B: 9002})

    def test_failure_after_partial_ingest_rolls_back_everything(self):
        original = mli._iter_rows

        def tampered(path, name, *, typed):
            # The checkpoints file changes after verification, mid-import.
            for encoded, row in original(path, name, typed=typed):
                if name == "checkpoints" and row[0] == "bybit:ETHUSDT:trades":
                    row = [row[0], "cursor-999", row[2]]
                    encoded = encode(row)
                yield encoded, row

        verified = mli.verify_meta_export(self.bundle)
        with mock.patch.object(mli, "verify_meta_export", return_value=verified), \
                mock.patch.object(mli, "_iter_rows", new=tampered):
            self.assertCode("BUNDLE_CHANGED_DURING_IMPORT:checkpoints",
                            self.store.import_bundle, self.bundle)
        self.assertEqual(self.store_counts(), (0, 0, 0, 0, 0))
        self.store.import_bundle(self.bundle)
        self.assertEqual(self.store_counts(), (1, 3, 3, 2, 2))

    def test_stored_rows_are_immutable_and_tamper_is_detected(self):
        self.store.import_bundle(self.bundle)
        with closing(sqlite3.connect(self.store_path)) as database:
            for statement in ("UPDATE meta_level_map SET metascalp_id = 1",
                              "DELETE FROM meta_checkpoint_archive",
                              "UPDATE meta_level_imports SET receipt = '{}'"):
                with self.subTest(statement=statement), self.assertRaises(
                        sqlite3.IntegrityError):
                    database.execute(statement)
            database.execute("DROP TRIGGER meta_level_map_no_update")
            database.execute("UPDATE meta_level_map SET metascalp_id = 1 WHERE ordinal = 1")
            database.commit()
        self.assertCode("STORE_INTEGRITY_FAILURE", self.store.receipt, "meta-ls5-2026-12")
        self.assertCode("STORE_INTEGRITY_FAILURE", self.store.level_ownership,
                        "meta-ls5-2026-12", 1, "BTCUSDT")

    def test_store_must_be_dedicated(self):
        other = self.tmp / "other.sqlite3"
        with closing(sqlite3.connect(other)) as database:
            database.execute("CREATE TABLE x (y)")
        self.assertCode("STORE_NOT_DEDICATED", mli.MetaLevelArchive, other)


class OwnershipBoundaryTests(Base):
    def test_non_terminan_tables_are_refused(self):
        for table in ("candles", "profiles", "executions", "paper_fills", "nope"):
            with self.subTest(table=table):
                self.assertCode("TABLE_NOT_OWNED:" + table, mli.read_owned_rows,
                                self.bundle, table)
        self.assertEqual(mli.read_owned_rows(self.bundle, "level_map"),
                         tuple(ROWS["level_map"]))
        self.store.import_bundle(self.bundle)
        with closing(sqlite3.connect(self.store_path)) as database:
            names = {row[0] for row in database.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table'")}
        self.assertEqual(names, {"meta_level_imports", "meta_level_table_receipts",
                                 "meta_level_map", "meta_level_sync_journal",
                                 "meta_checkpoint_archive"})

    def test_checkpoints_are_archive_only(self):
        receipt = self.store.import_bundle(self.bundle)
        self.assertEqual(
            next(item for item in receipt["tables"] if item["table"] == "checkpoints")[
                "disposition"], "ARCHIVE_ONLY")
        archived = self.store.archived_checkpoints("meta-ls5-2026-12")
        self.assertEqual(archived, tuple(tuple(row) for row in ROWS["checkpoints"]))
        self.assertIsInstance(archived, tuple)
        api = [name for name in dir(mli.MetaLevelArchive) if not name.startswith("_")]
        self.assertEqual(sorted(api), ["archived_checkpoints", "import_bundle",
                                       "level_ownership", "receipt", "sync_record"])
        self.assertFalse([name for name in dir(mli) if "resume" in name.lower()])
        with closing(sqlite3.connect(self.store_path)) as database:
            columns = [row[1] for row in database.execute(
                "PRAGMA table_info(meta_checkpoint_archive)")]
        self.assertEqual(columns, ["source_id", "ordinal", "row_json"])


class CliTests(Base):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_verify_import_receipt_and_error(self):
        code, out, _ = self.run_cli("verify", str(self.bundle))
        self.assertEqual((code, json.loads(out)["status"]), (0, "VERIFIED_NOT_IMPORTED"))
        code, out, _ = self.run_cli("import", str(self.bundle), "--store", str(self.store_path))
        self.assertEqual(code, 0)
        imported = json.loads(out)
        code, out, _ = self.run_cli("receipt", "--store", str(self.store_path),
                                    "--source-id", "meta-ls5-2026-12")
        self.assertEqual((code, json.loads(out)), (0, imported))
        (self.bundle / "manifest.json.sha256").write_bytes(b"x\n")
        code, out, err = self.run_cli("verify", str(self.bundle))
        self.assertEqual((code, out, err), (2, "", "ERROR MANIFEST_DIGEST_MISMATCH\n"))
        code, _, err = self.run_cli("receipt", "--store", str(self.tmp / "none.sqlite3"),
                                    "--source-id", "x")
        self.assertEqual((code, err), (2, "ERROR STORE_MISSING\n"))
        self.assertFalse((self.tmp / "none.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()


class ReviewManifestTypeTests(Base):
    def test_review_manifest_bool_and_integer_are_distinct(self):
        manifest = json.loads((self.bundle / 'manifest.json').read_bytes())
        manifest['execution_authority'] = 0
        write_manifest(self.bundle, manifest)
        with self.assertRaises(mli.MetaImportError):
            mli.verify_meta_export(self.bundle)


class ReviewStoredReceiptTests(Base):
    def test_review_receipt_cannot_claim_execution_authority(self):
        receipt = self.store.import_bundle(self.bundle)
        receipt['execution_authority'] = True
        with closing(sqlite3.connect(self.store_path)) as db:
            db.execute('DROP TRIGGER meta_level_imports_no_update')
            db.execute('UPDATE meta_level_imports SET receipt=?', (encode(receipt).decode(),))
            db.commit()
        self.assertCode('STORE_INTEGRITY_FAILURE', self.store.receipt, receipt['source_id'])


class ReviewBundleWriteBoundaryTests(Base):
    def test_review_store_cannot_be_created_inside_source_bundle(self):
        target = self.bundle / 'archive.sqlite'
        self.assertCode('STORE_INSIDE_BUNDLE', mli.MetaLevelArchive, target)
        self.assertFalse(target.exists())


class ReviewStoredFileDigestTests(Base):
    def test_review_receipt_file_digest_matches_stored_rows(self):
        receipt = self.store.import_bundle(self.bundle)
        receipt['tables'][0]['file_sha256'] = '0' * 64
        with closing(sqlite3.connect(self.store_path)) as db:
            db.execute('DROP TRIGGER meta_level_imports_no_update')
            db.execute('UPDATE meta_level_imports SET receipt=?', (encode(receipt).decode(),))
            db.commit()
        self.assertCode('STORE_INTEGRITY_FAILURE', self.store.receipt, receipt['source_id'])
