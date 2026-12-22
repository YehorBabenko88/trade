"""Grid receiver for the Meta export bundle ``uni.donor-retirement.meta-export.v1``.

The bundle is produced by UNI's read-only ``meta_analyse`` exporter (owner
decision D6, 2026-12-13). Grid owns its market-data tables: candles,
executions, data_gaps, orderbook_observations, open_interest_samples,
archive_sources, historical_trades, archive_import_checkpoints and the optional
archive_coverage. This module is an independent implementation of the v1 file
contract (it does not import UNI) and:

1. verifies the whole bundle before any row is used (manifest digest, canonical
   manifest rebuilt from the pinned map, file digests, the donor
   ``meta.persisted-state.digest.v1`` row digests, row counts, canonical typed
   rows in strict primary-key order, no extra files or symlinks);
2. reads only Grid tables (other receivers' tables are refused);
3. ingests them in ONE SQLite transaction into a dedicated local
   ``meta_import`` store that keeps every value exactly as its canonical
   string/integer (no float conversion), plus the Grid
   :class:`market_data.sqlite_history.HistoricalMarketReader` ``candles``
   read model for candles. A primary key that already holds different values
   fails the whole ingest closed (rollback, nothing committed);
4. records a deterministic acceptance receipt
   (``grid.market_data.meta-import-receipt.v1``) with the manifest SHA256 and
   per table ``(table, row_count, sha256)`` recomputed from the stored rows.

No network, no PostgreSQL, never writes to the bundle. Table-by-table
disposition: docs/meta-bundle-ingest.md.
"""
from __future__ import annotations

import argparse
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile

from .timestamp_codec import epoch_milliseconds_from_utc

BUNDLE_SCHEMA = "uni.donor-retirement.meta-export.v1"
DIGEST_SCHEMA = "meta.persisted-state.digest.v1"
RECEIPT_SCHEMA = "grid.market_data.meta-import-receipt.v1"
SOURCE_SCHEMA = "meta_analyse"
MANIFEST = "manifest.json"
MANIFEST_DIGEST = "manifest.json.sha256"
MAX_ROW_BYTES = 262_144
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}\+00:00")

GRID, MATH, TERMINAN = "grid", "math", "terminan"
RECEIVERS = (GRID, MATH, TERMINAN)
TEXT, INTEGER, BIGINT, NUMERIC = "text", "integer", "bigint", "numeric"
BOOLEAN, JSONB, TIMESTAMPTZ = "boolean", "jsonb", "timestamp with time zone"
EXPORT_CONTRACT = BUNDLE_SCHEMA
TERMINAN_META_FILLS = "terminan.paper_ledger.PaperReplayLedger.import_meta_fills"

PRESERVED = "PRESERVED_IN_META_IMPORT"
MAPPED_CANDLES = "MAPPED_TO_SQLITE_HISTORY_CANDLES"


