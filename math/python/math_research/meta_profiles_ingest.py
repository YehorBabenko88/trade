"""Math receiver for the retired Meta ``profiles`` table.

Bundle contract: ``uni.donor-retirement.meta-export.v1`` (UNI
``docs/donor-retirement/meta-export-v1.md``). Math owns exactly one table of
that bundle, ``profiles``: the donor ``meta_analyse`` one-minute executed
volume profiles (``storage.Store.profile`` writes ``Minute.poc``,
``volume``, ``buy_volume``, ``sell_volume``, ``{str(price): str(volume)}`` and
the feed quality ``metascalp_aggregated`` or ``gap``).

This module is an independent implementation of the receiver side of the
file contract. It does not import UNI, Grid or Terminan code: the pinned
column map below is a copy of the versioned contract, and a bundle is only
accepted if the manifest rebuilt from that copy is identical.

Flow (fail closed, explicit error codes, never writes to the bundle):

1. :func:`verify_bundle` re-checks the whole bundle: manifest digest, canonical
   manifest, mapping rebuilt from the pinned map, every file digest, row count,
   ``meta.persisted-state.digest.v1`` row digest, canonical rows, and no
   symlinks or extra files.
2. :func:`read_profile_rows` yields the rows of ``profiles`` only; any other
   table is refused.
3. :func:`ingest_bundle` writes the rows into a Math-owned SQLite store in one
   transaction. Numerics stay exact decimal strings. A re-run of the same
   bundle is a no-op; a row whose key exists with different content refuses
   the whole import (``PROFILE_CONFLICT``) and nothing is written. The rows
   are re-digested while they are written and compared with the manifest
   before commit, so a bundle changed after verification is rolled back.
4. The acceptance receipt ``math.meta-profiles-import-receipt.v1`` records
   ``(table, row_count, sha256)`` plus the manifest SHA256, for the operator
   to compare with the manifest before retiring the source database.

The digests are local comparison evidence, not a signed attestation; the
imported rows grant no execution or trading authority.

CLI::

    python -m math_research.meta_profiles_ingest verify <bundle>
    python -m math_research.meta_profiles_ingest ingest <bundle> --store <db> [--receipt <file>]
    python -m math_research.meta_profiles_ingest receipts --store <db>
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys

BUNDLE_SCHEMA = "uni.donor-retirement.meta-export.v1"
DIGEST_SCHEMA = "meta.persisted-state.digest.v1"
RECEIPT_SCHEMA = "math.meta-profiles-import-receipt.v1"
STORE_SCHEMA = "math.meta-profiles-store.v1"
SOURCE_SCHEMA = "meta_analyse"
MANIFEST = "manifest.json"
MANIFEST_DIGEST = "manifest.json.sha256"
MATH = "math"
TABLE = "profiles"
MAX_ROW_BYTES = 262_144
MAX_MANIFEST_BYTES = 1 << 20
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\+00:00")

TEXT, INTEGER, BIGINT = "text", "integer", "bigint"
NUMERIC, BOOLEAN, JSONB = "numeric", "boolean", "jsonb"
TIMESTAMPTZ = "timestamp with time zone"

_EXPORT_CONTRACT = BUNDLE_SCHEMA
_TERMINAN_FILLS = "terminan.paper_ledger.PaperReplayLedger.import_meta_fills"

# Pinned copy of the v1 table map: (name, columns, order_by, receiver,
# contract, disposition, optional). Must stay byte-equivalent to the contract;
# a bundle whose manifest differs is refused with MANIFEST_MAPPING_MISMATCH.
_PINNED = (
    ("candles", (("symbol", TEXT), ("timeframe", TEXT), ("start_ts", TIMESTAMPTZ),
                 ("open", NUMERIC), ("high", NUMERIC), ("low", NUMERIC),
                 ("close", NUMERIC), ("volume", NUMERIC), ("complete", BOOLEAN)),
     ("symbol", "timeframe", "start_ts"), "grid", _EXPORT_CONTRACT, "INGEST", False),
    ("executions", (("symbol", TEXT), ("execution_id", TEXT), ("exchange_ts", TIMESTAMPTZ),
                    ("received_ts", TIMESTAMPTZ), ("price", NUMERIC),
                    ("quantity", NUMERIC), ("taker_side", TEXT)),
     ("symbol", "execution_id"), "grid", _EXPORT_CONTRACT, "INGEST", False),
    ("data_gaps", (("id", BIGINT), ("symbol", TEXT), ("detected_at", TIMESTAMPTZ),
                   ("reason", TEXT), ("resolved", BOOLEAN)),
     ("id",), "grid", _EXPORT_CONTRACT, "INGEST", False),
    ("orderbook_observations", (("symbol", TEXT), ("exchange_ts", TIMESTAMPTZ),
                                ("update_id", BIGINT), ("sequence", BIGINT),
                                ("received_ts", TIMESTAMPTZ), ("bids", JSONB),
                                ("asks", JSONB)),
     ("symbol", "update_id", "sequence"), "grid", _EXPORT_CONTRACT, "INGEST", False),
    ("open_interest_samples", (("symbol", TEXT), ("interval_name", TEXT),
                               ("exchange_ts", TIMESTAMPTZ), ("open_interest", NUMERIC),
                               ("received_ts", TIMESTAMPTZ)),
     ("symbol", "interval_name", "exchange_ts"), "grid", _EXPORT_CONTRACT, "INGEST", False),
    ("archive_sources", (("id", BIGINT), ("venue", TEXT), ("symbol", TEXT),
                         ("source_url", TEXT), ("sha256", TEXT), ("byte_size", BIGINT),
                         ("receipt_rows", BIGINT), ("verified", BOOLEAN),
                         ("coverage_verified", BOOLEAN), ("verification", JSONB),
                         ("created_at", TIMESTAMPTZ)),
     ("id",), "grid", _EXPORT_CONTRACT, "INGEST", True),
    ("historical_trades", (("venue", TEXT), ("symbol", TEXT), ("trade_id", TEXT),
                           ("trade_ts", TIMESTAMPTZ), ("price", NUMERIC),
                           ("quantity", NUMERIC), ("side", TEXT), ("source_id", BIGINT)),
     ("venue", "symbol", "trade_id"), "grid", _EXPORT_CONTRACT, "INGEST", True),
    ("archive_import_checkpoints", (("source_id", BIGINT), ("committed_rows", BIGINT),
                                    ("status", TEXT), ("updated_at", TIMESTAMPTZ)),
     ("source_id",), "grid", _EXPORT_CONTRACT, "INGEST", True),
    ("archive_coverage", (("source_id", BIGINT), ("start_ts", TIMESTAMPTZ),
                          ("end_ts", TIMESTAMPTZ), ("independent_verification", BOOLEAN),
                          ("missing_intervals", JSONB)),
     ("source_id", "start_ts", "end_ts"), "grid", _EXPORT_CONTRACT, "INGEST", True),
    ("profiles", (("symbol", TEXT), ("start_ts", TIMESTAMPTZ), ("poc", NUMERIC),
                  ("volume", NUMERIC), ("buy_volume", NUMERIC), ("sell_volume", NUMERIC),
                  ("profile", JSONB), ("quality", TEXT)),
     ("symbol", "start_ts"), MATH, _EXPORT_CONTRACT, "INGEST", False),
    ("paper_fills", (("id", BIGINT), ("symbol", TEXT), ("side", TEXT), ("entry", NUMERIC),
                     ("exit", NUMERIC), ("reason", TEXT), ("gross", NUMERIC),
                     ("fees", NUMERIC), ("net", NUMERIC), ("exit_ts", TIMESTAMPTZ)),
     ("id",), "terminan", _TERMINAN_FILLS, "INGEST", False),
    ("level_map", (("connection_id", INTEGER), ("symbol", TEXT), ("signature", TEXT),
                   ("metascalp_id", BIGINT)),
     ("connection_id", "symbol", "signature"), "terminan", _EXPORT_CONTRACT, "INGEST", False),
    ("level_sync_journal", (("connection_id", INTEGER), ("symbol", TEXT),
                            ("generation", TEXT), ("state", TEXT), ("detail", TEXT),
                            ("updated_at", TIMESTAMPTZ)),
     ("connection_id", "symbol"), "terminan", _EXPORT_CONTRACT, "INGEST", False),
    ("checkpoints", (("stream", TEXT), ("cursor_value", TEXT), ("updated_at", TIMESTAMPTZ)),
     ("stream",), "terminan", _EXPORT_CONTRACT, "ARCHIVE_ONLY", False),
)
PINNED_TABLES = {spec[0]: spec for spec in _PINNED}
RECEIVERS = ("grid", "math", "terminan")
EXPORT_ORDER = tuple(sorted(PINNED_TABLES, key=lambda name: (PINNED_TABLES[name][3], name)))
PROFILE_COLUMNS = tuple(name for name, _ in PINNED_TABLES[TABLE][1])


class MetaBundleError(ValueError):
    """The bundle, a row or the store violates the contract. ``str(exc)`` is the code."""


# ---------------------------------------------------------------- encoding

def canonical_json_bytes(value) -> bytes:
    """Canonical JSON as used by the bundle: ASCII, sorted keys, compact."""
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _reject_constant(_name):
    raise ValueError("non-finite JSON constant")


def _loads(raw):
    return json.loads(raw, parse_constant=_reject_constant)


def new_row_digest(table):
    return sha256(DIGEST_SCHEMA.encode() + b"\0" + table.encode() + b"\0")


def add_row(digest, encoded: bytes):
    digest.update(len(encoded).to_bytes(4, "big"))
    digest.update(encoded)


def table_file(name):
    return f"tables/{PINNED_TABLES[name][3]}/{name}.jsonl"


def _receiver_map():
    result = {receiver: [] for receiver in RECEIVERS}
    for name in EXPORT_ORDER:
        result[PINNED_TABLES[name][3]].append(name)
    return result


def _entry(name, present, count, digest, file_sha, file_bytes):
    _, columns, order_by, receiver, contract, disposition, optional = PINNED_TABLES[name]
    return {
        "table": name, "receiver": receiver, "receiver_contract": contract,
        "disposition": disposition, "optional": optional, "present": present,
        "columns": [list(column) for column in columns], "order_by": list(order_by),
        "file": table_file(name) if present else None, "row_count": count,
        "sha256": digest, "file_sha256": file_sha, "file_bytes": file_bytes,
    }


def _manifest(label, entries):
    return {
        "schema": BUNDLE_SCHEMA, "source_schema": SOURCE_SCHEMA, "source_label": label,
        "digest_schema": DIGEST_SCHEMA, "snapshot": "REPEATABLE_READ_READ_ONLY",
        "source_status": "UNVERIFIED_LOCAL_READBACK", "execution_authority": False,
        "trading_authorized": False, "receivers": _receiver_map(), "tables": entries,
    }


# ---------------------------------------------------------------- verification

def _bundle_files(root: Path):
    """Relative POSIX paths of all regular files; refuse symlinks and specials."""
    found = set()
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            path = Path(directory, name)
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                raise MetaBundleError("SYMLINK_IN_BUNDLE")
            if stat.S_ISREG(mode):
                found.add(path.relative_to(root).as_posix())
            elif not stat.S_ISDIR(mode):
                raise MetaBundleError("UNEXPECTED_BUNDLE_ENTRY")
    return found


def _check_row_line(name, line: bytes):
    if not line.endswith(b"\n") or len(line) > MAX_ROW_BYTES + 1:
        raise MetaBundleError("INVALID_ROW_LINE:" + name)
    encoded = line[:-1]
    try:
        row = _loads(encoded)
    except ValueError as exc:
        raise MetaBundleError("INVALID_ROW_LINE:" + name) from exc
    if type(row) is not list or len(row) != len(PINNED_TABLES[name][1]):
        raise MetaBundleError("INVALID_ROW_WIDTH:" + name)
    try:
        canonical = canonical_json_bytes(row)
    except ValueError as exc:
        raise MetaBundleError("NONCANONICAL_ROW:" + name) from exc
    if canonical != encoded:
        raise MetaBundleError("NONCANONICAL_ROW:" + name)
    return encoded, row


def _iter_lines(path: Path):
    mode = os.lstat(path).st_mode
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise MetaBundleError("SYMLINK_IN_BUNDLE" if stat.S_ISLNK(mode)
                              else "UNEXPECTED_BUNDLE_ENTRY")
    with open(path, "rb") as stream:
        while line := stream.readline(MAX_ROW_BYTES + 2):
            yield line


def _scan_table(root: Path, name: str):
    """Yield (encoded, row) of one table file; caller checks digests."""
    for line in _iter_lines(root / table_file(name)):
        yield _check_row_line(name, line)


def _read_manifest(root: Path):
    try:
        raw = (root / MANIFEST).read_bytes()
        recorded = (root / MANIFEST_DIGEST).read_bytes()
    except FileNotFoundError as exc:
        raise MetaBundleError("MANIFEST_MISSING") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise MetaBundleError("INVALID_MANIFEST")
    manifest_sha = sha256(raw).hexdigest()
    if recorded != manifest_sha.encode() + b"\n":
        raise MetaBundleError("MANIFEST_DIGEST_MISMATCH")
    try:
        manifest = _loads(raw)
    except ValueError as exc:
        raise MetaBundleError("INVALID_MANIFEST") from exc
    if type(manifest) is not dict or canonical_json_bytes(manifest) + b"\n" != raw:
        raise MetaBundleError("INVALID_MANIFEST")
    if manifest.get("schema") != BUNDLE_SCHEMA:
        raise MetaBundleError("UNSUPPORTED_BUNDLE_SCHEMA")
    label = manifest.get("source_label")
    if type(label) is not str or not _LABEL.fullmatch(label):
        raise MetaBundleError("INVALID_MANIFEST")
    return manifest, manifest_sha


def verify_bundle(root) -> dict:
    """Verify a whole v1 bundle. Return ``{"manifest", "manifest_sha256"}`` or raise."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise MetaBundleError("BUNDLE_NOT_A_DIRECTORY")
    files = _bundle_files(root)
    manifest, manifest_sha = _read_manifest(root)
    entries = manifest.get("tables")
    if type(entries) is not list or [e.get("table") if type(e) is dict else None
                                     for e in entries] != list(EXPORT_ORDER):
        raise MetaBundleError("MANIFEST_MAPPING_MISMATCH")
    expected_files = {MANIFEST, MANIFEST_DIGEST}
    rebuilt = []
    for entry in entries:
        name = entry["table"]
        present = entry.get("present")
        if type(present) is not bool or (not present and not PINNED_TABLES[name][6]):
            raise MetaBundleError("MISSING_TABLE:" + name)
        if not present:
            rebuilt.append(_entry(name, False, 0, None, None, 0))
            continue
        expected_files.add(table_file(name))
        if table_file(name) not in files:
            raise MetaBundleError("TABLE_FILE_MISSING:" + name)
        file_digest, digest = sha256(), new_row_digest(name)
        count = size = 0
        for encoded, _ in _scan_table(root, name):
            count += 1
            size += len(encoded) + 1
            file_digest.update(encoded + b"\n")
            add_row(digest, encoded)
        if file_digest.hexdigest() != entry.get("file_sha256"):
            raise MetaBundleError("FILE_DIGEST_MISMATCH:" + name)
        if count != entry.get("row_count"):
            raise MetaBundleError("ROW_COUNT_MISMATCH:" + name)
        if digest.hexdigest() != entry.get("sha256"):
            raise MetaBundleError("ROW_DIGEST_MISMATCH:" + name)
        rebuilt.append(_entry(name, True, count, digest.hexdigest(),
                              file_digest.hexdigest(), size))
    if canonical_json_bytes(manifest) != canonical_json_bytes(_manifest(manifest["source_label"], rebuilt)):
        raise MetaBundleError("MANIFEST_MAPPING_MISMATCH")
    extra = sorted(files - expected_files)
    if extra:
        raise MetaBundleError("UNEXPECTED_BUNDLE_FILE:" + ",".join(extra))
    return {"manifest": manifest, "manifest_sha256": manifest_sha}


