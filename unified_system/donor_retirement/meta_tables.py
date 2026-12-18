"""Explicit ownership map for every table of the retired ``meta_analyse`` schema.

Owner decision D6 (2026-12-13): existing Meta installs keep their data in the
``meta_analyse`` PostgreSQL schema. UNI reads that schema once, read-only, and
hands each table to exactly one receiving owner:

* Grid (market_data owner): candles, raw executions, gaps, order book and open
  interest observations, verified historical trade archives.
* Math (compute owner): persisted volume profiles.
* Terminan (paper journal / MetaScalp level owner): paper fills, level map,
  level sync journal and Meta runtime stream cursors.

Column lists and types are pinned to the donor DDL, identical on every donor
branch (meta_analyse ``src/meta_analyse/{storage,market_store,raw_store,
storage_migrations,sync_journal}.py``; content branch
gpt/f-meta-artifact-guard-20261126 @ 902db7e, storage.py blob
4dfeda0fa3904949f5bf466fe6f6b384a0e8c8df, market_store.py blob
851d3afe5042b1386c2910291ad8748cfdaf1c93, raw_store.py blob
b6ce32d8f5e2b2d1d7cfcf6e9ee3184670767d4b, storage_migrations.py blob
9a8cc2da4fa9c5a3c7d4688948d3d5b984e44381, sync_journal.py blob
f1a6fb3b38832b628e34138f0b0047e3649c8728). Tables created by
``storage_migrations.py`` are absent on 8 older donor branches, so they are
``optional``: an install without them is recorded as ``present: false``
instead of being refused.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType

SOURCE_SCHEMA = "meta_analyse"

GRID = "grid"
MATH = "math"
TERMINAN = "terminan"
RECEIVERS = (GRID, MATH, TERMINAN)

# PostgreSQL information_schema.columns.data_type spellings.
TEXT = "text"
INTEGER = "integer"
BIGINT = "bigint"
NUMERIC = "numeric"
BOOLEAN = "boolean"
JSONB = "jsonb"
TIMESTAMPTZ = "timestamp with time zone"
COLUMN_TYPES = frozenset((TEXT, INTEGER, BIGINT, NUMERIC, BOOLEAN, JSONB, TIMESTAMPTZ))

# Receiving contracts. Terminan paper_fills is bound to an existing receiver
# API; everything else is ingested from the versioned UNI export file contract.
EXPORT_CONTRACT = "uni.donor-retirement.meta-export.v1"
TERMINAN_META_FILLS = "terminan.paper_ledger.PaperReplayLedger.import_meta_fills"


@dataclass(frozen=True)
class MetaTable:
    name: str
    columns: tuple  # ((column_name, data_type), ...) in ordinal order
    order_by: tuple  # strictly increasing unique key (the table primary key)
    receiver: str
    receiver_contract: str
    disposition: str  # INGEST or ARCHIVE_ONLY
    optional: bool = False

    @property
    def column_names(self):
        return tuple(name for name, _ in self.columns)

    @property
    def key_width(self):
        return len(self.order_by)

    @property
    def select_sql(self):
        types = dict(self.columns)
        order = ",".join(
            f'{column} COLLATE "C"' if types[column] == TEXT else column
            for column in self.order_by
        )
        return (f"SELECT {','.join(self.column_names)} "
                f"FROM {SOURCE_SCHEMA}.{self.name} ORDER BY {order}")


def _t(name, columns, order_by, receiver, contract=EXPORT_CONTRACT,
       disposition="INGEST", optional=False):
    names = tuple(column for column, _ in columns)
    assert all(kind in COLUMN_TYPES for _, kind in columns), name
    assert set(order_by) <= set(names), name
    assert receiver in RECEIVERS, name
    return MetaTable(name, tuple(columns), tuple(order_by), receiver, contract,
                     disposition, optional)


_TABLES = (
    # Grid: market data.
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
    # Math: computed volume profiles.
    _t("profiles", (("symbol", TEXT), ("start_ts", TIMESTAMPTZ), ("poc", NUMERIC),
                    ("volume", NUMERIC), ("buy_volume", NUMERIC), ("sell_volume", NUMERIC),
                    ("profile", JSONB), ("quality", TEXT)),
       ("symbol", "start_ts"), MATH),
    # Terminan: paper journal, MetaScalp levels, Meta runtime cursors.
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

TABLES = MappingProxyType({table.name: table for table in _TABLES})
# Deterministic export order: by receiver, then table name.
EXPORT_ORDER = tuple(sorted(TABLES, key=lambda name: (TABLES[name].receiver, name)))

SCHEMA_SQL = (
    "SELECT table_name,column_name,data_type FROM information_schema.columns "
    f"WHERE table_schema = '{SOURCE_SCHEMA}' "
    'ORDER BY table_name COLLATE "C",ordinal_position'
)


def receiver_map():
    """Return {receiver: [table, ...]} for documentation and operator output."""
    result = {receiver: [] for receiver in RECEIVERS}
    for name in EXPORT_ORDER:
        result[TABLES[name].receiver].append(name)
    return result
