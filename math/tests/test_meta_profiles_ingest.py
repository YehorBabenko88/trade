"""Math receiver for ``profiles`` of uni.donor-retirement.meta-export.v1.

Self-contained: bundles are built by the small spec writer below (not by UNI
code), from the contract in UNI docs/donor-retirement/meta-export-v1.md.
"""
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import math_research.meta_profiles_ingest as ingest
from math_research.meta_profiles_ingest import (
    EXPORT_ORDER, PINNED_TABLES, MetaBundleError, ingest_bundle, load_imported_profiles,
    read_profile_rows, store_receipts, verify_bundle,
)

PYTHON_DIR = Path(ingest.__file__).resolve().parents[1]


def enc(row):
    return json.dumps(row, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode()


def profile_row(symbol, minute, poc="100.6", quality="metascalp_aggregated",
                profile=None):
    return [symbol, f"2026-11-19T00:{minute:02d}:00.000000+00:00", poc, "4.75", "2.5", "2.25",
            profile or {"100.5": "1.75", "100.6": "3.0000"}, quality]


DEFAULT_PROFILES = [profile_row("BTCUSDT", 0), profile_row("BTCUSDT", 1, quality="gap"),
                    profile_row("ETHUSDT", 0, poc="1E-7", profile={"1E-7": "9", "2E-7": "1"})]
OTHER_ROWS = {
    "candles": [["BTCUSDT", "1m", "2026-11-19T00:00:00.000000+00:00", "100.5", "101",
                 "99.9", "100.75", "12.5", True]],
    "paper_fills": [[1, "BTCUSDT", "short", "102.0000", "100.00", "target", "1.23", "0.10",
                     "1.13", "2026-11-19T00:00:00.000000+00:00"]],
    "checkpoints": [["levels", "cursor-1", "2026-11-19T00:00:00.000000+00:00"]],
}


def write_bundle(root, *, profiles=None, label="meta-test-1", absent=(), extra_rows=None):
    """Minimal independent v1 writer following the spec text."""
    root = Path(root)
    root.mkdir(parents=True)
    rows_by_table = dict(OTHER_ROWS, **(extra_rows or {}))
    rows_by_table["profiles"] = DEFAULT_PROFILES if profiles is None else profiles
    entries = []
    for name in EXPORT_ORDER:
        _, columns, order_by, receiver, contract, disposition, optional = PINNED_TABLES[name]
        entry = {"table": name, "receiver": receiver, "receiver_contract": contract,
                 "disposition": disposition, "optional": optional,
                 "columns": [list(c) for c in columns], "order_by": list(order_by)}
        if name in absent:
            entry.update(present=False, file=None, row_count=0, sha256=None,
                         file_sha256=None, file_bytes=0)
            entries.append(entry)
            continue
        rel = f"tables/{receiver}/{name}.jsonl"
        lines = [enc(row) for row in rows_by_table.get(name, [])]
        data = b"".join(line + b"\n" for line in lines)
        digest = sha256(b"meta.persisted-state.digest.v1\0" + name.encode() + b"\0")
        for line in lines:
            digest.update(len(line).to_bytes(4, "big") + line)
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
        entry.update(present=True, file=rel, row_count=len(lines), sha256=digest.hexdigest(),
                     file_sha256=sha256(data).hexdigest(), file_bytes=len(data))
        entries.append(entry)
    receivers = {"grid": [], "math": [], "terminan": []}
    for name in EXPORT_ORDER:
        receivers[PINNED_TABLES[name][3]].append(name)
    manifest = {"schema": "uni.donor-retirement.meta-export.v1", "source_schema": "meta_analyse",
                "source_label": label, "digest_schema": "meta.persisted-state.digest.v1",
                "snapshot": "REPEATABLE_READ_READ_ONLY",
                "source_status": "UNVERIFIED_LOCAL_READBACK", "execution_authority": False,
                "trading_authorized": False, "receivers": receivers, "tables": entries}
    write_manifest(root, manifest)
    return manifest


def write_manifest(root, manifest):
    raw = enc(manifest) + b"\n"
    (Path(root) / "manifest.json").write_bytes(raw)
    (Path(root) / "manifest.json.sha256").write_bytes(sha256(raw).hexdigest().encode() + b"\n")


def manifest_of(root):
    return json.loads((Path(root) / "manifest.json").read_bytes())


def entry_of(manifest, table="profiles"):
    return next(e for e in manifest["tables"] if e["table"] == table)


def rewrite_profiles(root, lines):
    """Replace the profiles file and fix every digest, so only row checks can fail."""
    data = b"".join(line + b"\n" for line in lines)
    manifest = manifest_of(root)
    entry = entry_of(manifest)
    (Path(root) / entry["file"]).write_bytes(data)
    digest = sha256(b"meta.persisted-state.digest.v1\0profiles\0")
    for line in lines:
        digest.update(len(line).to_bytes(4, "big") + line)
    entry.update(row_count=len(lines), sha256=digest.hexdigest(),
                 file_sha256=sha256(data).hexdigest(), file_bytes=len(data))
    write_manifest(root, manifest)


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(Path(root).rglob("*")) if p.is_file()}


class MetaProfilesIngestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bundle = self.tmp / "bundle"
        self.manifest = write_bundle(self.bundle)
        self.store = self.tmp / "math-profiles.sqlite"

    def assertCode(self, code, fn, *args):
        with self.assertRaises(MetaBundleError) as caught:
            result = fn(*args)
            if hasattr(result, "__next__"):
                list(result)
        self.assertEqual(str(caught.exception), code)

    def store_rows(self):
        with closing(sqlite3.connect(self.store)) as connection:
            return (connection.execute("SELECT row_json FROM profiles ORDER BY 1").fetchall(),
                    connection.execute("SELECT manifest_sha256 FROM imports").fetchall())

    # ------------------------------------------------------------ happy path
    def test_happy_path_ingest_and_receipt_matches_manifest(self):
        before = snapshot(self.bundle)
        result = ingest_bundle(self.bundle, self.store)
        receipt, entry = result["receipt"], entry_of(self.manifest)
        raw = (self.bundle / "manifest.json").read_bytes()
        self.assertEqual(receipt["schema"], "math.meta-profiles-import-receipt.v1")
        self.assertEqual((receipt["table"], receipt["row_count"], receipt["sha256"],
                          receipt["file_sha256"]),
                         ("profiles", entry["row_count"], entry["sha256"], entry["file_sha256"]))
        self.assertEqual(receipt["manifest_sha256"], sha256(raw).hexdigest())
        self.assertEqual(receipt["source_label"], "meta-test-1")
        self.assertIs(receipt["execution_authority"], False)
        self.assertIs(receipt["trading_authorized"], False)
        self.assertEqual((result["inserted"], result["unchanged"]), (3, 0))
        self.assertEqual(store_receipts(self.store), [receipt])
        self.assertEqual(snapshot(self.bundle), before)  # never writes to the source
        rows, _ = self.store_rows()
        self.assertEqual(sorted(r for (r,) in rows),
                         sorted(enc(row).decode() for row in DEFAULT_PROFILES))

    def test_numerics_stay_exact_decimal_strings(self):
        ingest_bundle(self.bundle, self.store)
        with closing(sqlite3.connect(self.store)) as connection:
            values = connection.execute(
                "SELECT poc, volume, typeof(poc), profile FROM profiles "
                "WHERE symbol='BTCUSDT' ORDER BY start_ts").fetchall()
        self.assertEqual(values[0][:3], ("100.6", "4.75", "text"))
        self.assertEqual(json.loads(values[0][3]), {"100.5": "1.75", "100.6": "3.0000"})

    def test_read_profile_rows_returns_canonical_rows(self):
        self.assertEqual(list(read_profile_rows(self.bundle)), DEFAULT_PROFILES)

    def test_absent_optional_tables_and_empty_profiles_accepted(self):
        bundle = self.tmp / "older"
        write_bundle(bundle, profiles=[], absent=("archive_sources", "historical_trades",
                                                  "archive_import_checkpoints",
                                                  "archive_coverage"))
        result = ingest_bundle(bundle, self.store)
        self.assertEqual(result["receipt"]["row_count"], 0)
        self.assertEqual(result["receipt"]["sha256"],
                         sha256(b"meta.persisted-state.digest.v1\0profiles\0").hexdigest())

    # ------------------------------------------------------------ table ownership
    def test_other_tables_are_refused(self):
        for table in ("paper_fills", "candles", "checkpoints", "level_map"):
            with self.subTest(table=table):
                self.assertCode("TABLE_NOT_OWNED_BY_MATH:" + table, read_profile_rows,
                                self.bundle, table)
        self.assertCode("UNKNOWN_TABLE", read_profile_rows, self.bundle, "nope")

    def test_profiles_missing_is_refused(self):
        bundle = self.tmp / "noprof"
        write_bundle(bundle, absent=("profiles",))
        self.assertCode("MISSING_TABLE:profiles", verify_bundle, bundle)

    # ------------------------------------------------------------ tamper codes
    def test_manifest_digest_mismatch(self):
        path = self.bundle / "manifest.json.sha256"
        path.write_bytes(b"0" * 64 + b"\n")
        self.assertCode("MANIFEST_DIGEST_MISMATCH", ingest_bundle, self.bundle, self.store)
        self.assertFalse(self.store.exists())

    def test_manifest_missing(self):
        (self.bundle / "manifest.json").unlink()
        self.assertCode("MANIFEST_MISSING", verify_bundle, self.bundle)

    def test_noncanonical_manifest(self):
        raw = json.dumps(self.manifest, indent=1).encode() + b"\n"
        (self.bundle / "manifest.json").write_bytes(raw)
        (self.bundle / "manifest.json.sha256").write_bytes(
            sha256(raw).hexdigest().encode() + b"\n")
        self.assertCode("INVALID_MANIFEST", verify_bundle, self.bundle)

    def test_mapping_mismatch(self):
        cases = {
            "receiver": lambda m: entry_of(m).update(receiver="grid"),
            "columns": lambda m: entry_of(m)["columns"].reverse(),
            "order": lambda m: m["tables"].reverse(),
            "authority": lambda m: m.update(trading_authorized=True),
            "file_bytes": lambda m: entry_of(m).update(file_bytes=1),
        }
        for label, change in cases.items():
            with self.subTest(label=label):
                bundle = self.tmp / ("map-" + label)
                manifest = write_bundle(bundle)
                change(manifest)
                write_manifest(bundle, manifest)
                self.assertCode("MANIFEST_MAPPING_MISMATCH", verify_bundle, bundle)

    def test_unsupported_bundle_schema(self):
        self.manifest["schema"] = "uni.donor-retirement.meta-export.v2"
        write_manifest(self.bundle, self.manifest)
        self.assertCode("UNSUPPORTED_BUNDLE_SCHEMA", verify_bundle, self.bundle)

    def test_file_row_count_and_row_digest_mismatches(self):
        entry = entry_of(self.manifest)
        path = self.bundle / entry["file"]
        original = path.read_bytes()
        path.write_bytes(original.replace(b"BTCUSDT", b"BTCUSDX", 1))
        self.assertCode("FILE_DIGEST_MISMATCH:profiles", verify_bundle, self.bundle)
        path.write_bytes(original)
        for field, value, code in (("row_count", 4, "ROW_COUNT_MISMATCH:profiles"),
                                   ("sha256", "0" * 64, "ROW_DIGEST_MISMATCH:profiles")):
            with self.subTest(field=field):
                manifest = manifest_of(self.bundle)
                entry_of(manifest)[field] = value
                write_manifest(self.bundle, manifest)
                self.assertCode(code, verify_bundle, self.bundle)
                write_manifest(self.bundle, self.manifest)

    def test_other_receivers_tables_are_verified_too(self):
        path = self.bundle / "tables/terminan/paper_fills.jsonl"
        path.write_bytes(path.read_bytes().replace(b"102.0000", b"103.0000"))
        self.assertCode("FILE_DIGEST_MISMATCH:paper_fills", ingest_bundle, self.bundle,
                        self.store)

    def test_noncanonical_rows(self):
        bad = [b'["BTCUSDT", "2026-11-19T00:00:00.000000+00:00"]',
               enc(DEFAULT_PROFILES[0]).replace(b'{"100.5":"1.75","100.6":"3.0000"}',
                                                b'{"100.6":"3.0000","100.5":"1.75"}'),
               enc(DEFAULT_PROFILES[0]).replace(b'"4.75"', b'"\\u0034.75"')]
        for index, line in enumerate(bad):
            with self.subTest(index=index):
                rewrite_profiles(self.bundle, [line])
                code = "INVALID_ROW_WIDTH:profiles" if index == 0 else "NONCANONICAL_ROW:profiles"
                self.assertCode(code, verify_bundle, self.bundle)

    def test_nan_and_garbage_lines_refused(self):
        rewrite_profiles(self.bundle, [enc(DEFAULT_PROFILES[0]).replace(b'"4.75"', b"NaN")])
        self.assertCode("INVALID_ROW_LINE:profiles", verify_bundle, self.bundle)
        rewrite_profiles(self.bundle, [b"not json"])
        self.assertCode("INVALID_ROW_LINE:profiles", verify_bundle, self.bundle)

    def test_row_longer_than_limit_refused(self):
        big = profile_row("BTCUSDT", 0, quality="q" * ingest.MAX_ROW_BYTES)
        rewrite_profiles(self.bundle, [enc(big)])
        self.assertCode("INVALID_ROW_LINE:profiles", verify_bundle, self.bundle)

    def test_profile_row_types_are_enforced(self):
        cases = {
            "float numeric": profile_row("BTCUSDT", 0, poc=100.6),
            "non-canonical decimal": profile_row("BTCUSDT", 0, poc="100.60e0"),
            "infinity text": profile_row("BTCUSDT", 0, poc="Infinity"),
            "naive ts": ["BTCUSDT", "2026-11-19T00:00:00.000000", "1", "1", "1", "0",
                         {"1": "1"}, "gap"],
            "offset ts": ["BTCUSDT", "2026-11-19T00:00:00.000000+01:00", "1", "1", "1", "0",
                          {"1": "1"}, "gap"],
            "profile list": profile_row("BTCUSDT", 0, profile=[["1", "1"]]),
            "profile number": profile_row("BTCUSDT", 0, profile={"1": 1}),
            "null quality": profile_row("BTCUSDT", 0, quality=None),
            "empty symbol": profile_row("", 0),
        }
        for label, row in cases.items():
            with self.subTest(label=label):
                rewrite_profiles(self.bundle, [enc(row)])
                verify_bundle(self.bundle)  # generic checks pass; typed reader refuses
                self.assertCode("INVALID_PROFILE_ROW", read_profile_rows, self.bundle)
                self.assertCode("INVALID_PROFILE_ROW", ingest_bundle, self.bundle, self.store)
        rows, imports = self.store_rows()
        self.assertEqual((rows, imports), ([], []))

    def test_row_order_violation(self):
        rows = [DEFAULT_PROFILES[1], DEFAULT_PROFILES[0]]
        rewrite_profiles(self.bundle, [enc(r) for r in rows])
        self.assertCode("ROW_ORDER_VIOLATION:profiles", read_profile_rows, self.bundle)
        rewrite_profiles(self.bundle, [enc(DEFAULT_PROFILES[0])] * 2)
        self.assertCode("ROW_ORDER_VIOLATION:profiles", ingest_bundle, self.bundle, self.store)

    def test_extra_files_symlinks_and_missing_files(self):
        (self.bundle / "tables/math/notes.txt").write_bytes(b"x")
        self.assertCode("UNEXPECTED_BUNDLE_FILE:tables/math/notes.txt", verify_bundle,
                        self.bundle)
        (self.bundle / "tables/math/notes.txt").unlink()
        (self.bundle / "tables/math/profiles.jsonl").unlink()
        self.assertCode("TABLE_FILE_MISSING:profiles", verify_bundle, self.bundle)

    def test_symlink_bundle_fixtures_are_refused(self):
        try:
            os.symlink(self.tmp / "elsewhere", self.bundle / "tables/link")
        except OSError as exc:
            if getattr(exc, 'winerror', None) == 1314:
                self.skipTest('Windows symlink fixture unavailable: WinError 1314')
            raise
        self.assertCode("SYMLINK_IN_BUNDLE", verify_bundle, self.bundle)
        (self.bundle / "tables/link").unlink()
        os.symlink(self.bundle, self.tmp / "bundle-link")
        self.assertCode("BUNDLE_NOT_A_DIRECTORY", verify_bundle, self.tmp / "bundle-link")

    # ------------------------------------------------------------ idempotency / conflicts
    def test_reimport_same_bundle_is_idempotent(self):
        first = ingest_bundle(self.bundle, self.store)
        before = self.store_rows()
        second = ingest_bundle(self.bundle, self.store)
        self.assertEqual(first["receipt"], second["receipt"])
        self.assertTrue(second["already_imported"])
        self.assertEqual(self.store_rows(), before)
        self.assertEqual(len(store_receipts(self.store)), 1)

    def test_overlapping_identical_rows_from_another_bundle(self):
        ingest_bundle(self.bundle, self.store)
        other = self.tmp / "other"
        write_bundle(other, label="meta-test-2",
                     profiles=DEFAULT_PROFILES + [profile_row("XRPUSDT", 0)])
        result = ingest_bundle(other, self.store)
        self.assertEqual((result["inserted"], result["unchanged"]), (1, 3))
        self.assertEqual(len(store_receipts(self.store)), 2)

    def test_conflict_rolls_back_everything(self):
        ingest_bundle(self.bundle, self.store)
        before = self.store_rows()
        other = self.tmp / "conflict"
        # New rows first (key order), then a conflicting existing key.
        write_bundle(other, label="meta-test-3",
                     profiles=[profile_row("AAAUSDT", 0), profile_row("BTCUSDT", 0, poc="100.5")])
        self.assertCode("PROFILE_CONFLICT:BTCUSDT@2026-11-19T00:00:00.000000+00:00",
                        ingest_bundle, other, self.store)
        self.assertEqual(self.store_rows(), before)  # AAAUSDT not written, no receipt

    def test_bundle_changed_after_verification_rolls_back(self):
        original = ingest._profile_rows

        def drop_last(root):
            rows = list(original(root))
            yield from rows[:-1]

        ingest._profile_rows = drop_last
        self.addCleanup(setattr, ingest, "_profile_rows", original)
        self.assertCode("BUNDLE_CHANGED_DURING_INGEST", ingest_bundle, self.bundle, self.store)
        self.assertEqual(self.store_rows(), ([], []))

    def test_store_inside_bundle_refused(self):
        self.assertCode("STORE_INSIDE_BUNDLE", ingest_bundle, self.bundle,
                        self.bundle / "store.sqlite")
        self.assertFalse((self.bundle / "store.sqlite").exists())

    # ------------------------------------------------------------ domain objects
    def test_load_imported_profiles_as_math_domain_objects(self):
        ingest_bundle(self.bundle, self.store)
        loaded = load_imported_profiles(self.store)
        self.assertEqual([(p.symbol, p.quality) for p in loaded],
                         [("BTCUSDT", "metascalp_aggregated"), ("BTCUSDT", "gap"),
                          ("ETHUSDT", "metascalp_aggregated")])
        first = loaded[0]
        self.assertEqual(first.poc, Decimal("100.6"))
        self.assertEqual(first.profile, {Decimal("100.5"): Decimal("1.75"),
                                         Decimal("100.6"): Decimal("3.0000")})
        self.assertEqual(first.start_ts.isoformat(), "2026-11-19T00:00:00+00:00")
        self.assertTrue(all(p.poc_is_highest_volume_price() for p in loaded))
        self.assertEqual(len(load_imported_profiles(self.store, symbol="ETHUSDT")), 1)

    def test_inconsistent_poc_is_reported(self):
        bundle = self.tmp / "badpoc"
        write_bundle(bundle, profiles=[profile_row("BTCUSDT", 0, poc="100.5")])
        ingest_bundle(bundle, self.store)
        (profile,) = load_imported_profiles(self.store)
        self.assertFalse(profile.poc_is_highest_volume_price())

    # ------------------------------------------------------------ CLI
    def test_cli_verify_ingest_receipts(self):
        env = dict(os.environ, PYTHONPATH=str(PYTHON_DIR))
        run = lambda *args: subprocess.run(
            [sys.executable, "-m", "math_research.meta_profiles_ingest", *args],
            capture_output=True, text=True, env=env, cwd=self.tmp)
        verified = run("verify", str(self.bundle))
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertEqual(json.loads(verified.stdout)["status"], "VERIFIED")
        receipt_path = self.tmp / "receipt.json"
        done = run("ingest", str(self.bundle), "--store", str(self.store),
                   "--receipt", str(receipt_path))
        self.assertEqual(done.returncode, 0, done.stderr)
        receipt = json.loads(receipt_path.read_bytes())
        self.assertEqual(receipt, json.loads(done.stdout)["receipt"])
        self.assertEqual(receipt["sha256"], entry_of(self.manifest)["sha256"])
        listed = run("receipts", "--store", str(self.store))
        self.assertEqual(json.loads(listed.stdout), {"receipts": [receipt]})
        again = run("ingest", str(self.bundle), "--store", str(self.store),
                    "--receipt", str(receipt_path))
        self.assertEqual(again.returncode, 2)
        self.assertEqual(json.loads(again.stderr), {"error": "RECEIPT_TARGET_EXISTS"})
        (self.bundle / "manifest.json.sha256").write_bytes(b"0" * 64 + b"\n")
        refused = run("verify", str(self.bundle))
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(json.loads(refused.stderr), {"error": "MANIFEST_DIGEST_MISMATCH"})


