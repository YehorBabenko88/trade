"""Terminan receiver for the MetaScalp level tables of a retired Meta export.

Bundle contract: ``uni.donor-retirement.meta-export.v1`` (UNI
``docs/donor-retirement/meta-export-v1.md``). Terminan receives four tables;
this module handles three of them:

* ``level_map`` and ``level_sync_journal``: INGEST. Meta's MetaScalp level
  ownership index (``(connection_id, symbol, signature) -> metascalp_id``) and
  its per-symbol reconciliation journal. They become a read-only
  previous-state seed for :mod:`terminan.metascalp_levels`
  (:func:`~terminan.metascalp_levels.confirmed_owned_ids`) and for the
  companion's startup recovery (:class:`terminan.companion.sync_journal.SyncRecord`).
* ``checkpoints``: ARCHIVE_ONLY. Meta runtime stream cursors are kept, verified,
  for audit. Nothing in Terminan resumes them.

``paper_fills`` is not handled here: it goes to
``terminan.paper_ledger.PaperReplayLedger.import_meta_fills``. Grid and Math
tables are verified as part of the whole bundle but never read as data.

The whole bundle is verified independently (stdlib only, no UNI import)
before any row is used: manifest digest, file SHA256, donor
``meta.persisted-state.digest.v1`` row digests, row counts, canonical rows,
the manifest rebuilt from the pinned table map, and no extra files or
symlinks. Rows are then written in one SQLite transaction to a dedicated
local file. A retry with the same source ID and the same bundle returns the
stored receipt; a different bundle under the same source ID is refused. Any
failure rolls back the whole import. The source bundle is never written.

Pinned table map: UNI ``unified_system/donor_retirement/meta_tables.py``
(donor meta_analyse gpt/f-meta-artifact-guard-20261126 @ 902db7e DDL).

CLI::

    python -m terminan.meta_levels_import verify <bundle>
    python -m terminan.meta_levels_import import <bundle> --store <sqlite> [--source-id ID]
    python -m terminan.meta_levels_import receipt --store <sqlite> --source-id ID
"""
from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from types import MappingProxyType

from .paper_ledger import (
    ReplayConflict, _add_meta_row, _check_meta_timestamp, _meta_digest,
    _validate_meta_source, canonical_json,
)
from .companion.sync_journal import SyncRecord

BUNDLE_SCHEMA = "uni.donor-retirement.meta-export.v1"
DIGEST_SCHEMA = "meta.persisted-state.digest.v1"
RECEIPT_SCHEMA = "terminan.meta-levels-import-receipt.v1"
MANIFEST = "manifest.json"
MANIFEST_DIGEST = "manifest.json.sha256"
MAX_ROW_BYTES = 262_144
MAX_MANIFEST_BYTES = 1 << 20
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_APPLICATION_ID = 0x544D4C31  # TML1

TEXT, INTEGER, BIGINT = "text", "integer", "bigint"
NUMERIC, BOOLEAN, JSONB = "numeric", "boolean", "jsonb"
TIMESTAMPTZ = "timestamp with time zone"
_EXPORT = BUNDLE_SCHEMA
_FILLS = "terminan.paper_ledger.PaperReplayLedger.import_meta_fills"

