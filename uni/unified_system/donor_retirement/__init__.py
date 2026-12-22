"""Operator data-retirement tool for donor installs (owner decision D6).

Existing Meta installs keep their data in the ``meta_analyse`` PostgreSQL
schema. This package reads that schema read-only, issues deterministic
SHA256/row-count receipts per table, exports a versioned bundle
(``uni.donor-retirement.meta-export.v1``) mapped table-by-table to the
receiving owners (Grid, Math, Terminan) and delivers paper data into
Terminan's existing offline journal / fill archive APIs. It never drops,
deletes or updates the source schema; removing the source database stays a
separate, explicit operator step outside this tool.

Run ``python -m unified_system.donor_retirement --help``.
"""
from .meta_tables import EXPORT_CONTRACT, TABLES, receiver_map

__all__ = ["EXPORT_CONTRACT", "TABLES", "receiver_map"]