if __name__ == "__main__":
    unittest.main()


class ReviewManifestTypeTests(unittest.TestCase):
    setUp = MetaProfilesIngestTests.setUp
    assertCode = MetaProfilesIngestTests.assertCode
    def test_review_manifest_bool_and_integer_are_distinct(self):
        manifest = manifest_of(self.bundle)
        manifest['execution_authority'] = 0
        write_manifest(self.bundle, manifest)
        self.assertCode('MANIFEST_MAPPING_MISMATCH', verify_bundle, self.bundle)


class ReviewStoredIntegrityTests(unittest.TestCase):
    setUp = MetaProfilesIngestTests.setUp

    def test_review_retry_refuses_deleted_stored_profile(self):
        ingest_bundle(self.bundle, self.store)
        with closing(sqlite3.connect(self.store)) as db:
            db.execute("BEGIN")
            db.execute("DELETE FROM profiles WHERE symbol='ETHUSDT'")
            db.commit()
        with self.assertRaises(MetaBundleError):
            ingest_bundle(self.bundle, self.store)

    def test_review_receipts_refuse_changed_stored_projection(self):
        ingest_bundle(self.bundle, self.store)
        with closing(sqlite3.connect(self.store)) as db:
            db.execute("BEGIN")
            db.execute("UPDATE profiles SET volume='999' WHERE symbol='ETHUSDT'")
            db.commit()
        with self.assertRaises(MetaBundleError):
            store_receipts(self.store)


class ReviewConnectionLifetimeTests(unittest.TestCase):
    setUp = MetaProfilesIngestTests.setUp

    def test_review_all_production_connections_are_closed(self):
        original = ingest._connect
        opened = []
        def tracked(path):
            db = original(path)
            opened.append(db)
            return db
        ingest._connect = tracked
        self.addCleanup(setattr, ingest, '_connect', original)
        ingest_bundle(self.bundle, self.store)
        ingest_bundle(self.bundle, self.store)
        store_receipts(self.store)
        load_imported_profiles(self.store)
        self.assertEqual(len(opened), 4)
        for db in opened:
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute('SELECT 1')