# (table, columns, order_by, receiver, contract, disposition, optional), pinned.
_PINNED = (
    ("candles", (("symbol", TEXT), ("timeframe", TEXT), ("start_ts", TIMESTAMPTZ),
                 ("open", NUMERIC), ("high", NUMERIC), ("low", NUMERIC),
                 ("close", NUMERIC), ("volume", NUMERIC), ("complete", BOOLEAN)),
     ("symbol", "timeframe", "start_ts"), "grid", _EXPORT, "INGEST", False),
    ("executions", (("symbol", TEXT), ("execution_id", TEXT), ("exchange_ts", TIMESTAMPTZ),
                    ("received_ts", TIMESTAMPTZ), ("price", NUMERIC),
                    ("quantity", NUMERIC), ("taker_side", TEXT)),
     ("symbol", "execution_id"), "grid", _EXPORT, "INGEST", False),
    ("data_gaps", (("id", BIGINT), ("symbol", TEXT), ("detected_at", TIMESTAMPTZ),
                   ("reason", TEXT), ("resolved", BOOLEAN)),
     ("id",), "grid", _EXPORT, "INGEST", False),
    ("orderbook_observations", (("symbol", TEXT), ("exchange_ts", TIMESTAMPTZ),
                                ("update_id", BIGINT), ("sequence", BIGINT),
                                ("received_ts", TIMESTAMPTZ), ("bids", JSONB),
                                ("asks", JSONB)),
     ("symbol", "update_id", "sequence"), "grid", _EXPORT, "INGEST", False),
    ("open_interest_samples", (("symbol", TEXT), ("interval_name", TEXT),
                               ("exchange_ts", TIMESTAMPTZ), ("open_interest", NUMERIC),
                               ("received_ts", TIMESTAMPTZ)),
     ("symbol", "interval_name", "exchange_ts"), "grid", _EXPORT, "INGEST", False),
    ("archive_sources", (("id", BIGINT), ("venue", TEXT), ("symbol", TEXT),
                         ("source_url", TEXT), ("sha256", TEXT), ("byte_size", BIGINT),
                         ("receipt_rows", BIGINT), ("verified", BOOLEAN),
                         ("coverage_verified", BOOLEAN), ("verification", JSONB),
                         ("created_at", TIMESTAMPTZ)),
     ("id",), "grid", _EXPORT, "INGEST", True),
    ("historical_trades", (("venue", TEXT), ("symbol", TEXT), ("trade_id", TEXT),
                           ("trade_ts", TIMESTAMPTZ), ("price", NUMERIC),
                           ("quantity", NUMERIC), ("side", TEXT), ("source_id", BIGINT)),
     ("venue", "symbol", "trade_id"), "grid", _EXPORT, "INGEST", True),
    ("archive_import_checkpoints", (("source_id", BIGINT), ("committed_rows", BIGINT),
                                    ("status", TEXT), ("updated_at", TIMESTAMPTZ)),
     ("source_id",), "grid", _EXPORT, "INGEST", True),
    ("archive_coverage", (("source_id", BIGINT), ("start_ts", TIMESTAMPTZ),
                          ("end_ts", TIMESTAMPTZ), ("independent_verification", BOOLEAN),
                          ("missing_intervals", JSONB)),
     ("source_id", "start_ts", "end_ts"), "grid", _EXPORT, "INGEST", True),
    ("profiles", (("symbol", TEXT), ("start_ts", TIMESTAMPTZ), ("poc", NUMERIC),
                  ("volume", NUMERIC), ("buy_volume", NUMERIC), ("sell_volume", NUMERIC),
                  ("profile", JSONB), ("quality", TEXT)),
     ("symbol", "start_ts"), "math", _EXPORT, "INGEST", False),
    ("paper_fills", (("id", BIGINT), ("symbol", TEXT), ("side", TEXT), ("entry", NUMERIC),
                     ("exit", NUMERIC), ("reason", TEXT), ("gross", NUMERIC),
                     ("fees", NUMERIC), ("net", NUMERIC), ("exit_ts", TIMESTAMPTZ)),
     ("id",), "terminan", _FILLS, "INGEST", False),
    ("level_map", (("connection_id", INTEGER), ("symbol", TEXT), ("signature", TEXT),
                   ("metascalp_id", BIGINT)),
     ("connection_id", "symbol", "signature"), "terminan", _EXPORT, "INGEST", False),
    ("level_sync_journal", (("connection_id", INTEGER), ("symbol", TEXT),
                            ("generation", TEXT), ("state", TEXT), ("detail", TEXT),
                            ("updated_at", TIMESTAMPTZ)),
     ("connection_id", "symbol"), "terminan", _EXPORT, "INGEST", False),
    ("checkpoints", (("stream", TEXT), ("cursor_value", TEXT), ("updated_at", TIMESTAMPTZ)),
     ("stream",), "terminan", _EXPORT, "ARCHIVE_ONLY", False),
)
_RECEIVERS = ("grid", "math", "terminan")
TABLES = MappingProxyType({row[0]: row for row in _PINNED})
EXPORT_ORDER = tuple(sorted(TABLES, key=lambda name: (TABLES[name][3], name)))