def _profiles_entry(manifest):
    return next(entry for entry in manifest["tables"] if entry["table"] == TABLE)


# ---------------------------------------------------------------- profiles rows

def _decimal_text(value, *, code):
    if type(value) is not str or not value or len(value) > 128:
        raise MetaBundleError(code)
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise MetaBundleError(code) from exc
    if not number.is_finite() or str(number) != value:
        raise MetaBundleError(code)
    return number


def _check_profile_row(row):
    """Type-check one ``profiles`` row against the pinned donor DDL (all NOT NULL)."""
    code = "INVALID_PROFILE_ROW"
    symbol, start_ts, poc, volume, buy, sell, profile, quality = row
    if type(symbol) is not str or not symbol or type(quality) is not str or not quality:
        raise MetaBundleError(code)
    if type(start_ts) is not str or not _TS.fullmatch(start_ts):
        raise MetaBundleError(code)
    try:
        parsed = datetime.fromisoformat(start_ts)
    except ValueError as exc:
        raise MetaBundleError(code) from exc
    if parsed.astimezone(timezone.utc).isoformat(timespec="microseconds") != start_ts:
        raise MetaBundleError(code)
    for value in (poc, volume, buy, sell):
        _decimal_text(value, code=code)
    if type(profile) is not dict:
        raise MetaBundleError(code)
    for price, amount in profile.items():
        _decimal_text(price, code=code)
        _decimal_text(amount, code=code)
    return (symbol, start_ts)


