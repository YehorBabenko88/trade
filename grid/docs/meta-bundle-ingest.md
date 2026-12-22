# Meta export bundle: Grid receiver

Grid (market_data owner) receives its tables of the UNI Meta export bundle
`uni.donor-retirement.meta-export.v1` (owner decision D6, 2026-12-13; spec in
unified-system `docs/donor-retirement/meta-export-v1.md`). Code:
`market_data/meta_bundle_ingest.py`. It is an independent implementation of
the file contract; it does not import `unified_system`.

```
python -m market_data.meta_bundle_ingest verify <bundle>
python -m market_data.meta_bundle_ingest ingest <bundle> --db <grid-meta-import.sqlite> --receipt <receipt.json>
```

Exit code 0 on success; on refusal `{"error": "<CODE>"}` on stderr and exit
code 2. No network, no PostgreSQL, the bundle is never written (a `--db` or
`--receipt` path inside the bundle is refused).

## Verification (before any row is used)

`verify_bundle` checks the whole bundle, including the Math and Terminan
tables (their rows are digested, never handed out):

| Check | Error code |
|---|---|
| bundle path is a real directory | `BUNDLE_MISSING`, `BUNDLE_NOT_DIRECTORY` |
| `manifest.json` / `.sha256` present | `MANIFEST_MISSING` |
| SHA256 of `manifest.json` equals `manifest.json.sha256` | `MANIFEST_DIGEST_MISMATCH` |
| manifest is canonical JSON, valid label | `INVALID_MANIFEST` |
| table list/order and full manifest rebuilt from the pinned map equal | `MANIFEST_MAPPING_MISMATCH` |
| required table marked absent | `MISSING_TABLE:<t>` |
| any file other than manifest, digest and present table files; any symlink or special file | `UNEXPECTED_BUNDLE_FILE:<f>` |
| table file missing | `TABLE_FILE_MISSING:<t>` |
| line is LF terminated JSON, at most 262144 bytes | `INVALID_ROW_LINE:<t>` |
| row width equals pinned columns | `INVALID_ROW_WIDTH:<t>` |
| typed canonical values (numeric: `str(Decimal(s)) == s`, finite; timestamptz: `YYYY-MM-DDTHH:MM:SS.ffffff+00:00`; integer/bigint ranges; booleans only in boolean columns; jsonb finite) and byte-identical canonical re-encoding | `NONCANONICAL_ROW:<t>` |
| strictly increasing primary key (code point order) | `ROW_ORDER_MISMATCH:<t>` (Grid addition; the spec requires the order) |
| SHA256 of file bytes | `FILE_DIGEST_MISMATCH:<t>` |
| row count | `ROW_COUNT_MISMATCH:<t>` |
| `meta.persisted-state.digest.v1` row digest | `ROW_DIGEST_MISMATCH:<t>` |

`read_grid_table_rows(bundle, table)` verifies the bundle and yields rows of
Grid tables only: Math/Terminan tables give `TABLE_NOT_OWNED_BY_GRID:<t>`,
unknown names `UNKNOWN_TABLE:<t>`, an absent optional table `TABLE_ABSENT:<t>`.

## Ingest

One SQLite `BEGIN IMMEDIATE` transaction for all Grid tables. Every row is
inserted with `ON CONFLICT DO NOTHING` and read back by primary key; the
read-back row is canonically re-encoded and must equal the bundle line
byte-for-byte. A different value under an existing key gives
`ROW_CONFLICT:<t>` and rolls back the whole ingest (nothing committed). The
receipt digests are computed from the read-back rows and must equal the
manifest (`ROW_DIGEST_MISMATCH:<t>`, `ROW_COUNT_MISMATCH:<t>`,
`RECEIPT_MANIFEST_MISMATCH`). An existing store table with another column
layout gives `STORE_SCHEMA_MISMATCH:<t>`.

Re-ingesting the same bundle (or a byte-identical copy) inserts nothing and
yields the same receipt bytes. An existing receipt file with other content is
refused (`RECEIPT_CONFLICT`) before the store is touched.

## Table-by-table disposition