# Tables this receiver reads as data, with their expected disposition.
OWNED_TABLES = MappingProxyType({
    "level_map": "INGEST",
    "level_sync_journal": "INGEST",
    "checkpoints": "ARCHIVE_ONLY",
})
# Donor DDL: every column of the owned tables is NOT NULL except this one.
_NULLABLE = frozenset({("checkpoints", "updated_at")})
_JOURNAL_STATES = frozenset({"pending", "verified", "failed"})
_INT_RANGE = {INTEGER: (-(2**31), 2**31), BIGINT: (-(2**63), 2**63)}


class MetaImportError(ValueError):
    """The bundle or the local store does not match the contract.

    ``code`` is the stable error code (``args[0]``).
    """

    @property
    def code(self):
        return self.args[0]


def table_file(table):
    return f"tables/{TABLES[table][3]}/{table}.jsonl"


def _manifest_bytes(value):
    return canonical_json(value) + b"\n"


def _entry(name, present, count, digest, file_sha, file_bytes):
    _, columns, order_by, receiver, contract, disposition, optional = TABLES[name]
    return {
        "table": name, "receiver": receiver, "receiver_contract": contract,
        "disposition": disposition, "optional": optional, "present": present,
        "columns": [list(column) for column in columns], "order_by": list(order_by),
        "file": table_file(name) if present else None, "row_count": count,
        "sha256": digest, "file_sha256": file_sha, "file_bytes": file_bytes,
    }


def _manifest(label, entries):
    receivers = {receiver: [] for receiver in _RECEIVERS}
    for name in EXPORT_ORDER:
        receivers[TABLES[name][3]].append(name)
    return {
        "schema": BUNDLE_SCHEMA, "source_schema": "meta_analyse", "source_label": label,
        "digest_schema": DIGEST_SCHEMA, "snapshot": "REPEATABLE_READ_READ_ONLY",
        "source_status": "UNVERIFIED_LOCAL_READBACK", "execution_authority": False,
        "trading_authorized": False, "receivers": receivers, "tables": entries,
    }


def _inventory(root):
    """All regular files under root (relative POSIX paths); refuse anything else."""
    if root.is_symlink() or not root.is_dir():
        raise MetaImportError("BUNDLE_NOT_A_DIRECTORY")
    found = set()
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(directory) / name
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                raise MetaImportError("SYMLINK_IN_BUNDLE")
            if stat.S_ISREG(mode):
                found.add(path.relative_to(root).as_posix())
            elif not stat.S_ISDIR(mode):
                raise MetaImportError("UNEXPECTED_BUNDLE_ENTRY")
    return found


def _typed_value(name, column, kind, value):
    if value is None:
        return (name, column) in _NULLABLE
    if kind == TEXT:
        return type(value) is str
    if kind in _INT_RANGE:
        low, high = _INT_RANGE[kind]
        return type(value) is int and low <= value < high
    if kind == TIMESTAMPTZ:
        if type(value) is not str:
            return False
        try:
            _check_meta_timestamp(value)
        except ValueError:
            return False
        return True
    return False  # owned tables use only the types above


def _check_owned_row(name, row):
    columns = TABLES[name][1]
    if not all(_typed_value(name, column, kind, value)
               for (column, kind), value in zip(columns, row)):
        raise MetaImportError("INVALID_ROW_VALUE:" + name)
    if name == "level_sync_journal" and row[3] not in _JOURNAL_STATES:
        raise MetaImportError("INVALID_ROW_VALUE:" + name)


