"""Versioned, read-only export of the retired ``meta_analyse`` schema.

File contract ``uni.donor-retirement.meta-export.v1`` (documented in
docs/donor-retirement/meta-export-v1.md). One export is one directory::

    manifest.json           canonical JSON (sorted keys, compact, trailing LF)
    manifest.json.sha256    lowercase hex SHA256 of manifest.json + LF
    tables/<receiver>/<table>.jsonl
                            one canonical JSON array per row, LF terminated,
                            in the table's primary-key order

Each table entry in the manifest carries its receiver, receiving contract,
pinned column list, row count, the ``meta.persisted-state.digest.v1`` row
digest (identical to :func:`persisted_state_receipt` on the same snapshot)
and the SHA256 of the JSONL file. All tables are read in one
``REPEATABLE READ, READ ONLY`` transaction through the statement allowlist in
:mod:`.retirement_receipt`; the source database is never written.

The export is deterministic: the same source rows and label give byte-identical
files. It contains no wall-clock time, host name or credential.

Provenance: new UNI module for owner decision D6 (2026-12-13), built on the
donor digest from meta_analyse gpt/f-meta-artifact-guard-20261126 (902db7e)
src/meta_analyse/retirement_receipt.py blob
daeb22df272ef8cd04cf45f3fe316cc01bcb9a47.
"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil

from .meta_tables import (
    EXPORT_CONTRACT, EXPORT_ORDER, RECEIVERS, SCHEMA_SQL, SOURCE_SCHEMA, TABLES,
    receiver_map,
)
from .retirement_receipt import (
    DIGEST_SCHEMA, FETCH_BATCH, MAX_ROW_BYTES, SNAPSHOT_READ_ONLY, _canonical_json_value,
    _check_source, _encoded_rows, add_row, encode_row, new_digest, read_only_connect,
    receipt_dict,
)

MANIFEST = "manifest.json"
MANIFEST_DIGEST = "manifest.json.sha256"
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_MAX_ROWS = 100_000_000


class ExportError(ValueError):
    """The source or the bundle does not match the v1 contract."""


def _canonical_bytes(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8") + b"\n"


def table_file(table):
    return f"tables/{TABLES[table].receiver}/{table}.jsonl"


def _fetch_all(cursor):
    rows = []
    while batch := cursor.fetchmany(FETCH_BATCH):
        if len(batch) > FETCH_BATCH:
            raise ExportError("INVALID_FETCH_BATCH")
        rows.extend(batch)
        if len(rows) > 10_000:
            raise ExportError("SCHEMA_CATALOG_TOO_LARGE")
    return rows


def check_schema(catalog_rows, *, allow_missing_optional=True):
    """Compare information_schema rows with the pinned map.

    Returns {table: present}. Refuses drifted columns, missing required tables
    and any table in the source schema that has no receiving owner.
    """
    found = {}
    for row in catalog_rows:
        if not isinstance(row, (list, tuple)) or len(row) != 3 or any(
                type(value) is not str for value in row):
            raise ExportError("INVALID_SCHEMA_CATALOG")
        found.setdefault(row[0], []).append((row[1], row[2]))
    unmapped = sorted(set(found) - set(TABLES))
    if unmapped:
        raise ExportError("UNMAPPED_TABLE:" + ",".join(unmapped))
    present = {}
    for name in EXPORT_ORDER:
        spec = TABLES[name]
        if name not in found:
            if spec.optional and allow_missing_optional:
                present[name] = False
                continue
            raise ExportError("MISSING_TABLE:" + name)
        if tuple(found[name]) != spec.columns:
            raise ExportError("SCHEMA_DRIFT:" + name)
        present[name] = True
    return present


def _entry(name, present, count, digest, file_sha, file_bytes):
    spec = TABLES[name]
    return {
        "table": name,
        "receiver": spec.receiver,
        "receiver_contract": spec.receiver_contract,
        "disposition": spec.disposition,
        "optional": spec.optional,
        "present": present,
        "columns": [list(column) for column in spec.columns],
        "order_by": list(spec.order_by),
        "file": table_file(name) if present else None,
        "row_count": count,
        "sha256": digest,
        "file_sha256": file_sha,
        "file_bytes": file_bytes,
    }


def _manifest(label, entries):
    return {
        "schema": EXPORT_CONTRACT,
        "source_schema": SOURCE_SCHEMA,
        "source_label": label,
        "digest_schema": DIGEST_SCHEMA,
        "snapshot": "REPEATABLE_READ_READ_ONLY",
        "source_status": "UNVERIFIED_LOCAL_READBACK",
        "execution_authority": False,
        "trading_authorized": False,
        "receivers": receiver_map(),
        "tables": entries,
    }


def export_meta_schema(store, target, *, source_label, max_rows=_MAX_ROWS,
                       allow_missing_optional=True):
    """Write one v1 bundle for the whole schema; return the verified manifest.

    ``target`` must not exist. The bundle is assembled in a sibling
    ``.partial`` directory, verified by full readback, then renamed into place.
    """
    if type(source_label) is not str or not _LABEL.fullmatch(source_label):
        raise ExportError("INVALID_SOURCE_LABEL")
    _check_source(store, max_rows, _MAX_ROWS)
    target = Path(target)
    if target.exists() or target.is_symlink():
        raise ExportError("TARGET_EXISTS")
    partial = target.with_name(target.name + ".partial")
    if partial.exists() or partial.is_symlink():
        raise ExportError("PARTIAL_TARGET_EXISTS")
    partial.mkdir(parents=False)
    try:
        entries = []
        with read_only_connect(store) as connection, connection.transaction():
            connection.execute(SNAPSHOT_READ_ONLY)
            present = check_schema(_fetch_all(connection.execute(SCHEMA_SQL)),
                                   allow_missing_optional=allow_missing_optional)
            for name in EXPORT_ORDER:
                if not present[name]:
                    entries.append(_entry(name, False, 0, None, None, 0))
                    continue
                path = partial / table_file(name)
                path.parent.mkdir(parents=True, exist_ok=True)
                digest, file_digest = new_digest(name), sha256()
                count = size = 0
                cursor = connection.execute(TABLES[name].select_sql)
                with open(path, "xb") as stream:
                    for count, encoded in enumerate(_encoded_rows(cursor, name, max_rows), 1):
                        add_row(digest, encoded)
                        line = encoded + b"\n"
                        file_digest.update(line)
                        size += len(line)
                        stream.write(line)
                    stream.flush()
                    os.fsync(stream.fileno())
                entries.append(_entry(name, True, count, digest.hexdigest(),
                                      file_digest.hexdigest(), size))
        raw = _canonical_bytes(_manifest(source_label, entries))
        (partial / MANIFEST).write_bytes(raw)
        (partial / MANIFEST_DIGEST).write_bytes(sha256(raw).hexdigest().encode() + b"\n")
        manifest = verify_export_bundle(partial)
        os.rename(partial, target)
        return manifest
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise


def _bundle_files(root):
    result = set()
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ExportError("SYMLINK_IN_BUNDLE")
        if path.is_file():
            result.add(path.relative_to(root).as_posix())
        elif not path.is_dir():
            raise ExportError("UNEXPECTED_BUNDLE_ENTRY")
    return result


def _check_row(name, line):
    spec = TABLES[name]
    if not line.endswith(b"\n") or len(line) > MAX_ROW_BYTES + 1:
        raise ExportError("INVALID_ROW_LINE:" + name)
    encoded = line[:-1]
    try:
        row = json.loads(encoded)
    except ValueError as exc:
        raise ExportError("INVALID_ROW_LINE:" + name) from exc
    if type(row) is not list or len(row) != len(spec.columns):
        raise ExportError("INVALID_ROW_WIDTH:" + name)
    try:
        canonical = encode_row(_canonical_json_value(row))
    except ValueError as exc:
        raise ExportError("NONCANONICAL_ROW:" + name) from exc
    if canonical != encoded:
        raise ExportError("NONCANONICAL_ROW:" + name)
    return encoded, row


def _iter_table(root, entry):
    name = entry["table"]
    with open(root / entry["file"], "rb") as stream:
        for line in stream:
            yield _check_row(name, line)


def verify_export_bundle(root):
    """Full readback of a v1 bundle; return its manifest or raise ExportError."""
    root = Path(root)
    try:
        raw = (root / MANIFEST).read_bytes()
        recorded = (root / MANIFEST_DIGEST).read_bytes()
    except FileNotFoundError as exc:
        raise ExportError("MANIFEST_MISSING") from exc
    if recorded != sha256(raw).hexdigest().encode() + b"\n":
        raise ExportError("MANIFEST_DIGEST_MISMATCH")
    try:
        manifest = json.loads(raw)
    except ValueError as exc:
        raise ExportError("INVALID_MANIFEST") from exc
    if type(manifest) is not dict or _canonical_bytes(manifest) != raw:
        raise ExportError("INVALID_MANIFEST")
    label = manifest.get("source_label")
    if type(label) is not str or not _LABEL.fullmatch(label):
        raise ExportError("INVALID_MANIFEST")
    entries = manifest.get("tables")
    if type(entries) is not list or [e.get("table") if type(e) is dict else None
                                     for e in entries] != list(EXPORT_ORDER):
        raise ExportError("MANIFEST_MAPPING_MISMATCH")
    expected_files = {MANIFEST, MANIFEST_DIGEST}
    rebuilt = []
    for entry in entries:
        name = entry["table"]
        spec = TABLES[name]
        present = entry.get("present")
        if type(present) is not bool or (not present and not spec.optional):
            raise ExportError("MISSING_TABLE:" + name)
        if not present:
            rebuilt.append(_entry(name, False, 0, None, None, 0))
            continue
        expected_files.add(table_file(name))
        path = root / table_file(name)
        if not path.is_file():
            raise ExportError("TABLE_FILE_MISSING:" + name)
        file_digest, digest = sha256(), new_digest(name)
        count = size = 0
        for encoded, _ in _iter_table(root, dict(entry, file=table_file(name))):
            count += 1
            size += len(encoded) + 1
            file_digest.update(encoded + b"\n")
            add_row(digest, encoded)
        if file_digest.hexdigest() != entry.get("file_sha256"):
            raise ExportError("FILE_DIGEST_MISMATCH:" + name)
        if count != entry.get("row_count"):
            raise ExportError("ROW_COUNT_MISMATCH:" + name)
        if digest.hexdigest() != entry.get("sha256"):
            raise ExportError("ROW_DIGEST_MISMATCH:" + name)
        rebuilt.append(_entry(name, True, count, digest.hexdigest(),
                              file_digest.hexdigest(), size))
    if _canonical_bytes(manifest) != _canonical_bytes(_manifest(label, rebuilt)):
        raise ExportError("MANIFEST_MAPPING_MISMATCH")
    extra = sorted(_bundle_files(root) - expected_files)
    if extra:
        raise ExportError("UNEXPECTED_BUNDLE_FILE:" + ",".join(extra))
    return manifest


def table_receipt(manifest, table):
    """The donor ``meta.persisted-state.digest.v1`` receipt for one exported table."""
    for entry in manifest["tables"]:
        if entry["table"] == table:
            if not entry["present"]:
                raise ExportError("TABLE_ABSENT:" + table)
            return receipt_dict(table, entry["row_count"], entry["sha256"])
    raise ExportError("UNAPPROVED_STATE_TABLE")


def read_table_rows(root, table):
    """Verify the bundle, then yield the canonical rows of one table."""
    if table not in TABLES:
        raise ExportError("UNAPPROVED_STATE_TABLE")
    manifest = verify_export_bundle(root)
    entry = next(entry for entry in manifest["tables"] if entry["table"] == table)
    if not entry["present"]:
        raise ExportError("TABLE_ABSENT:" + table)
    for _, row in _iter_table(Path(root), entry):
        yield row


def import_paper_fills_to_terminan(root, ledger, source_id):
    """Deliver exported paper_fills to Terminan's existing archive API.

    ``ledger`` is a ``terminan.paper_ledger.PaperReplayLedger`` (or anything
    with the same ``import_meta_fills`` contract). Terminan recomputes the
    digest and rejects a mismatch; this function never touches the source DB.
    """
    manifest = verify_export_bundle(root)
    receipt = table_receipt(manifest, "paper_fills")
    return ledger.import_meta_fills(source_id, read_table_rows(root, "paper_fills"), receipt)


def receiver_summary(manifest):
    """Per receiver: tables, row counts and digests (for operator handoff)."""
    result = {receiver: [] for receiver in RECEIVERS}
    for entry in manifest["tables"]:
        result[entry["receiver"]].append({
            key: entry[key] for key in ("table", "present", "row_count", "sha256",
                                        "receiver_contract", "disposition", "file")
        })
    return result
