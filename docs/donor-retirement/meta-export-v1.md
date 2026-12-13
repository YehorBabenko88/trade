# Meta data retirement: `uni.donor-retirement.meta-export.v1`

Owner decision D6 (2026-12-13). Existing Meta installs keep their data in the
`meta_analyse` PostgreSQL schema. UNI owns the operator tool that reads that
schema **read-only**, issues receipts and hands each table to its receiving
owner. The tool never drops, deletes or updates anything in the source;
removing the source database is a separate, explicit operator step after the
receivers have acknowledged their data.

Code: `unified_system/donor_retirement/` (ported from donor meta_analyse
`gpt/f-meta-artifact-guard-20261126` @ 902db7e: `retirement_receipt.py` blob
daeb22df272ef8cd04cf45f3fe316cc01bcb9a47, `offline_paper_delivery.py` blob
a537ca2d8d7abad42c67fcc179854e140b4b81c8).

## Operator commands

```
export UNIFIED_META_SOURCE_DSN='host=... dbname=meta user=readonly_role'
python -m unified_system.donor_retirement map
python -m unified_system.donor_retirement receipt --expected-database meta --table paper_fills
python -m unified_system.donor_retirement export  --expected-database meta --label meta-ls5-2026-12 --out D:\retire\meta-ls5
python -m unified_system.donor_retirement verify D:\retire\meta-ls5
python -m unified_system.donor_retirement terminan-import-fills D:\retire\meta-ls5 --ledger <terminan paper ledger> --source-id meta-ls5-2026-12
python -m unified_system.donor_retirement deliver-paper <meta.paper.source.v1 file> <sha256> <terminan paper ledger>
```

The DSN is read from an environment variable and never printed. The source
connection uses `default_transaction_read_only=on`. A connection to a database
other than `--expected-database` is refused. Every statement must match a
fixed allowlist: the generated `SELECT`s, the `information_schema.columns`
query and `SET TRANSACTION ... READ ONLY`. Any other SQL is refused with
`SOURCE_STATEMENT_REFUSED` before it reaches the driver. A read-only database
role is still recommended.

## Table ownership

| Table | Receiver | Contract | Disposition |
|---|---|---|---|
| candles, executions, data_gaps, orderbook_observations, open_interest_samples | Grid (market_data) | export v1 JSONL | INGEST |
| archive_sources, historical_trades, archive_import_checkpoints, archive_coverage (optional: absent on older installs) | Grid (market_data) | export v1 JSONL | INGEST |
| profiles | Math | export v1 JSONL | INGEST |
| paper_fills | Terminan | `terminan.paper_ledger.PaperReplayLedger.import_meta_fills` (Terminan main 91c7f5e) | INGEST |
| level_map, level_sync_journal | Terminan (MetaScalp level ownership) | export v1 JSONL | INGEST |
| checkpoints | Terminan | export v1 JSONL | ARCHIVE_ONLY (Meta runtime cursors; no receiver resumes them) |

Any table found in `meta_analyse` that is not in this map refuses the export
(`UNMAPPED_TABLE:<name>`), so no table can be left behind silently. A required
table that is missing gives `MISSING_TABLE:<name>`. Columns that differ from
the pinned donor DDL in name, type or order give `SCHEMA_DRIFT:<name>`.

## Bundle layout

```
manifest.json            canonical JSON: UTF-8, ASCII-escaped, sorted keys, compact separators, one trailing LF
manifest.json.sha256     lowercase hex SHA256 of manifest.json, then LF
tables/<receiver>/<table>.jsonl
```

All tables come from one `REPEATABLE READ, READ ONLY` snapshot. The bundle is
written to `<out>.partial`, verified by a full readback, then renamed. An
existing target is refused. The bundle contains no time stamps, host names or
credentials, so the same source rows and label give byte-identical bundles.

### Rows

One row per line, encoded as a canonical JSON array in the pinned column order.
Rows are ordered strictly by the table primary key; text keys use `COLLATE "C"`,
i.e. code-point order.

* `numeric`: decimal string exactly as stored (e.g. `"102.0000"`); NaN and
  Infinity are refused.
* `timestamp with time zone`: UTC ISO 8601 with microseconds,
  `YYYY-MM-DDTHH:MM:SS.ffffff+00:00`. Naive values are refused.
* `integer`, `bigint`: JSON integer. `text`: JSON string.
* `boolean`: JSON `true`/`false`, allowed only in boolean columns.
* `jsonb`: the JSON value with sorted keys; only finite numbers are allowed.
* SQL NULL: JSON `null`.
* A row longer than 262144 bytes is refused.

### Manifest

```
{"schema": "uni.donor-retirement.meta-export.v1", "source_schema": "meta_analyse",
 "source_label": "<[A-Za-z0-9_.:-]{1,128}>", "digest_schema": "meta.persisted-state.digest.v1",
 "snapshot": "REPEATABLE_READ_READ_ONLY", "source_status": "UNVERIFIED_LOCAL_READBACK",
 "execution_authority": false, "trading_authorized": false,
 "receivers": {"grid": [...], "math": [...], "terminan": [...]},
 "tables": [ {"table", "receiver", "receiver_contract", "disposition", "optional", "present",
              "columns": [[name, pg_type], ...], "order_by": [...], "file",
              "row_count", "sha256", "file_sha256", "file_bytes"}, ... ]}
```

Tables are sorted by receiver, then by table name. An absent optional table
has `present: false`, `file: null`, `row_count: 0` and `sha256: null`.

### Digests

* `sha256` is the donor `meta.persisted-state.digest.v1` row digest:
  `SHA256("meta.persisted-state.digest.v1\0" + table + "\0" + Σ(len(row) as 4-byte big-endian + row))`,
  where `row` is the JSONL line without its LF. For `paper_fills` this is the
  same value that Terminan's `import_meta_fills` recomputes and checks. It also
  equals the `receipt` command's output on the same snapshot.
* `file_sha256` is the SHA256 of the JSONL file bytes.

These digests are local comparison evidence. They are not a signed attestation.

## Receiver ingestion

1. Run `verify_export_bundle(dir)`, or the `verify` command, before using any
   data. It recomputes the manifest digest, every file digest, every row
   digest and row count, checks rows are canonical, rebuilds the manifest from
   the pinned map and rejects extra files or symlinks. Each failure has its own
   error code: `MANIFEST_DIGEST_MISMATCH`, `FILE_DIGEST_MISMATCH:<t>`,
   `ROW_DIGEST_MISMATCH:<t>`, `ROW_COUNT_MISMATCH:<t>`,
   `MANIFEST_MAPPING_MISMATCH`, `NONCANONICAL_ROW:<t>` or
   `UNEXPECTED_BUNDLE_FILE:<f>`.
2. Use `read_table_rows(dir, table)` to read the canonical rows of your own
   tables only.
3. Terminan: `terminan-import-fills` delivers `paper_fills` to
   `PaperReplayLedger.import_meta_fills` together with the manifest receipt.
   Terminan recomputes the digest, and a retry with the same `--source-id` is
   idempotent. Offline paper fixtures (`meta.paper.source.v1`) are replayed
   into `terminan.paper_journal.PaperJournal` with `deliver-paper`.
4. Grid and Math ingest their JSONL files with their own writers. They must
   record the `(table, row_count, sha256)` they accepted, so the operator can
   compare it with the manifest before retiring the source database.