def _iter_rows(path, name, *, typed):
    """Yield (encoded, row) for every canonical line of one table file."""
    columns, order_by = TABLES[name][1], TABLES[name][2]
    names = [column for column, _ in columns]
    key_index = [names.index(column) for column in order_by]
    previous = None
    with open(path, "rb") as stream:
        while line := stream.readline(MAX_ROW_BYTES + 2):
            if not line.endswith(b"\n") or len(line) > MAX_ROW_BYTES + 1:
                raise MetaImportError("INVALID_ROW_LINE:" + name)
            encoded = line[:-1]
            try:
                row = json.loads(encoded)
            except ValueError as exc:
                raise MetaImportError("INVALID_ROW_LINE:" + name) from exc
            if type(row) is not list or len(row) != len(columns):
                raise MetaImportError("INVALID_ROW_WIDTH:" + name)
            try:
                canonical = canonical_json(row)
            except ValueError as exc:
                raise MetaImportError("NONCANONICAL_ROW:" + name) from exc
            if canonical != encoded:
                raise MetaImportError("NONCANONICAL_ROW:" + name)
            if typed:
                _check_owned_row(name, row)
                key = tuple(row[index] for index in key_index)
                if previous is not None and not key > previous:
                    raise MetaImportError("ROW_ORDER_MISMATCH:" + name)
                previous = key
            yield encoded, row


def _digest_file(path, name, *, typed):
    digest, file_digest = _meta_digest(name), sha256()
    count = size = 0
    for encoded, _ in _iter_rows(path, name, typed=typed):
        count += 1
        size += len(encoded) + 1
        file_digest.update(encoded + b"\n")
        _add_meta_row(digest, encoded)
    return count, digest.hexdigest(), file_digest.hexdigest(), size


def verify_meta_export(root):
    """Independent full readback of a v1 bundle.

    Returns ``(manifest, manifest_sha256)`` or raises :class:`MetaImportError`.
    """
    root = Path(root)
    files = _inventory(root)
    if MANIFEST not in files or MANIFEST_DIGEST not in files:
        raise MetaImportError("MANIFEST_MISSING")
    with open(root / MANIFEST, "rb") as stream:
        raw = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise MetaImportError("INVALID_MANIFEST")
    manifest_sha256 = sha256(raw).hexdigest()
    if (root / MANIFEST_DIGEST).read_bytes() != manifest_sha256.encode() + b"\n":
        raise MetaImportError("MANIFEST_DIGEST_MISMATCH")
    try:
        manifest = json.loads(raw)
        if type(manifest) is not dict or _manifest_bytes(manifest) != raw:
            raise ValueError
    except ValueError as exc:
        raise MetaImportError("INVALID_MANIFEST") from exc
    label = manifest.get("source_label")
    if type(label) is not str or not _LABEL.fullmatch(label):
        raise MetaImportError("INVALID_MANIFEST")
    entries = manifest.get("tables")
    if type(entries) is not list or [
            entry.get("table") if type(entry) is dict else None
            for entry in entries] != list(EXPORT_ORDER):
        raise MetaImportError("MANIFEST_MAPPING_MISMATCH")
    expected_files = {MANIFEST, MANIFEST_DIGEST}
    rebuilt = []
    for entry in entries:
        name = entry["table"]
        present = entry.get("present")
        if type(present) is not bool or (not present and not TABLES[name][6]):
            raise MetaImportError("MISSING_TABLE:" + name)
        if not present:
            rebuilt.append(_entry(name, False, 0, None, None, 0))
            continue
        relative = table_file(name)
        expected_files.add(relative)
        if relative not in files:
            raise MetaImportError("TABLE_FILE_MISSING:" + name)
        count, digest, file_sha, size = _digest_file(
            root / relative, name, typed=name in OWNED_TABLES)
        if file_sha != entry.get("file_sha256"):
            raise MetaImportError("FILE_DIGEST_MISMATCH:" + name)
        if count != entry.get("row_count"):
            raise MetaImportError("ROW_COUNT_MISMATCH:" + name)
        if digest != entry.get("sha256"):
            raise MetaImportError("ROW_DIGEST_MISMATCH:" + name)
        rebuilt.append(_entry(name, True, count, digest, file_sha, size))
    if canonical_json(manifest) != canonical_json(_manifest(label, rebuilt)):
        raise MetaImportError("MANIFEST_MAPPING_MISMATCH")
    extra = sorted(files - expected_files)
    if extra:
        raise MetaImportError("UNEXPECTED_BUNDLE_FILE:" + ",".join(extra))
    return manifest, manifest_sha256


