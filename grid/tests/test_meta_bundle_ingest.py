"""Grid receiver for uni.donor-retirement.meta-export.v1 bundles.

Bundles are built here by a small, self-contained writer that follows the v1
spec (UNI docs/donor-retirement/meta-export-v1.md); UNI is not imported.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

import pytest

from market_data import meta_bundle_ingest as mbi


def _cj(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode()


TS = "2026-01-02T03:04:00.000000+00:00"
TS2 = "2026-01-02T03:05:00.000000+00:00"
ROWS = {
    "candles": [
        ["BTCUSDT", "1m", TS, "102.0000", "103.5", "101", "102.25", "7.125", True],
        ["BTCUSDT", "1m", TS2, "102.25", "104", "102", "103", "1E-8", False],
        ["ETHUSDT", "1m", TS, "3000.10", "3001", "2999.9", "3000", "12", True],
    ],
    "executions": [
        ["BTCUSDT", "e-1", "2026-01-02T03:04:05.123456+00:00", "2026-01-02T03:04:05.200000+00:00",
         "102.10", "0.001", "Buy"],
        ["BTCUSDT", "e-2", "2026-01-02T03:04:06.000001+00:00", None, "102.11", "0.5", "Sell"],
    ],
    "data_gaps": [[1, "BTCUSDT", TS, "ws reconnect", False], [2, "ETHUSDT", TS2, "gap é", True]],
    "orderbook_observations": [
        ["BTCUSDT", TS, 10, 1, TS2, [["102.1", "3"], ["102.0", "1.5"]], [["102.2", "4"]]],
        ["BTCUSDT", TS, 10, 2, TS2, [], {"note": 1.5, "a": None}],
    ],
    "open_interest_samples": [["BTCUSDT", "5min", TS, "123456.789", TS2]],
    "archive_sources": [[7, "bybit", "BTCUSDT", "https://example.invalid/a.csv.gz", "ab" * 32,
                         1024, 3, True, False, {"k": [1, 2, 3]}, TS]],
    "historical_trades": [["bybit", "BTCUSDT", "t1", TS, "1", "2", "Buy", 7],
                          ["bybit", "BTCUSDT", "t2", TS2, "1.5", "2", "Sell", 7]],
    "archive_import_checkpoints": [[7, 3, "COMPLETE", TS2]],
    "profiles": [["BTCUSDT", TS, "102", "10", "6", "4", {"102": "10"}, "OK"]],
    "paper_fills": [[1, "BTCUSDT", "Buy", "100", "101", "tp", "1", "0.1", "0.9", TS]],
    "level_map": [[1, "BTCUSDT", "sig", 42]],
    "level_sync_journal": [[1, "BTCUSDT", "g1", "SYNCED", None, TS]],
    "checkpoints": [["stream-a", "cursor", TS]],
}


def write_bundle(target, rows=ROWS, label="grid-test-1", absent=("archive_coverage",)):
    """Minimal spec writer: canonical rows, digests, canonical manifest."""
    target = Path(target)
    target.mkdir()
    entries = []
    for name in mbi.EXPORT_ORDER:
        if name in absent:
            entries.append(mbi._entry(name, False, 0, None, None, 0))
            continue
        path = target / mbi.table_file(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [_cj(row) for row in rows.get(name, [])]
        data = b"".join(line + b"\n" for line in lines)
        path.write_bytes(data)
        digest = sha256(b"meta.persisted-state.digest.v1\0" + name.encode() + b"\0")
        for line in lines:
            digest.update(len(line).to_bytes(4, "big") + line)
        entries.append(mbi._entry(name, True, len(lines), digest.hexdigest(),
                                  sha256(data).hexdigest(), len(data)))
    _write_manifest(target, mbi._manifest(label, entries))
    return target


def _write_manifest(target, manifest):
    raw = _cj(manifest) + b"\n"
    (target / "manifest.json").write_bytes(raw)
    (target / "manifest.json.sha256").write_bytes(sha256(raw).hexdigest().encode() + b"\n")


def _load_manifest(target):
    return json.loads((target / "manifest.json").read_bytes())


def _code(callable_, *args):
    with pytest.raises(mbi.MetaBundleError) as caught:
        callable_(*args)
    return caught.value.code


def _counts(db):
    connection = sqlite3.connect(db)
    try:
        return {name: connection.execute(f"SELECT COUNT(*) FROM meta_import_{name}").fetchone()[0]
                for name in mbi.GRID_TABLES} | {
            "candles(reader)": connection.execute("SELECT COUNT(*) FROM candles").fetchone()[0],
            "bundles": connection.execute("SELECT COUNT(*) FROM meta_import_bundles").fetchone()[0]}
    finally:
        connection.close()


def _require_receipt_hardlink(tmp_path):
    source, target = tmp_path / 'hardlink-probe-source', tmp_path / 'hardlink-probe-target'
    source.write_bytes(b'capability probe')
    try:
        try:
            os.link(source, target)
        except OSError as exc:
            if getattr(exc, 'winerror', None) == 5:
                pytest.skip('Windows hardlink fixture unavailable: direct os.link probe WinError 5')
            raise
    finally:
        if target.exists():
            target.unlink()
        source.unlink()


def test_happy_path_ingest_receipt_matches_manifest(tmp_path):
    _require_receipt_hardlink(tmp_path)
    bundle = write_bundle(tmp_path / "b")
    manifest, manifest_sha = mbi.verify_bundle(bundle)
    assert manifest_sha == sha256((bundle / "manifest.json").read_bytes()).hexdigest()
    db, receipt_path = tmp_path / "grid.sqlite", tmp_path / "receipt.json"
    receipt, inserted = mbi.ingest_bundle(bundle, db, receipt_path)
    assert receipt["schema"] == "grid.market_data.meta-import-receipt.v1"
    assert receipt["manifest_sha256"] == manifest_sha
    on_disk = json.loads(receipt_path.read_bytes())
    assert on_disk == receipt
    triplets = {(e["table"], e["row_count"], e["sha256"]) for e in manifest["tables"]
                if e["receiver"] == "grid"}
    assert {(t["table"], t["row_count"], t["sha256"]) for t in on_disk["tables"]} == triplets
    assert [t["table"] for t in on_disk["tables"]] == list(mbi.GRID_TABLES)
    absent = next(t for t in on_disk["tables"] if t["table"] == "archive_coverage")
    assert absent == {"table": "archive_coverage", "present": False, "row_count": 0,
                      "sha256": None, "disposition": "PRESERVED_IN_META_IMPORT"}
    assert inserted == {name: len(ROWS.get(name, [])) for name in mbi.GRID_TABLES
                        if name != "archive_coverage"}
    # Exact values preserved (numeric/timestamp strings, jsonb canonical text).
    connection = sqlite3.connect(db)
    try:
        assert connection.execute(
            "SELECT open, volume, start_ts, complete FROM meta_import_candles "
            "WHERE symbol='BTCUSDT' ORDER BY start_ts").fetchall() == [
                ("102.0000", "7.125", TS, 1), ("102.25", "1E-8", TS2, 0)]
        assert connection.execute(
            "SELECT asks FROM meta_import_orderbook_observations WHERE sequence=2").fetchone() == (
                '{"a":null,"note":1.5}',)
        assert connection.execute(
            "SELECT received_ts FROM meta_import_executions WHERE execution_id='e-2'").fetchone() == (None,)
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        connection.close()
    # Non-Grid tables never reach the Grid store.
    assert not {"meta_import_profiles", "meta_import_paper_fills", "meta_import_level_map",
                "meta_import_level_sync_journal", "meta_import_checkpoints"} & tables
    # The candles read model has exactly the columns/semantics the Grid
    # HistoricalMarketReader.iter_candles query uses (non-legacy schema).
    connection = sqlite3.connect(db)
    try:
        assert connection.execute(
            "SELECT symbol,timeframe,open_time,open,high,low,close,volume,turnover,complete "
            "FROM candles WHERE symbol=? AND timeframe=? AND complete=1 ORDER BY open_time",
            ("BTCUSDT", "1m")).fetchall() == [
                ("BTCUSDT", "1m", 1767323040000, 102.0, 103.5, 101.0, 102.25, 7.125, None, 1)]
    finally:
        connection.close()
    assert [row for row in mbi.read_grid_table_rows(bundle, "candles")] == ROWS["candles"]


def test_cli_verify_and_ingest(tmp_path, capsys):
    _require_receipt_hardlink(tmp_path)
    bundle = write_bundle(tmp_path / "b")
    assert mbi.main(["verify", str(bundle)]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["status"] == "VERIFIED"
    receipt = tmp_path / "r.json"
    assert mbi.main(["ingest", str(bundle), "--db", str(tmp_path / "g.sqlite"),
                     "--receipt", str(receipt)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["manifest_sha256"] == verified["manifest_sha256"]
    (bundle / "extra.txt").write_text("x")
    assert mbi.main(["verify", str(bundle)]) == 2
    assert json.loads(capsys.readouterr().err) == {"error": "UNEXPECTED_BUNDLE_FILE:extra.txt"}


def test_idempotent_ingest(tmp_path):
    _require_receipt_hardlink(tmp_path)
    bundle = write_bundle(tmp_path / "b")
    db, receipt_path = tmp_path / "grid.sqlite", tmp_path / "receipt.json"
    first, _ = mbi.ingest_bundle(bundle, db, receipt_path)
    first_bytes = receipt_path.read_bytes()
    counts = _counts(db)
    second, inserted = mbi.ingest_bundle(bundle, db, receipt_path)
    assert second == first and receipt_path.read_bytes() == first_bytes
    assert all(value == 0 for value in inserted.values())
    assert _counts(db) == counts and counts["bundles"] == 1
    # An identical copy elsewhere yields the identical receipt.
    copy = write_bundle(tmp_path / "copy")
    third, _ = mbi.ingest_bundle(copy, db, tmp_path / "receipt2.json")
    assert (tmp_path / "receipt2.json").read_bytes() == first_bytes and third == first


def test_conflicting_values_roll_back_everything(tmp_path):
    db = tmp_path / "grid.sqlite"
    mbi.ingest_bundle(write_bundle(tmp_path / "a"), db)
    before = _counts(db)
    rows = dict(ROWS)
    # New rows in earlier tables, then a conflicting value for an existing PK.
    rows["archive_import_checkpoints"] = ROWS["archive_import_checkpoints"] + [[8, 1, "RUNNING", TS]]
    rows["data_gaps"] = ROWS["data_gaps"] + [[3, "BTCUSDT", TS, "new", False]]
    rows["executions"] = [list(ROWS["executions"][0]), ROWS["executions"][1]]
    rows["executions"][0][4] = "102.11"
    receipt = tmp_path / "conflict.json"
    assert _code(mbi.ingest_bundle, write_bundle(tmp_path / "b", rows, label="other"), db,
                 receipt) == "ROW_CONFLICT:executions"
    assert _counts(db) == before
    assert not receipt.exists()
    # Same canonical value spelled differently is a different value: "102.10" != "102.1".
    rows = dict(ROWS)
    rows["candles"] = [["BTCUSDT", "1m", TS, "102.000", "103.5", "101", "102.25", "7.125", True]]
    assert _code(mbi.ingest_bundle, write_bundle(tmp_path / "c", rows, label="o2"), db) == (
        "ROW_CONFLICT:candles")
    assert _counts(db) == before


def test_conflict_in_candles_read_model_fails_closed(tmp_path):
    db = tmp_path / "grid.sqlite"
    mbi.ingest_bundle(write_bundle(tmp_path / "a"), db)
    connection = sqlite3.connect(db)
    connection.execute("UPDATE candles SET close=1.0 WHERE symbol='ETHUSDT'")
    connection.commit()
    connection.close()
    assert _code(mbi.ingest_bundle, write_bundle(tmp_path / "b"), db) == "ROW_CONFLICT:candles"


def _tamper_rows(bundle, name, transform):
    path = bundle / mbi.table_file(name)
    path.write_bytes(transform(path.read_bytes()))


def _resign_manifest(bundle, edit):
    manifest = _load_manifest(bundle)
    edit(manifest)
    _write_manifest(bundle, manifest)


def _resign_file(bundle, name):
    """Refresh file_sha256/file_bytes only (row digest left as recorded)."""
    data = (bundle / mbi.table_file(name)).read_bytes()

    def edit(manifest):
        entry = next(e for e in manifest["tables"] if e["table"] == name)
        entry["file_sha256"] = sha256(data).hexdigest()
        entry["file_bytes"] = len(data)
    _resign_manifest(bundle, edit)


def _entry_edit(name, key, value):
    def edit(manifest):
        next(e for e in manifest["tables"] if e["table"] == name)[key] = value
    return edit


TAMPERS = {
    "MANIFEST_DIGEST_MISMATCH": lambda b: (b / "manifest.json.sha256").write_bytes(b"0" * 64 + b"\n"),
    "MANIFEST_MISSING": lambda b: (b / "manifest.json").unlink(),
    "INVALID_MANIFEST": lambda b: _write_raw_manifest(b, b'{"tables": []}\n'),
    "FILE_DIGEST_MISMATCH:candles": lambda b: _resign_manifest(
        b, _entry_edit("candles", "file_sha256", "0" * 64)),
    "ROW_DIGEST_MISMATCH:executions": lambda b: _resign_manifest(
        b, _entry_edit("executions", "sha256", "0" * 64)),
    "ROW_COUNT_MISMATCH:data_gaps": lambda b: _resign_manifest(
        b, _entry_edit("data_gaps", "row_count", 3)),
    "MANIFEST_MAPPING_MISMATCH": lambda b: _resign_manifest(
        b, _entry_edit("candles", "receiver", "math")),
    "NONCANONICAL_ROW:open_interest_samples": lambda b: (
        _tamper_rows(b, "open_interest_samples", lambda d: d.replace(b'","', b'", "', 1)),
        _resign_file(b, "open_interest_samples")),
    "UNEXPECTED_BUNDLE_FILE:tables/grid/notes.txt": lambda b: (
        b / "tables/grid/notes.txt").write_text("x"),
    "MISSING_TABLE:candles": lambda b: _resign_manifest(b, _entry_edit("candles", "present", False)),
    "TABLE_FILE_MISSING:executions": lambda b: (b / mbi.table_file("executions")).unlink(),
}


def _write_raw_manifest(bundle, raw):
    (bundle / "manifest.json").write_bytes(raw)
    (bundle / "manifest.json.sha256").write_bytes(sha256(raw).hexdigest().encode() + b"\n")


@pytest.mark.parametrize("code", sorted(TAMPERS))
def test_each_tamper_fails_closed_before_any_write(tmp_path, code):
    bundle = write_bundle(tmp_path / "b")
    TAMPERS[code](bundle)
    assert _code(mbi.verify_bundle, bundle) == code
    db = tmp_path / "grid.sqlite"
    assert _code(mbi.ingest_bundle, bundle, db, tmp_path / "r.json") == code
    assert not db.exists() and not (tmp_path / "r.json").exists()


def test_symlink_in_bundle_is_refused(tmp_path):
    bundle = write_bundle(tmp_path / "b")
    try:
        os.symlink(bundle / "manifest.json", bundle / "tables" / "link.json")
    except OSError as exc:
        if getattr(exc, 'winerror', None) == 1314:
            pytest.skip('Windows symlink fixture unavailable: WinError 1314')
        raise
    assert _code(mbi.verify_bundle, bundle) == "UNEXPECTED_BUNDLE_FILE:tables/link.json"


@pytest.mark.parametrize("bad_row,code", [
    (["BTCUSDT", "1m", "2026-01-02T03:04:00+00:00", "1", "1", "1", "1", "1", True], "NONCANONICAL_ROW"),
    (["BTCUSDT", "1m", TS, 1.5, "1", "1", "1", "1", True], "NONCANONICAL_ROW"),
    (["BTCUSDT", "1m", TS, "1.50e1", "1", "1", "1", "1", True], "NONCANONICAL_ROW"),
    (["BTCUSDT", "1m", TS, "1", "1", "1", "1", "1", 1], "NONCANONICAL_ROW"),
    (["BTCUSDT", "1m", TS, "1", "1", "1", "1", "1"], "INVALID_ROW_WIDTH"),
])
def test_typed_row_checks(tmp_path, bad_row, code):
    rows = dict(ROWS, candles=[bad_row])
    assert _code(mbi.verify_bundle, write_bundle(tmp_path / "b", rows)) == code + ":candles"


def test_rows_out_of_primary_key_order_are_refused(tmp_path):
    rows = dict(ROWS, data_gaps=list(reversed(ROWS["data_gaps"])))
    assert _code(mbi.verify_bundle, write_bundle(tmp_path / "b", rows)) == (
        "ROW_ORDER_MISMATCH:data_gaps")
    rows = dict(ROWS, data_gaps=[ROWS["data_gaps"][0], ROWS["data_gaps"][0]])
    assert _code(mbi.verify_bundle, write_bundle(tmp_path / "c", rows)) == (
        "ROW_ORDER_MISMATCH:data_gaps")


def test_non_grid_tables_are_refused(tmp_path):
    bundle = write_bundle(tmp_path / "b")
    for name in ("profiles", "paper_fills", "level_map", "level_sync_journal", "checkpoints"):
        assert _code(lambda: list(mbi.read_grid_table_rows(bundle, name))) == (
            "TABLE_NOT_OWNED_BY_GRID:" + name)
    assert _code(lambda: list(mbi.read_grid_table_rows(bundle, "nope"))) == "UNKNOWN_TABLE:nope"
    assert _code(lambda: list(mbi.read_grid_table_rows(bundle, "archive_coverage"))) == (
        "TABLE_ABSENT:archive_coverage")


def test_store_and_receipt_never_inside_bundle_and_receipt_conflict(tmp_path):
    bundle = write_bundle(tmp_path / "b")
    assert _code(mbi.ingest_bundle, bundle, bundle / "x.sqlite") == "STORE_INSIDE_BUNDLE"
    assert _code(mbi.ingest_bundle, bundle, tmp_path / "g.sqlite", bundle / "r.json") == (
        "RECEIPT_INSIDE_BUNDLE")
    receipt = tmp_path / "r.json"
    receipt.write_text("{}")
    assert _code(mbi.ingest_bundle, bundle, tmp_path / "g.sqlite", receipt) == "RECEIPT_CONFLICT"
    assert not (tmp_path / "g.sqlite").exists()


def test_foreign_candles_schema_is_refused(tmp_path):
    db = tmp_path / "grid.sqlite"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE candles (symbol TEXT, ts INTEGER)")
    connection.commit()
    connection.close()
    assert _code(mbi.ingest_bundle, write_bundle(tmp_path / "b"), db) == (
        "STORE_SCHEMA_MISMATCH:candles")
    connection = sqlite3.connect(db)
    names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    connection.close()
    assert names == {"candles"}


def test_submillisecond_candle_refuses_projection(tmp_path):
    rows = dict(ROWS, candles=[["BTCUSDT", "1m", "2026-01-02T03:04:00.000001+00:00",
                                "1", "1", "1", "1", "1", True]])
    db = tmp_path / "grid.sqlite"
    assert _code(mbi.ingest_bundle, write_bundle(tmp_path / "b", rows), db) == (
        "CANDLE_PROJECTION_REFUSED")
    connection = sqlite3.connect(db)
    assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []
    connection.close()


def test_candles_read_model_opens_with_grid_historical_reader(tmp_path):
    # sqlite_history imports numeric_dto, which needs the Math package.
    pytest.importorskip("market_math")
    from market_data.sqlite_history import HistoricalMarketReader
    db = tmp_path / "grid.sqlite"
    mbi.ingest_bundle(write_bundle(tmp_path / "b"), db)
    reader = HistoricalMarketReader.open_snapshot(db)
    try:
        candles = list(reader.iter_candles("BTCUSDT", "1m"))
        coverage = reader.coverage("ETHUSDT", "candles", "1m")
    finally:
        reader.close()
    assert [(c.open_time, c.open, c.volume, c.complete) for c in candles] == [
        (1767323040000, 102.0, 7.125, True)]
    assert coverage.count == 1


def test_review_manifest_bool_and_integer_are_distinct(tmp_path):
    root = write_bundle(tmp_path / 'bundle')
    manifest = _load_manifest(root)
    manifest['execution_authority'] = 0
    _write_manifest(root, manifest)
    with pytest.raises(mbi.MetaBundleError):
        mbi.verify_bundle(root)
