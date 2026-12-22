"""Operator CLI: ``python -m unified_system.donor_retirement <command>``.

Commands (all print one JSON document on stdout):
  map                         table -> receiver mapping (no DB access)
  receipt --table T           one meta.persisted-state.digest.v1 receipt
  export --out DIR --label L  full v1 bundle of the meta_analyse schema
  verify DIR                  full readback of a bundle
  terminan-import-fills DIR --ledger PATH --source-id ID
                              deliver exported paper_fills to Terminan
  deliver-paper SOURCE SHA256 LEDGER
                              offline paper fixture -> Terminan journal

Source commands read the DSN from the environment variable named by
``--dsn-env`` (default UNIFIED_META_SOURCE_DSN) and require
``--expected-database``. Nothing is ever written to the source database.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .meta_tables import TABLES, receiver_map


def _source(args):
    from .pg_source import PostgresReadOnlySource

    dsn = os.environ.get(args.dsn_env)
    if not dsn:
        raise SystemExit(f"environment variable {args.dsn_env} is not set")
    return PostgresReadOnlySource(dsn, args.expected_database)


def _add_source(parser):
    parser.add_argument("--dsn-env", default="UNIFIED_META_SOURCE_DSN")
    parser.add_argument("--expected-database", required=True)


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m unified_system.donor_retirement",
                                     description="Read-only Meta data retirement tool")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("map")
    receipt = sub.add_parser("receipt")
    _add_source(receipt)
    receipt.add_argument("--table", required=True, choices=sorted(TABLES))
    export = sub.add_parser("export")
    _add_source(export)
    export.add_argument("--out", type=Path, required=True)
    export.add_argument("--label", required=True)
    export.add_argument("--require-all-tables", action="store_true")
    verify = sub.add_parser("verify")
    verify.add_argument("bundle", type=Path)
    fills = sub.add_parser("terminan-import-fills")
    fills.add_argument("bundle", type=Path)
    fills.add_argument("--ledger", type=Path, required=True)
    fills.add_argument("--source-id", required=True)
    paper = sub.add_parser("deliver-paper")
    paper.add_argument("source", type=Path)
    paper.add_argument("source_sha256")
    paper.add_argument("ledger", type=Path)
    return parser


def run(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "map":
        return {name: {"receiver": spec.receiver, "receiver_contract": spec.receiver_contract,
                       "disposition": spec.disposition, "optional": spec.optional}
                for name, spec in sorted(TABLES.items())} | {"_receivers": receiver_map()}
    if args.command == "receipt":
        from .retirement_receipt import persisted_state_receipt
        return persisted_state_receipt(_source(args), args.table)
    if args.command == "export":
        from .meta_export import export_meta_schema, receiver_summary
        manifest = export_meta_schema(_source(args), args.out, source_label=args.label,
                                      allow_missing_optional=not args.require_all_tables)
        return receiver_summary(manifest)
    if args.command == "verify":
        from .meta_export import receiver_summary, verify_export_bundle
        return receiver_summary(verify_export_bundle(args.bundle))
    if args.command == "terminan-import-fills":
        from terminan.paper_ledger import PaperReplayLedger
        from .meta_export import import_paper_fills_to_terminan
        return import_paper_fills_to_terminan(args.bundle, PaperReplayLedger(args.ledger),
                                              args.source_id)
    from .offline_paper_delivery import deliver
    return deliver(args.source, args.source_sha256, args.ledger)


def main(argv=None):
    print(json.dumps(run(argv), sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