def _owned_entry(manifest, table):
    if table not in OWNED_TABLES:
        # paper_fills: PaperReplayLedger.import_meta_fills; Grid/Math: not Terminan's.
        raise MetaImportError("TABLE_NOT_OWNED:" + table)
    entry = next(entry for entry in manifest["tables"] if entry["table"] == table)
    if (entry["receiver"] != "terminan" or entry["disposition"] != OWNED_TABLES[table]
            or entry["receiver_contract"] != BUNDLE_SCHEMA or not entry["present"]):
        raise MetaImportError("MANIFEST_MAPPING_MISMATCH")
    return entry


def read_owned_rows(root, table):
    """Verify the whole bundle, then return the rows of one Terminan-owned table.

    Any other table (Grid, Math, or ``paper_fills``) is refused with
    ``TABLE_NOT_OWNED:<table>`` before the bundle is opened.
    """
    if table not in OWNED_TABLES:
        raise MetaImportError("TABLE_NOT_OWNED:" + str(table))
    manifest, _ = verify_meta_export(root)
    entry = _owned_entry(manifest, table)
    rows = tuple(row for _, row in _iter_rows(Path(root) / entry["file"], table, typed=True))
    return rows


def build_receipt(source_id, manifest, manifest_sha256):
    tables = []
    for table in OWNED_TABLES:
        entry = _owned_entry(manifest, table)
        tables.append({key: entry[key] for key in (
            "table", "disposition", "receiver_contract", "row_count", "sha256",
            "file_sha256")})
    return {
        "schema": RECEIPT_SCHEMA, "source_id": source_id,
        "source_label": manifest["source_label"], "bundle_schema": BUNDLE_SCHEMA,
        "manifest_sha256": manifest_sha256, "digest_schema": DIGEST_SCHEMA,
        "status": "ACCEPTED", "source_status": "UNVERIFIED_LOCAL_READBACK",
        "execution_authority": False, "trading_authorized": False, "tables": tables,
    }


_DDL = (
    "CREATE TABLE meta_level_imports (source_id TEXT PRIMARY KEY NOT NULL, "
    "manifest_sha256 TEXT NOT NULL, receipt TEXT NOT NULL)",
    "CREATE TABLE meta_level_table_receipts (source_id TEXT NOT NULL, "
    "table_name TEXT NOT NULL, row_count INTEGER NOT NULL, sha256 TEXT NOT NULL, "
    "PRIMARY KEY (source_id, table_name))",
    "CREATE TABLE meta_level_map (source_id TEXT NOT NULL, ordinal INTEGER NOT NULL, "
    "connection_id INTEGER NOT NULL, symbol TEXT NOT NULL, signature TEXT NOT NULL, "
    "metascalp_id INTEGER NOT NULL, row_json BLOB NOT NULL, "
    "PRIMARY KEY (source_id, ordinal), UNIQUE (source_id, connection_id, symbol, signature))",
    "CREATE TABLE meta_level_sync_journal (source_id TEXT NOT NULL, "
    "ordinal INTEGER NOT NULL, connection_id INTEGER NOT NULL, symbol TEXT NOT NULL, "
    "generation TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL, "
    "updated_at TEXT NOT NULL, row_json BLOB NOT NULL, PRIMARY KEY (source_id, ordinal), "
    "UNIQUE (source_id, connection_id, symbol))",
    # ARCHIVE_ONLY: raw verified rows, no structured cursor columns to resume from.
    "CREATE TABLE meta_checkpoint_archive (source_id TEXT NOT NULL, "
    "ordinal INTEGER NOT NULL, row_json BLOB NOT NULL, PRIMARY KEY (source_id, ordinal))",
)
_STORE_TABLES = {
    "level_map": "meta_level_map",
    "level_sync_journal": "meta_level_sync_journal",
    "checkpoints": "meta_checkpoint_archive",
}
_IMMUTABLE = ("meta_level_imports", "meta_level_table_receipts", *_STORE_TABLES.values())