def _profile_rows(root: Path):
    """(encoded, row) of ``profiles`` in strict primary-key order, type-checked."""
    previous = None
    for encoded, row in _scan_table(root, TABLE):
        key = _check_profile_row(row)
        if previous is not None and not key > previous:
            raise MetaBundleError("ROW_ORDER_VIOLATION:" + TABLE)
        previous = key
        yield encoded, row


def read_profile_rows(root, table: str = TABLE):
    """Verify the bundle, then yield the canonical rows of Math's ``profiles``.

    Every other table is refused: Math reads only the table it owns.
    """
    if table not in PINNED_TABLES:
        raise MetaBundleError("UNKNOWN_TABLE")
    if table != TABLE:
        raise MetaBundleError("TABLE_NOT_OWNED_BY_MATH:" + table)
    root = Path(root)
    verify_bundle(root)
    for _, row in _profile_rows(root):
        yield row


# ---------------------------------------------------------------- store

_DDL = """
CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS imports (
  manifest_sha256 TEXT PRIMARY KEY, source_label TEXT NOT NULL,
  row_count INTEGER NOT NULL, sha256 TEXT NOT NULL, receipt TEXT NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS profiles (
  symbol TEXT NOT NULL, start_ts TEXT NOT NULL, poc TEXT NOT NULL, volume TEXT NOT NULL,
  buy_volume TEXT NOT NULL, sell_volume TEXT NOT NULL, profile TEXT NOT NULL,
  quality TEXT NOT NULL, row_json TEXT NOT NULL, first_manifest_sha256 TEXT NOT NULL,
  PRIMARY KEY (symbol, start_ts)) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS import_profiles (
  manifest_sha256 TEXT NOT NULL, symbol TEXT NOT NULL, start_ts TEXT NOT NULL,
  PRIMARY KEY (manifest_sha256, symbol, start_ts)) STRICT, WITHOUT ROWID;
"""