class MetaBundleError(ValueError):
    """Fail-closed refusal; ``code`` is the explicit error code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _t(name, columns, order_by, receiver, contract=EXPORT_CONTRACT,
       disposition="INGEST", optional=False):
    return dict(name=name, columns=tuple(columns), order_by=tuple(order_by),
                receiver=receiver, contract=contract, disposition=disposition,
                optional=optional)


# Pinned copy of the v1 table map (contract data, not an import of UNI). The
# whole map is needed to rebuild and compare the manifest; Grid only reads its
# own tables.
_TABLE_LIST = (
    _t("candles", (("symbol", TEXT), ("timeframe", TEXT), ("start_ts", TIMESTAMPTZ),
                   ("open", NUMERIC), ("high", NUMERIC), ("low", NUMERIC),
                   ("close", NUMERIC), ("volume", NUMERIC), ("complete", BOOLEAN)),
       ("symbol", "timeframe", "start_ts"), GRID),
    _t("executions", (("symbol", TEXT), ("execution_id", TEXT), ("exchange_ts", TIMESTAMPTZ),
                      ("received_ts", TIMESTAMPTZ), ("price", NUMERIC),
                      ("quantity", NUMERIC), ("taker_side", TEXT)),
       ("symbol", "execution_id"), GRID),
    _t("data_gaps", (("id", BIGINT), ("symbol", TEXT), ("detected_at", TIMESTAMPTZ),
                     ("reason", TEXT), ("resolved", BOOLEAN)),
       ("id",), GRID),
    _t("orderbook_observations", (("symbol", TEXT), ("exchange_ts", TIMESTAMPTZ),
                                  ("update_id", BIGINT), ("sequence", BIGINT),
                                  ("received_ts", TIMESTAMPTZ), ("bids", JSONB),
                                  ("asks", JSONB)),
       ("symbol", "update_id", "sequence"), GRID),
    _t("open_interest_samples", (("symbol", TEXT), ("interval_name", TEXT),
                                 ("exchange_ts", TIMESTAMPTZ), ("open_interest", NUMERIC),
                                 ("received_ts", TIMESTAMPTZ)),
       ("symbol", "interval_name", "exchange_ts"), GRID),
    _t("archive_sources", (("id", BIGINT), ("venue", TEXT), ("symbol", TEXT),
                           ("source_url", TEXT), ("sha256", TEXT), ("byte_size", BIGINT),
                           ("receipt_rows", BIGINT), ("verified", BOOLEAN),
                           ("coverage_verified", BOOLEAN), ("verification", JSONB),
                           ("created_at", TIMESTAMPTZ)),
       ("id",), GRID, optional=True),
    _t("historical_trades", (("venue", TEXT), ("symbol", TEXT), ("trade_id", TEXT),
                             ("trade_ts", TIMESTAMPTZ), ("price", NUMERIC),
                             ("quantity", NUMERIC), ("side", TEXT), ("source_id", BIGINT)),
       ("venue", "symbol", "trade_id"), GRID, optional=True),
    _t("archive_import_checkpoints", (("source_id", BIGINT), ("committed_rows", BIGINT),
                                      ("status", TEXT), ("updated_at", TIMESTAMPTZ)),
       ("source_id",), GRID, optional=True),
    _t("archive_coverage", (("source_id", BIGINT), ("start_ts", TIMESTAMPTZ),
                            ("end_ts", TIMESTAMPTZ), ("independent_verification", BOOLEAN),
                            ("missing_intervals", JSONB)),
       ("source_id", "start_ts", "end_ts"), GRID, optional=True),
    _t("profiles", (("symbol", TEXT), ("start_ts", TIMESTAMPTZ), ("poc", NUMERIC),
                    ("volume", NUMERIC), ("buy_volume", NUMERIC), ("sell_volume", NUMERIC),
                    ("profile", JSONB), ("quality", TEXT)),
       ("symbol", "start_ts"), MATH),
    _t("paper_fills", (("id", BIGINT), ("symbol", TEXT), ("side", TEXT), ("entry", NUMERIC),
                       ("exit", NUMERIC), ("reason", TEXT), ("gross", NUMERIC),
                       ("fees", NUMERIC), ("net", NUMERIC), ("exit_ts", TIMESTAMPTZ)),
       ("id",), TERMINAN, contract=TERMINAN_META_FILLS),
    _t("level_map", (("connection_id", INTEGER), ("symbol", TEXT), ("signature", TEXT),
                     ("metascalp_id", BIGINT)),
       ("connection_id", "symbol", "signature"), TERMINAN),
    _t("level_sync_journal", (("connection_id", INTEGER), ("symbol", TEXT),
                              ("generation", TEXT), ("state", TEXT), ("detail", TEXT),
                              ("updated_at", TIMESTAMPTZ)),
       ("connection_id", "symbol"), TERMINAN),
    _t("checkpoints", (("stream", TEXT), ("cursor_value", TEXT), ("updated_at", TIMESTAMPTZ)),
       ("stream",), TERMINAN, disposition="ARCHIVE_ONLY"),
)
TABLES = {spec["name"]: spec for spec in _TABLE_LIST}
EXPORT_ORDER = tuple(sorted(TABLES, key=lambda name: (TABLES[name]["receiver"], name)))
GRID_TABLES = tuple(name for name in EXPORT_ORDER if TABLES[name]["receiver"] == GRID)
DISPOSITIONS = {name: (MAPPED_CANDLES if name == "candles" else PRESERVED) for name in GRID_TABLES}


# ---------------------------------------------------------------- encoding

def _canonical_json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _canonical_file(value):
    return _canonical_json(value) + b"\n"


def table_file(name):
    return f"tables/{TABLES[name]['receiver']}/{name}.jsonl"


def _new_digest(name):
    return sha256(DIGEST_SCHEMA.encode() + b"\0" + name.encode() + b"\0")


def _add_row(digest, encoded):
    digest.update(len(encoded).to_bytes(4, "big"))
    digest.update(encoded)


def _json_value_ok(value, depth=0):
    if depth > 64:
        return False
    if value is None or type(value) in (bool, int, str):
        return True
    if type(value) is float:
        return math.isfinite(value)
    if type(value) is list:
        return all(_json_value_ok(item, depth + 1) for item in value)
    if type(value) is dict:
        return all(type(key) is str and _json_value_ok(item, depth + 1)
                   for key, item in value.items())
    return False


def _value_ok(kind, value):
    if value is None:
        return True
    if kind == TEXT:
        return type(value) is str
    if kind == INTEGER:
        return type(value) is int and -2**31 <= value < 2**31
    if kind == BIGINT:
        return type(value) is int and -2**63 <= value < 2**63
    if kind == BOOLEAN:
        return type(value) is bool
    if kind == NUMERIC:
        if type(value) is not str or not 0 < len(value) <= 1024:
            return False
        try:
            number = Decimal(value)
        except InvalidOperation:
            return False
        return number.is_finite() and str(number) == value
    if kind == TIMESTAMPTZ:
        if type(value) is not str or _TIMESTAMP.fullmatch(value) is None:
            return False
        try:
            datetime.fromisoformat(value)
        except ValueError:
            return False
        return True
    if kind == JSONB:
        return _json_value_ok(value)
    return False


def _key(spec, row):
    names = [name for name, _ in spec["columns"]]
    key = tuple(row[names.index(column)] for column in spec["order_by"])
    if any(part is None for part in key):
        raise MetaBundleError("NONCANONICAL_ROW:" + spec["name"])
    return key


def _check_row(spec, line):
    """Return (encoded_without_lf, row) for one canonical, typed row line."""
    name = spec["name"]
    if not line.endswith(b"\n") or len(line) > MAX_ROW_BYTES + 1:
        raise MetaBundleError("INVALID_ROW_LINE:" + name)
    encoded = line[:-1]
    try:
        row = json.loads(encoded)
    except (ValueError, RecursionError) as exc:
        raise MetaBundleError("INVALID_ROW_LINE:" + name) from exc
    if type(row) is not list or len(row) != len(spec["columns"]):
        raise MetaBundleError("INVALID_ROW_WIDTH:" + name)
    if not all(_value_ok(kind, value) for (_, kind), value in zip(spec["columns"], row)):
        raise MetaBundleError("NONCANONICAL_ROW:" + name)
    try:
        canonical = _canonical_json(row)
    except (ValueError, TypeError) as exc:
        raise MetaBundleError("NONCANONICAL_ROW:" + name) from exc
    if canonical != encoded:
        raise MetaBundleError("NONCANONICAL_ROW:" + name)
    return encoded, row


def _iter_rows(root, spec):
    """Yield checked (encoded, row) in strict primary-key order."""
    previous = None
    with open(root / table_file(spec["name"]), "rb") as stream:
        while True:
            line = stream.readline(MAX_ROW_BYTES + 2)
            if not line:
                return
            encoded, row = _check_row(spec, line)
            key = _key(spec, row)
            if previous is not None:
                try:
                    ordered = key > previous
                except TypeError as exc:
                    raise MetaBundleError("NONCANONICAL_ROW:" + spec["name"]) from exc
                if not ordered:
                    raise MetaBundleError("ROW_ORDER_MISMATCH:" + spec["name"])
            previous = key
            yield encoded, row


# ---------------------------------------------------------------- verifier

def _entry(name, present, count, digest, file_sha, file_bytes):
    spec = TABLES[name]
    return {
        "table": name,
        "receiver": spec["receiver"],
        "receiver_contract": spec["contract"],
        "disposition": spec["disposition"],
        "optional": spec["optional"],
        "present": present,
        "columns": [list(column) for column in spec["columns"]],
        "order_by": list(spec["order_by"]),
        "file": table_file(name) if present else None,
        "row_count": count,
        "sha256": digest,
        "file_sha256": file_sha,
        "file_bytes": file_bytes,
    }


def _manifest(label, entries):
    return {
        "schema": BUNDLE_SCHEMA,
        "source_schema": SOURCE_SCHEMA,
        "source_label": label,
        "digest_schema": DIGEST_SCHEMA,
        "snapshot": "REPEATABLE_READ_READ_ONLY",
        "source_status": "UNVERIFIED_LOCAL_READBACK",
        "execution_authority": False,
        "trading_authorized": False,
        "receivers": {receiver: [name for name in EXPORT_ORDER
                                 if TABLES[name]["receiver"] == receiver]
                      for receiver in RECEIVERS},
        "tables": entries,
    }


def _bundle_files(root):
    """All regular files below root; any symlink or special file is refused."""
    found = set()
    for directory, dirs, files in os.walk(root, followlinks=False):
        for entry in sorted(dirs) + sorted(files):
            path = Path(directory) / entry
            relative = path.relative_to(root).as_posix()
            mode = os.lstat(path).st_mode
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                raise MetaBundleError("UNEXPECTED_BUNDLE_FILE:" + relative)
            found.add(relative)
    return found


def _bundle_root(root):
    root = Path(root)
    try:
        mode = os.lstat(root).st_mode
    except FileNotFoundError as exc:
        raise MetaBundleError("BUNDLE_MISSING") from exc
    if not stat.S_ISDIR(mode):
        raise MetaBundleError("BUNDLE_NOT_DIRECTORY")
    return root.resolve(strict=True)


def _read_manifest(root):
    try:
        with open(root / MANIFEST, "rb") as stream:
            raw = stream.read(MAX_MANIFEST_BYTES + 1)
        with open(root / MANIFEST_DIGEST, "rb") as stream:
            recorded = stream.read(66)
    except FileNotFoundError as exc:
        raise MetaBundleError("MANIFEST_MISSING") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise MetaBundleError("INVALID_MANIFEST")
    manifest_sha = sha256(raw).hexdigest()
    if recorded != manifest_sha.encode() + b"\n":
        raise MetaBundleError("MANIFEST_DIGEST_MISMATCH")
    try:
        manifest = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise MetaBundleError("INVALID_MANIFEST") from exc
    try:
        canonical = _canonical_file(manifest)
    except (ValueError, TypeError) as exc:
        raise MetaBundleError("INVALID_MANIFEST") from exc
    if type(manifest) is not dict or canonical != raw:
        raise MetaBundleError("INVALID_MANIFEST")
    label = manifest.get("source_label")
    if type(label) is not str or not _LABEL.fullmatch(label):
        raise MetaBundleError("INVALID_MANIFEST")
    return manifest, manifest_sha


def _scan_table(root, spec):
    file_digest, digest = sha256(), _new_digest(spec["name"])
    count = size = 0
    for encoded, _ in _iter_rows(root, spec):
        count += 1
        size += len(encoded) + 1
        file_digest.update(encoded + b"\n")
        _add_row(digest, encoded)
    return count, digest.hexdigest(), file_digest.hexdigest(), size


def verify_bundle(root):
    """Full readback of a v1 bundle. Return ``(manifest, manifest_sha256)``.

    Raises :class:`MetaBundleError` with the spec error code on any mismatch.
    """
    root = _bundle_root(root)
    files = _bundle_files(root)
    manifest, manifest_sha = _read_manifest(root)
    entries = manifest.get("tables")
    if type(entries) is not list or [e.get("table") if type(e) is dict else None
                                     for e in entries] != list(EXPORT_ORDER):
        raise MetaBundleError("MANIFEST_MAPPING_MISMATCH")
    expected_files = {MANIFEST, MANIFEST_DIGEST}
    for entry in entries:
        present = entry.get("present")
        if type(present) is not bool or (not present and not TABLES[entry["table"]]["optional"]):
            raise MetaBundleError("MISSING_TABLE:" + entry["table"])
        if present:
            expected_files.add(table_file(entry["table"]))
    extra = sorted(files - expected_files)
    if extra:
        raise MetaBundleError("UNEXPECTED_BUNDLE_FILE:" + ",".join(extra))
    rebuilt = []
    for entry in entries:
        name = entry["table"]
        if not entry["present"]:
            rebuilt.append(_entry(name, False, 0, None, None, 0))
            continue
        if table_file(name) not in files:
            raise MetaBundleError("TABLE_FILE_MISSING:" + name)
        count, digest, file_sha, size = _scan_table(root, TABLES[name])
        if file_sha != entry.get("file_sha256"):
            raise MetaBundleError("FILE_DIGEST_MISMATCH:" + name)
        if count != entry.get("row_count"):
            raise MetaBundleError("ROW_COUNT_MISMATCH:" + name)
        if digest != entry.get("sha256"):
            raise MetaBundleError("ROW_DIGEST_MISMATCH:" + name)
        rebuilt.append(_entry(name, True, count, digest, file_sha, size))
    if _canonical_json(manifest) != _canonical_json(_manifest(manifest["source_label"], rebuilt)):
        raise MetaBundleError("MANIFEST_MAPPING_MISMATCH")
    return manifest, manifest_sha


def _grid_spec(table):
    if table not in TABLES:
        raise MetaBundleError("UNKNOWN_TABLE:" + str(table))
    if TABLES[table]["receiver"] != GRID:
        raise MetaBundleError("TABLE_NOT_OWNED_BY_GRID:" + table)
    return TABLES[table]


def read_grid_table_rows(root, table):
    """Verify the bundle, then yield the canonical rows of one Grid table."""
    spec = _grid_spec(table)
    manifest, _ = verify_bundle(root)
    entry = next(entry for entry in manifest["tables"] if entry["table"] == table)
    if not entry["present"]:
        raise MetaBundleError("TABLE_ABSENT:" + table)
    for _, row in _iter_rows(_bundle_root(root), spec):
        yield row


def expected_receipt(manifest, manifest_sha):
    """The receipt that a complete, faithful ingest of ``manifest`` must produce."""
    tables = []
    for entry in manifest["tables"]:
        if entry["table"] in GRID_TABLES:
            tables.append({"table": entry["table"], "present": entry["present"],
                           "row_count": entry["row_count"], "sha256": entry["sha256"],
                           "disposition": DISPOSITIONS[entry["table"]]})
    return _receipt(manifest, manifest_sha, tables)


def _receipt(manifest, manifest_sha, tables):
    return {
        "schema": RECEIPT_SCHEMA,
        "bundle_schema": BUNDLE_SCHEMA,
        "digest_schema": DIGEST_SCHEMA,
        "receiver": GRID,
        "source_label": manifest["source_label"],
        "manifest_sha256": manifest_sha,
        "store": "sqlite:meta_import.v1",
        "tables": tables,
        "source_status": "UNVERIFIED_LOCAL_READBACK",
        "execution_authority": False,
        "trading_authorized": False,
    }


# ---------------------------------------------------------------- store

def _store_table(name):
    return "meta_import_" + name


def _sql_type(kind):
    return "INTEGER" if kind in (INTEGER, BIGINT, BOOLEAN) else "TEXT"


def _ddl(name):
    spec = TABLES[name]
    columns = []
    for column, kind in spec["columns"]:
        check = {INTEGER: "integer", BIGINT: "integer", BOOLEAN: "integer"}.get(kind, "text")
        extra = f" AND {column} IN (0,1)" if kind == BOOLEAN else ""
        columns.append(f"{column} {_sql_type(kind)} CHECK ({column} IS NULL OR "
                       f"(typeof({column})='{check}'{extra}))")
    return (f"CREATE TABLE IF NOT EXISTS {_store_table(name)} ("
            + ", ".join(columns) + f", PRIMARY KEY ({', '.join(spec['order_by'])}))")


# HistoricalMarketReader (market_data/sqlite_history.py) candles read model.
_READER_CANDLES = (
    ("symbol", "TEXT"), ("timeframe", "TEXT"), ("open_time", "INTEGER"), ("open", "REAL"),
    ("high", "REAL"), ("low", "REAL"), ("close", "REAL"), ("volume", "REAL"),
    ("turnover", "REAL"), ("complete", "INTEGER"),
)
_READER_CANDLES_DDL = (
    "CREATE TABLE IF NOT EXISTS candles (symbol TEXT NOT NULL, timeframe TEXT NOT NULL, "
    "open_time INTEGER NOT NULL, open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, "
    "close REAL NOT NULL, volume REAL NOT NULL, turnover REAL, complete INTEGER NOT NULL, "
    "PRIMARY KEY (symbol, timeframe, open_time))"
)
_BUNDLES_DDL = (
    "CREATE TABLE IF NOT EXISTS meta_import_bundles (manifest_sha256 TEXT PRIMARY KEY, "
    "source_label TEXT NOT NULL, receipt TEXT NOT NULL)"
)


def _check_store_schema(connection):
    expected = {_store_table(name): tuple((column, _sql_type(kind))
                                          for column, kind in TABLES[name]["columns"])
                for name in GRID_TABLES}
    expected["candles"] = _READER_CANDLES
    expected["meta_import_bundles"] = (("manifest_sha256", "TEXT"), ("source_label", "TEXT"),
                                       ("receipt", "TEXT"))
    for table, columns in expected.items():
        found = tuple((row[1], row[2]) for row in
                      connection.execute(f"PRAGMA table_info({table})"))
        if found != columns:
            raise MetaBundleError("STORE_SCHEMA_MISMATCH:" + table)


def _to_store(kind, value):
    if kind == JSONB and value is not None:
        return _canonical_json(value).decode("ascii")
    if kind == BOOLEAN and value is not None:
        return int(value)
    return value


def _from_store(kind, value):
    if value is None:
        return None
    if kind == JSONB:
        return json.loads(value)
    if kind == BOOLEAN:
        return bool(value)
    return value


def _binary64(text):
    # Same policy as market_data.numeric_dto.binary64 (finite, no underflow to
    # zero). Not imported: numeric_dto pulls the Math package (market_math).
    number = Decimal(text)
    result = float(number)
    if not math.isfinite(result) or (number != 0 and result == 0):
        raise ValueError("candle value not representable as binary64")
    return result


def _project_candle(row):
    symbol, timeframe, start_ts, open_, high, low, close, volume, complete = row
    try:
        if None in (open_, high, low, close, volume, complete):
            raise ValueError("null candle value")
        open_time = epoch_milliseconds_from_utc(datetime.fromisoformat(start_ts))
        values = (symbol, timeframe, open_time, _binary64(open_), _binary64(high),
                  _binary64(low), _binary64(close), _binary64(volume),
                  None, int(complete))
    except (ValueError, TypeError) as exc:
        raise MetaBundleError("CANDLE_PROJECTION_REFUSED") from exc
    return values


def _ingest_table(connection, root, entry):
    name = entry["table"]
    spec = TABLES[name]
    kinds = [kind for _, kind in spec["columns"]]
    names = [column for column, _ in spec["columns"]]
    table = _store_table(name)
    insert = (f"INSERT INTO {table} ({','.join(names)}) VALUES ({','.join('?' * len(names))}) "
              "ON CONFLICT DO NOTHING")
    select = (f"SELECT {','.join(names)} FROM {table} WHERE "
              + " AND ".join(f"{column}=?" for column in spec["order_by"]))
    key_index = [names.index(column) for column in spec["order_by"]]
    digest = _new_digest(name)
    count = inserted = 0
    for encoded, row in _iter_rows(root, spec):
        stored = [_to_store(kind, value) for kind, value in zip(kinds, row)]
        cursor = connection.execute(insert, stored)
        new = cursor.rowcount == 1
        inserted += new
        found = connection.execute(select, [stored[i] for i in key_index]).fetchall()
        if len(found) != 1:
            raise MetaBundleError("STORE_READBACK_MISMATCH:" + name)
        readback = _canonical_json([_from_store(kind, value)
                                    for kind, value in zip(kinds, found[0])])
        if readback != encoded:
            raise MetaBundleError(("STORE_READBACK_MISMATCH:" if new else "ROW_CONFLICT:") + name)
        if name == "candles":
            projected = _project_candle(row)
            connection.execute("INSERT INTO candles VALUES (?,?,?,?,?,?,?,?,?,?) "
                               "ON CONFLICT DO NOTHING", projected)
            current = connection.execute(
                "SELECT * FROM candles WHERE symbol=? AND timeframe=? AND open_time=?",
                projected[:3]).fetchall()
            if current != [projected]:
                raise MetaBundleError("ROW_CONFLICT:candles")
        count += 1
        _add_row(digest, readback)
    # The digest is over the rows read back from the store, not the file.
    if count != entry["row_count"]:
        raise MetaBundleError("ROW_COUNT_MISMATCH:" + name)
    if digest.hexdigest() != entry["sha256"]:
        raise MetaBundleError("ROW_DIGEST_MISMATCH:" + name)
    return {"table": name, "present": True, "row_count": count, "sha256": digest.hexdigest(),
            "disposition": DISPOSITIONS[name]}, inserted


def _outside(path, root, code):
    resolved = Path(path).resolve(strict=False)
    if resolved == root or root in resolved.parents:
        raise MetaBundleError(code)
    return resolved


def _receipt_bytes(receipt):
    return _canonical_file(receipt)


def _check_receipt_target(path, expected):
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file() or path.read_bytes() != expected:
            raise MetaBundleError("RECEIPT_CONFLICT")
        return True
    return False


def _write_receipt(path, data):
    fd, temporary = tempfile.mkstemp(prefix=".meta-import-receipt-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)  # refuses to replace an existing receipt
    except FileExistsError as exc:
        raise MetaBundleError("RECEIPT_CONFLICT") from exc
    finally:
        os.unlink(temporary)


def ingest_bundle(root, db_path, receipt_path=None):
    """Verify, then ingest every present Grid table in one SQLite transaction.

    Returns ``(receipt, inserted_rows_per_table)``. Re-ingesting the same
    bundle inserts nothing and yields the same receipt bytes.
    """
    manifest, manifest_sha = verify_bundle(root)
    root = _bundle_root(root)
    db_path = _outside(db_path, root, "STORE_INSIDE_BUNDLE")
    expected = expected_receipt(manifest, manifest_sha)
    expected_bytes = _receipt_bytes(expected)
    if receipt_path is not None:
        receipt_path = _outside(receipt_path, root, "RECEIPT_INSIDE_BUNDLE")
        _check_receipt_target(receipt_path, expected_bytes)
    connection = sqlite3.connect(db_path, isolation_level=None)
    inserted = {}
    try:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in [_BUNDLES_DDL, _READER_CANDLES_DDL] + [_ddl(n) for n in GRID_TABLES]:
                connection.execute(statement)
            _check_store_schema(connection)
            tables = []
            for entry in manifest["tables"]:
                if entry["table"] not in GRID_TABLES:
                    continue
                if not entry["present"]:
                    tables.append({"table": entry["table"], "present": False, "row_count": 0,
                                   "sha256": None, "disposition": DISPOSITIONS[entry["table"]]})
                    continue
                result, inserted[entry["table"]] = _ingest_table(connection, root, entry)
                tables.append(result)
            receipt = _receipt(manifest, manifest_sha, tables)
            if receipt != expected:
                raise MetaBundleError("RECEIPT_MANIFEST_MISMATCH")
            text = _receipt_bytes(receipt).decode("ascii")
            connection.execute("INSERT INTO meta_import_bundles VALUES (?,?,?) "
                               "ON CONFLICT DO NOTHING",
                               (manifest_sha, manifest["source_label"], text))
            if connection.execute("SELECT source_label, receipt FROM meta_import_bundles "
                                  "WHERE manifest_sha256=?", (manifest_sha,)).fetchall() != [
                                      (manifest["source_label"], text)]:
                raise MetaBundleError("ROW_CONFLICT:meta_import_bundles")
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()
    if receipt_path is not None and not _check_receipt_target(receipt_path, expected_bytes):
        _write_receipt(receipt_path, expected_bytes)
    return receipt, inserted


# ---------------------------------------------------------------- CLI

def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m market_data.meta_bundle_ingest",
                                     description="Verify/ingest Grid tables of a Meta export bundle.")
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("verify", help="verify the whole bundle; read nothing else")
    verify.add_argument("bundle")
    ingest = commands.add_parser("ingest", help="verify, then ingest Grid tables")
    ingest.add_argument("bundle")
    ingest.add_argument("--db", required=True)
    ingest.add_argument("--receipt", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            manifest, manifest_sha = verify_bundle(args.bundle)
            output = expected_receipt(manifest, manifest_sha)
            output = {"status": "VERIFIED", "manifest_sha256": manifest_sha,
                      "grid_tables": output["tables"]}
        else:
            receipt, inserted = ingest_bundle(args.bundle, args.db, args.receipt)
            output = {"status": "INGESTED", "manifest_sha256": receipt["manifest_sha256"],
                      "inserted_rows": inserted, "receipt": os.path.abspath(args.receipt)}
    except MetaBundleError as exc:
        print(json.dumps({"error": exc.code}), file=sys.stderr)
        return 2
    print(json.dumps(output, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