class MetaLevelArchive:
    """Dedicated local SQLite store for imported Meta level tables (append-only)."""

    def __init__(self, path):
        self.path = Path(path)
        if self.path.is_symlink():
            raise MetaImportError("STORE_IS_SYMLINK")
        for parent in self.path.resolve().parents:
            if (parent / MANIFEST).is_file() and (parent / MANIFEST_DIGEST).is_file():
                raise MetaImportError("STORE_INSIDE_BUNDLE")
        with closing(self._connect()) as database:
            if self._application_id(database) == _APPLICATION_ID:
                return
            database.execute("BEGIN IMMEDIATE")
            try:
                application_id = self._application_id(database)
                if application_id != _APPLICATION_ID:
                    if application_id or database.execute(
                            "SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                        raise MetaImportError("STORE_NOT_DEDICATED")
                    for statement in _DDL:
                        database.execute(statement)
                    for table in _IMMUTABLE:
                        for action in ("UPDATE", "DELETE"):
                            database.execute(
                                f"CREATE TRIGGER {table}_no_{action.lower()} BEFORE {action} "
                                f"ON {table} BEGIN SELECT RAISE(ABORT, "
                                f"'immutable Meta import'); END")
                    database.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
                database.execute("COMMIT")
            except BaseException:
                database.execute("ROLLBACK")
                raise

    def _connect(self, *, read_only=False):
        database = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        if read_only:
            database.execute("PRAGMA query_only = ON")
        else:
            database.execute("PRAGMA synchronous = FULL")
        return database

    @staticmethod
    def _application_id(database):
        return database.execute("PRAGMA application_id").fetchone()[0]

    def _read_transaction(self):
        database = self._connect(read_only=True)
        database.execute("BEGIN")
        if self._application_id(database) != _APPLICATION_ID:
            database.close()
            raise MetaImportError("STORE_NOT_DEDICATED")
        return database

    def import_bundle(self, root, source_id=None):
        """Verify the whole bundle, then ingest level_map, level_sync_journal
        and (archive-only) checkpoints in one transaction.

        ``source_id`` defaults to the manifest ``source_label``. Returns the
        ``terminan.meta-levels-import-receipt.v1`` receipt.
        """
        root = Path(root)
        if self.path.resolve().is_relative_to(root.resolve()):
            raise MetaImportError("STORE_INSIDE_BUNDLE")
        manifest, manifest_sha256 = verify_meta_export(root)
        if source_id is None:
            source_id = manifest["source_label"]
        try:
            _validate_meta_source(source_id)
        except ValueError as exc:
            raise MetaImportError("INVALID_SOURCE_ID") from exc
        receipt = build_receipt(source_id, manifest, manifest_sha256)
        with closing(self._connect()) as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                if self._application_id(database) != _APPLICATION_ID:
                    raise MetaImportError("STORE_NOT_DEDICATED")
                stored = database.execute(
                    "SELECT manifest_sha256 FROM meta_level_imports WHERE source_id = ?",
                    (source_id,)).fetchone()
                if stored is not None:
                    if stored[0] != manifest_sha256:
                        raise ReplayConflict(
                            "SOURCE_ID_CONFLICT: source ID already bound to another bundle")
                    result = self._verified_receipt(database, source_id)
                    database.execute("ROLLBACK")
                    return result
                for item in receipt["tables"]:
                    self._ingest(database, root, source_id, item)
                database.execute(
                    "INSERT INTO meta_level_imports VALUES (?, ?, ?)",
                    (source_id, manifest_sha256, canonical_json(receipt).decode("ascii")))
                result = self._verified_receipt(database, source_id)
                database.execute("COMMIT")
                return result
            except BaseException:
                if database.in_transaction:
                    database.execute("ROLLBACK")
                raise

    @staticmethod
    def _ingest(database, root, source_id, item):
        table = item["table"]
        digest = _meta_digest(table)
        count = 0
        for count, (encoded, row) in enumerate(
                _iter_rows(root / table_file(table), table, typed=True), 1):
            _add_meta_row(digest, encoded)
            if table == "level_map":
                database.execute("INSERT INTO meta_level_map VALUES (?, ?, ?, ?, ?, ?, ?)",
                                 (source_id, count, *row, encoded))
            elif table == "level_sync_journal":
                database.execute(
                    "INSERT INTO meta_level_sync_journal VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (source_id, count, *row, encoded))
            else:
                database.execute("INSERT INTO meta_checkpoint_archive VALUES (?, ?, ?)",
                                 (source_id, count, encoded))
        # The files are read again inside the transaction; they must still be
        # the verified ones.
        if (count, digest.hexdigest()) != (item["row_count"], item["sha256"]):
            raise MetaImportError("BUNDLE_CHANGED_DURING_IMPORT:" + table)
        database.execute("INSERT INTO meta_level_table_receipts VALUES (?, ?, ?, ?)",
                         (source_id, table, count, item["sha256"]))

    @staticmethod
    def _stored_rows(database, source_id, table):
        store = _STORE_TABLES[table]
        if table == "level_map":
            columns = "connection_id, symbol, signature, metascalp_id"
        elif table == "level_sync_journal":
            columns = "connection_id, symbol, generation, state, detail, updated_at"
        else:
            columns = ""
        select = "ordinal, row_json" + (", " + columns if columns else "")
        return database.execute(
            f"SELECT {select} FROM {store} WHERE source_id = ? ORDER BY ordinal",
            (source_id,))

    def _verified_receipt(self, database, source_id):
        """Recompute every stored table digest and return the stored receipt."""
        row = database.execute(
            "SELECT manifest_sha256, receipt FROM meta_level_imports WHERE source_id = ?",
            (source_id,)).fetchone()
        if row is None:
            raise KeyError(source_id)
        try:
            receipt = json.loads(row[1])
            if (receipt["schema"] != RECEIPT_SCHEMA or receipt["source_id"] != source_id
                    or receipt["manifest_sha256"] != row[0]
                    or [item["table"] for item in receipt["tables"]] != list(OWNED_TABLES)):
                raise ValueError
            label = receipt['source_label']
            if (type(label) is not str or not _LABEL.fullmatch(label)
                    or type(row[0]) is not str or not _HEX64.fullmatch(row[0])):
                raise ValueError
            entries = []
            for item in receipt["tables"]:
                if (type(item['row_count']) is not int or item['row_count'] < 0
                        or any(type(item[k]) is not str or not _HEX64.fullmatch(item[k])
                               for k in ('sha256', 'file_sha256'))):
                    raise ValueError
                entries.append(dict(item, receiver='terminan', present=True))
                self._verify_table(database, source_id, item)
            expected = build_receipt(source_id, {'source_label': label, 'tables': entries}, row[0])
            if canonical_json(expected).decode('ascii') != row[1]:
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise MetaImportError("STORE_INTEGRITY_FAILURE") from exc
        return receipt

    def _verify_table(self, database, source_id, item):
        table = item["table"]
        if database.execute(
                "SELECT row_count, sha256 FROM meta_level_table_receipts "
                "WHERE source_id = ? AND table_name = ?", (source_id, table)
        ).fetchone() != (item["row_count"], item["sha256"]):
            raise ValueError
        digest = _meta_digest(table)
        file_digest = sha256()
        total = 0
        for ordinal, raw, *columns in self._stored_rows(database, source_id, table):
            total += 1
            if ordinal != total or type(raw) is not bytes or len(raw) > MAX_ROW_BYTES:
                raise ValueError
            parsed = json.loads(raw)
            if type(parsed) is not list or len(parsed) != len(TABLES[table][1]):
                raise ValueError
            _check_owned_row(table, parsed)
            if canonical_json(parsed) != raw or (columns and canonical_json(columns) != raw):
                raise ValueError
            _add_meta_row(digest, raw)
            file_digest.update(raw + b'\n')
        if (total, digest.hexdigest()) != (item["row_count"], item["sha256"]):
            raise ValueError
        if file_digest.hexdigest() != item['file_sha256']:
            raise ValueError

    # -- read-only API -----------------------------------------------------

    def receipt(self, source_id):
        """Return the verified acceptance receipt of one import."""
        with closing(self._read_transaction()) as database:
            return self._verified_receipt(database, source_id)

    def level_ownership(self, source_id, connection_id, symbol):
        """Imported Meta ``level_map`` for one terminal connection and symbol.

        Returns a read-only ``{signature: metascalp_id}`` mapping, the
        previous-state seed for
        :func:`terminan.metascalp_levels.confirmed_owned_ids`. It records
        what Meta once created; it is not the terminal's current state.
        """
        with closing(self._read_transaction()) as database:
            self._verified_receipt(database, source_id)
            rows = database.execute(
                "SELECT signature, metascalp_id FROM meta_level_map WHERE source_id = ? "
                "AND connection_id = ? AND symbol = ? ORDER BY ordinal",
                (source_id, connection_id, symbol)).fetchall()
        return MappingProxyType(dict(rows))

    def sync_record(self, source_id, connection_id, symbol):
        """Imported Meta ``level_sync_journal`` row as a companion ``SyncRecord``.

        For :func:`terminan.companion.recovery.decide_recovery` as the
        previous journal state. A Meta ``verified`` state still requires the
        companion to recompute levels from verified history before any
        terminal change.
        """
        with closing(self._read_transaction()) as database:
            self._verified_receipt(database, source_id)
            row = database.execute(
                "SELECT generation, state, detail FROM meta_level_sync_journal "
                "WHERE source_id = ? AND connection_id = ? AND symbol = ?",
                (source_id, connection_id, symbol)).fetchone()
        return SyncRecord(connection_id, symbol, *row) if row else None

    def archived_checkpoints(self, source_id):
        """ARCHIVE_ONLY: verified Meta stream cursors for audit, as a tuple of
        ``(stream, cursor_value, updated_at)`` tuples. Terminan never resumes them."""
        with closing(self._read_transaction()) as database:
            self._verified_receipt(database, source_id)
            raws = database.execute(
                "SELECT row_json FROM meta_checkpoint_archive WHERE source_id = ? "
                "ORDER BY ordinal", (source_id,)).fetchall()
        return tuple(tuple(json.loads(raw)) for (raw,) in raws)


def _print(value):
    sys.stdout.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m terminan.meta_levels_import",
        description="Verify and import Meta level tables from a "
                    "uni.donor-retirement.meta-export.v1 bundle.")
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("verify", help="verify the whole bundle")
    verify.add_argument("bundle")
    do_import = commands.add_parser("import", help="verify and ingest Terminan tables")
    do_import.add_argument("bundle")
    do_import.add_argument("--store", required=True)
    do_import.add_argument("--source-id")
    show = commands.add_parser("receipt", help="print a stored acceptance receipt")
    show.add_argument("--store", required=True)
    show.add_argument("--source-id", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            manifest, digest = verify_meta_export(args.bundle)
            _print(build_receipt(manifest["source_label"], manifest, digest)
                   | {"status": "VERIFIED_NOT_IMPORTED"})
        elif args.command == "import":
            _print(MetaLevelArchive(args.store).import_bundle(args.bundle, args.source_id))
        else:
            if not Path(args.store).is_file():
                raise MetaImportError("STORE_MISSING")
            _print(MetaLevelArchive(args.store).receipt(args.source_id))
    except KeyError:
        sys.stderr.write("ERROR SOURCE_ID_UNKNOWN\n")
        return 2
    except (MetaImportError, ReplayConflict, OSError) as exc:
        code = exc.args[0] if isinstance(exc, ValueError) else type(exc).__name__
        sys.stderr.write(f"ERROR {code}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