def _connect(store):
    store = Path(store)
    if store.is_symlink():
        raise MetaBundleError("STORE_IS_SYMLINK")
    connection = sqlite3.connect(store, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in filter(str.strip, _DDL.split(";")):
            connection.execute(statement)
        found = connection.execute(
            "SELECT value FROM store_meta WHERE key='schema'").fetchone()
        if found is None:
            connection.execute("INSERT INTO store_meta VALUES('schema', ?)", (STORE_SCHEMA,))
        elif found[0] != STORE_SCHEMA:
            raise MetaBundleError("STORE_SCHEMA_MISMATCH")
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        connection.close()
        raise
    return connection


def _receipt(manifest, manifest_sha, entry):
    return {
        "schema": RECEIPT_SCHEMA, "bundle_schema": BUNDLE_SCHEMA,
        "digest_schema": DIGEST_SCHEMA, "source_label": manifest["source_label"],
        "manifest_sha256": manifest_sha, "receiver": MATH, "table": TABLE,
        "row_count": entry["row_count"], "sha256": entry["sha256"],
        "file_sha256": entry["file_sha256"], "source_status": "UNVERIFIED_LOCAL_READBACK",
        "execution_authority": False, "trading_authorized": False,
    }


def _inside(path: Path, root: Path):
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _verified_import(connection, manifest_sha):
    """Re-read every imported row and projection before returning acceptance."""
    stored = connection.execute(
        "SELECT source_label, row_count, sha256, receipt FROM imports WHERE manifest_sha256=?",
        (manifest_sha,)).fetchone()
    if stored is None:
        raise MetaBundleError("STORE_INTEGRITY_FAILURE")
    label, expected_count, expected_digest, receipt_text = stored
    digest, file_digest, count = new_row_digest(TABLE), sha256(), 0
    for symbol, start_ts in connection.execute(
            "SELECT symbol, start_ts FROM import_profiles WHERE manifest_sha256=? ORDER BY symbol, start_ts",
            (manifest_sha,)):
        row = connection.execute(
            "SELECT symbol,start_ts,poc,volume,buy_volume,sell_volume,profile,quality,row_json "
            "FROM profiles WHERE symbol=? AND start_ts=?", (symbol, start_ts)).fetchone()
        try:
            if row is None:
                raise ValueError
            encoded = row[-1].encode('ascii')
            parsed = _loads(encoded)
            _check_profile_row(parsed)
            projection = list(row[:6]) + [_loads(row[6]), row[7]]
            if canonical_json_bytes(parsed) != encoded or canonical_json_bytes(projection) != encoded:
                raise ValueError
            add_row(digest, encoded)
            file_digest.update(encoded + b'\n')
            count += 1
        except (ValueError, TypeError, UnicodeError) as exc:
            raise MetaBundleError("STORE_INTEGRITY_FAILURE") from exc
    receipt = _receipt({'source_label': label}, manifest_sha,
                       {'row_count': count, 'sha256': digest.hexdigest(),
                        'file_sha256': file_digest.hexdigest()})
    if ((count, digest.hexdigest()) != (expected_count, expected_digest)
            or canonical_json_bytes(receipt).decode('ascii') != receipt_text):
        raise MetaBundleError("STORE_INTEGRITY_FAILURE")
    return receipt


def ingest_bundle(root, store) -> dict:
    """Verify ``root`` and import its ``profiles`` into ``store`` atomically.

    Returns ``{"receipt", "inserted", "unchanged", "already_imported"}``.
    The receipt is deterministic for a given bundle.
    """
    root, store = Path(root), Path(store)
    if _inside(store, root):
        raise MetaBundleError("STORE_INSIDE_BUNDLE")
    verified = verify_bundle(root)
    manifest, manifest_sha = verified["manifest"], verified["manifest_sha256"]
    entry = _profiles_entry(manifest)
    receipt = _receipt(manifest, manifest_sha, entry)
    receipt_text = canonical_json_bytes(receipt).decode("ascii")
    connection = _connect(store)
    try:
        connection.execute("BEGIN IMMEDIATE")
        known = connection.execute("SELECT receipt FROM imports WHERE manifest_sha256=?",
                                   (manifest_sha,)).fetchone()
        if known is not None:
            _verified_import(connection, manifest_sha)
            connection.execute("ROLLBACK")
            if known[0] != receipt_text:
                raise MetaBundleError("STORE_RECEIPT_MISMATCH")
            return {"receipt": receipt, "inserted": 0, "unchanged": entry["row_count"],
                    "already_imported": True}
        inserted = unchanged = count = 0
        digest = new_row_digest(TABLE)
        for encoded, row in _profile_rows(root):
            count += 1
            add_row(digest, encoded)
            row_json = encoded.decode("ascii")
            symbol, start_ts = row[0], row[1]
            existing = connection.execute(
                "SELECT row_json FROM profiles WHERE symbol=? AND start_ts=?",
                (symbol, start_ts)).fetchone()
            connection.execute("INSERT INTO import_profiles VALUES(?,?,?)",
                               (manifest_sha, symbol, start_ts))
            if existing is not None:
                if existing[0] != row_json:
                    raise MetaBundleError("PROFILE_CONFLICT:" + symbol + "@" + start_ts)
                unchanged += 1
                continue
            connection.execute(
                "INSERT INTO profiles VALUES(?,?,?,?,?,?,?,?,?,?)",
                (symbol, start_ts, row[2], row[3], row[4], row[5],
                 canonical_json_bytes(row[6]).decode("ascii"), row[7], row_json, manifest_sha))
            inserted += 1
        # Re-digest what was actually written: a bundle changed after
        # verification is rolled back instead of half-imported.
        if count != entry["row_count"] or digest.hexdigest() != entry["sha256"]:
            raise MetaBundleError("BUNDLE_CHANGED_DURING_INGEST")
        connection.execute("INSERT INTO imports VALUES(?,?,?,?,?)",
                           (manifest_sha, manifest["source_label"], count,
                            entry["sha256"], receipt_text))
        _verified_import(connection, manifest_sha)
        connection.execute("COMMIT")
        return {"receipt": receipt, "inserted": inserted, "unchanged": unchanged,
                "already_imported": False}
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def store_receipts(store) -> list:
    """All acceptance receipts recorded in ``store``, ordered by manifest SHA256."""
    store = Path(store)
    if not store.is_file():
        raise MetaBundleError("STORE_MISSING")
    connection = _connect(store)
    try:
        connection.execute("BEGIN")
        rows = [_verified_import(connection, key) for (key,) in connection.execute(
            "SELECT manifest_sha256 FROM imports ORDER BY manifest_sha256").fetchall()]
    finally:
        connection.close()
    return rows


# ---------------------------------------------------------------- domain objects

@dataclass(frozen=True)
class ImportedVolumeProfile:
    """One donor Meta one-minute executed volume profile, exact Decimals.

    ``profile`` maps price bucket to executed volume. The donor POC was
    computed with the minute close as tie-breaker, which was not persisted,
    so it can be checked for consistency but not recomputed exactly.
    """
    symbol: str
    start_ts: datetime
    poc: Decimal
    volume: Decimal
    buy_volume: Decimal
    sell_volume: Decimal
    profile: dict
    quality: str

    def poc_is_highest_volume_price(self) -> bool:
        """True when ``poc`` is one of the highest-volume prices of ``profile``.

        Uses Math's ``market_math.volume_profile_poc`` with ``close=poc``: it
        returns ``poc`` exactly when ``poc`` is a highest-volume price.
        """
        from market_math import volume_profile_poc
        try:
            return volume_profile_poc(dict(self.profile), close=self.poc) == self.poc
        except ValueError:
            return False


def load_imported_profiles(store, *, symbol=None) -> list:
    """Load imported profiles as :class:`ImportedVolumeProfile`, in key order."""
    store = Path(store)
    if not store.is_file():
        raise MetaBundleError("STORE_MISSING")
    connection = _connect(store)
    try:
        connection.execute("BEGIN")
        for (key,) in connection.execute("SELECT manifest_sha256 FROM imports").fetchall():
            _verified_import(connection, key)
        if connection.execute(
                "SELECT 1 FROM profiles p WHERE NOT EXISTS (SELECT 1 FROM import_profiles i "
                "WHERE i.symbol=p.symbol AND i.start_ts=p.start_ts) LIMIT 1").fetchone():
            raise MetaBundleError("STORE_INTEGRITY_FAILURE")
        query = "SELECT row_json FROM profiles"
        args = ()
        if symbol is not None:
            query += " WHERE symbol=?"
            args = (symbol,)
        rows = connection.execute(query + " ORDER BY symbol, start_ts", args).fetchall()
    finally:
        connection.close()
    result = []
    for (text,) in rows:
        symbol_, start_ts, poc, volume, buy, sell, profile, quality = json.loads(text)
        result.append(ImportedVolumeProfile(
            symbol_, datetime.fromisoformat(start_ts), Decimal(poc), Decimal(volume),
            Decimal(buy), Decimal(sell),
            {Decimal(price): Decimal(amount) for price, amount in profile.items()}, quality))
    return result


# ---------------------------------------------------------------- CLI

def _print(value, stream=sys.stdout):
    stream.write(canonical_json_bytes(value).decode("ascii") + "\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m math_research.meta_profiles_ingest",
                                     description="Math receiver for Meta export profiles")
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("verify", help="verify a whole bundle")
    verify.add_argument("bundle")
    ingest = commands.add_parser("ingest", help="verify and import profiles")
    ingest.add_argument("bundle")
    ingest.add_argument("--store", required=True)
    ingest.add_argument("--receipt", help="also write the receipt JSON here (must not exist)")
    receipts = commands.add_parser("receipts", help="list acceptance receipts of a store")
    receipts.add_argument("--store", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            verified = verify_bundle(args.bundle)
            entry = _profiles_entry(verified["manifest"])
            _print({"status": "VERIFIED", "manifest_sha256": verified["manifest_sha256"],
                    "source_label": verified["manifest"]["source_label"],
                    "table": TABLE, "row_count": entry["row_count"], "sha256": entry["sha256"]})
        elif args.command == "ingest":
            if args.receipt is not None and os.path.lexists(args.receipt):
                raise MetaBundleError("RECEIPT_TARGET_EXISTS")
            result = ingest_bundle(args.bundle, args.store)
            if args.receipt is not None:
                with open(args.receipt, "xb") as stream:
                    stream.write(canonical_json_bytes(result["receipt"]) + b"\n")
            _print(result)
        else:
            _print({"receipts": store_receipts(args.store)})
    except MetaBundleError as exc:
        _print({"error": str(exc)}, sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