Survey of existing Grid storage (`market_data/`): `sqlite_history.py`
(`HistoricalMarketReader`, frozen SQLite read model; no writer),
`capture_store.py` (PostgreSQL `market_data_execution_v1`,
`market_data_capture_v2`, `market_data_archive_checkpoint_v1`; writes only
with a raw-capture/ARCHIVE observation and blob provenance),
`archive_import.py` (Bybit CSV.gz blob importer into `capture_store`),
`trade_archive.py` / `trade_archive_audit.py` (offline file checks, no store),
`orderbook.py` / `orderbook_stream.py` (live in-memory book state, no store),
`schema.sql` (PostgreSQL `candles_1m`/`footprint_1m`, derived aggregates).

The `meta_import` store is a dedicated SQLite file (`--db`). Each Grid table
`<t>` is kept as `meta_import_<t>` with the pinned columns and primary key;
text, numeric and timestamp values stay the exact canonical strings, integers
and booleans are SQLite integers (booleans 0/1), jsonb is canonical JSON
text. Nothing is converted to float.

| Meta table | Disposition | Store / reason |
|---|---|---|
| candles | `MAPPED_TO_SQLITE_HISTORY_CANDLES` | Exact copy in `meta_import_candles`, plus the `candles` table read by `HistoricalMarketReader` (`symbol, timeframe, open_time` epoch ms, `open..volume` binary64 display values as in `numeric_dto.binary64`, `turnover` NULL, `complete` 0/1). Sub-millisecond `start_ts`, a pre-1970 time or a NULL value refuses the ingest (`CANDLE_PROJECTION_REFUSED`). A different projected value under an existing key is `ROW_CONFLICT:candles`. The PostgreSQL `candles_1m`/`ohlcv_1m` tables are not used: they need a live database and hold footprint-derived/1m-only fields Meta candles do not have. |
| executions | `PRESERVED_IN_META_IMPORT` | `capture_store.market_data_execution_v1` requires PostgreSQL and an ARCHIVE observation with blob identity and content digests; Meta executions have no such provenance and carry `received_ts`, which that table cannot hold. Not fabricated. |
| data_gaps | `PRESERVED_IN_META_IMPORT` | No Grid gap store (gaps are computed by `HistoricalMarketReader.coverage`). |
| orderbook_observations | `PRESERVED_IN_META_IMPORT` | Grid order books are live in-memory state (`orderbook.py`); `DatasetKind.ORDERBOOK_L2` has no historical store. |
| open_interest_samples | `PRESERVED_IN_META_IMPORT` | `HistoricalMarketReader` only reads an `open_interest` table whose full layout is not defined in Grid; no writer. |
| archive_sources | `PRESERVED_IN_META_IMPORT` | Grid archive provenance is the blob/observation model of `archive_import.py`; Meta source rows are kept as evidence, not re-asserted. |
| historical_trades | `PRESERVED_IN_META_IMPORT` | Same reason as executions (`market_data_execution_v1` requires archive observation provenance). |
| archive_import_checkpoints | `PRESERVED_IN_META_IMPORT` | Meta importer cursors; Grid's `market_data_archive_checkpoint_v1` is keyed by Grid import identity and is not resumed from Meta. |
| archive_coverage (optional) | `PRESERVED_IN_META_IMPORT` | No Grid coverage store; absent tables are recorded as `present: false`. |

Not ingested by Grid (refused): profiles (Math), paper_fills, level_map,
level_sync_journal, checkpoints (Terminan).

## Acceptance receipt

`grid.market_data.meta-import-receipt.v1`, canonical JSON (sorted keys,
compact, LF). It contains no time stamp or host data, so it is deterministic:

```
{"schema": "grid.market_data.meta-import-receipt.v1",
 "bundle_schema": "uni.donor-retirement.meta-export.v1",
 "digest_schema": "meta.persisted-state.digest.v1", "receiver": "grid",
 "source_label": "...", "manifest_sha256": "<sha256 of manifest.json>",
 "store": "sqlite:meta_import.v1",
 "tables": [{"table", "present", "row_count", "sha256", "disposition"}, ...],
 "source_status": "UNVERIFIED_LOCAL_READBACK",
 "execution_authority": false, "trading_authorized": false}
```

The operator compares `manifest_sha256` and each `(table, row_count, sha256)`
with the bundle manifest before retiring the source database. The receipt is
also stored in `meta_import_bundles`. Digests are local comparison evidence,
not a signed attestation.
