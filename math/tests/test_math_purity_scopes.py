"""Purity policy for Math's Python modules (AST scan, no imports executed).

Math main's ``tests/test_math_sdk_ownership.py`` bans I/O imports in its pure
SDK kernels. This candidate line adds a backtest worker that legitimately does
I/O, so the policy is split into two explicit scopes:

* every module under ``python/`` is pure-kernel scope and may not import
  database, network, process or host-sampling modules (``BANNED``), unless it
* is listed in ``IO_MODULES`` with a one-line reason.

Every ``.py`` file under ``python/`` is in exactly one scope, so a new module
is pure by default. ``FILESYSTEM_MODULES`` documents pure-scope modules that
read or write local files (still subject to ``BANNED``).
"""
import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PYTHON = ROOT / 'python'

BANNED = ('sqlite3', 'psycopg', 'socket', 'requests', 'urllib.request', 'http.client',
          'subprocess', 'asyncpg', 'psutil')

# Adapters that may do database / process / host I/O. Path relative to python/.
# Only modules that really do such I/O are listed: the other files of
# math_backtest/persistence and math_backtest/runtime (package markers, the
# state-store Protocol, migrate_state, cluster_recovery, lifecycle,
# work_schedule) import none of BANNED and therefore stay in pure scope.
IO_MODULES = {
    'math_service.py': 'loopback HTTP adapter: accepts requests and invokes the pure SDK kernels',
    'math_backtest/__main__.py': 'CLI: reads request/history files, writes the result file, runs the worker',
    'math_backtest/service.py': 'wires the worker to SQLite/PostgreSQL state, result store and history files',
    'math_backtest/persistence/legacy_jobs.py': 'read-only copy of legacy PostgreSQL tables (SQL on a connection)',
    'math_backtest/persistence/postgres_state_store.py': 'PostgreSQL job/cluster state (psycopg)',
    'math_backtest/persistence/result_store.py': 'SQLite result store (sqlite3)',
    'math_backtest/persistence/sqlite_state_store.py': 'SQLite job state (sqlite3)',
    'math_backtest/runtime/housekeeping.py': 'deletes expired files under the worker root',
    'math_backtest/runtime/logging.py': 'writes JSONL worker logs',
    'math_backtest/runtime/system_resources.py': 'samples host resources (psutil, disk usage)',
    'math_backtest/runtime/worker.py': 'worker loop: threads, SQLite error handling, state store',
    'math_research/meta_profiles_ingest.py': 'ingests Meta profile exports from SQLite (sqlite3)',
    'history_scientific_worker.py': 'runs the installed Math scientific Node bundle (subprocess, pinned node, timeout)',
    'math_formal/lean_check.py': 'runs lake/lean on a proposed lemma (subprocess, timeout); UNAVAILABLE without Lean',
}

# Pure-scope modules that touch local files only (no BANNED import allowed).
FILESYSTEM_MODULES = {
    'math_backtest/research/organism_checkpoint.py': 'atomic JSON checkpoint write/read',
    'math_backtest/research/scientific_bootstrap.py': 'writes a bootstrap JSON export',
    'math_paper/paper.py': 'optional paper ledger path from TERMINAN_PAPER_LEDGER',
    'math_research/alphafold_training/runner.py': 'reads training input files',
}

# Modules the job contract requires to be pure (asserted explicitly so they
# can never be moved into IO_MODULES silently).
REQUIRED_PURE = (
    'market_math.py', 'market_compute_api.py', 'market_profile_math.py', 'financial_structure.py',
    'research_ml.py', 'research_ml_market_features.py', 'history_statistics.py',
    'math_backtest/contract.py', 'math_backtest/market_store.py', 'math_backtest/coverage.py',
    'math_backtest/datasets.py', 'math_backtest/engine/executor.py', 'math_backtest/engine/jobs.py',
    'math_backtest/strategies/base.py', 'math_backtest/strategies/registry.py',
    'math_backtest/strategies/builtin/legacy_grid.py', 'math_backtest/research/statistics.py',
)


def banned_imports(source, filename='<module>'):
    """Names in ``BANNED`` (or submodules) imported by ``source``.

    Covers ``import x``, ``from x import y``, ``from urllib import request``,
    ``__import__('x')`` and ``importlib.import_module('x')`` with literal names.
    """
    found = set()

    def check(name):
        for banned in BANNED:
            if name == banned or name.startswith(banned + '.'):
                found.add(name)

    for node in ast.walk(ast.parse(source, filename)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                check(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            check(node.module)
            for alias in node.names:
                check(f'{node.module}.{alias.name}')
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) \
                and isinstance(node.args[0].value, str):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ''
            if name in ('__import__', 'import_module'):
                check(node.args[0].value)
    return sorted(found)


def all_modules():
    return sorted(p.relative_to(PYTHON).as_posix() for p in PYTHON.rglob('*.py')
                  if '__pycache__' not in p.parts)


class PurityScopeTest(unittest.TestCase):
    def test_pure_scope_has_no_io_imports(self):
        violations = {}
        for rel in all_modules():
            if rel in IO_MODULES:
                continue
            hits = banned_imports((PYTHON / rel).read_text(encoding='utf-8'), rel)
            if hits:
                violations[rel] = hits
        self.assertEqual(violations, {})

    def test_declared_modules_exist(self):
        modules = set(all_modules())
        for rel in (*IO_MODULES, *FILESYSTEM_MODULES, *REQUIRED_PURE):
            self.assertIn(rel, modules, rel)
        self.assertFalse(set(IO_MODULES) & set(FILESYSTEM_MODULES))
        self.assertFalse(set(IO_MODULES) & set(REQUIRED_PURE))
        for reason in (*IO_MODULES.values(), *FILESYSTEM_MODULES.values()):
            self.assertTrue(reason.strip() and '\n' not in reason)

    def test_io_allowlist_is_confined_to_adapter_locations(self):
        for rel in IO_MODULES:
            self.assertTrue(rel.startswith(('math_backtest/persistence/', 'math_backtest/runtime/'))
                            or rel in ('math_backtest/__main__.py', 'math_backtest/service.py',
                                       'math_research/meta_profiles_ingest.py',
                                       'math_service.py',
                                       'history_scientific_worker.py',
                                       'math_formal/lean_check.py'), rel)

    def test_scanner_detects_every_import_form(self):
        cases = {
            'import sqlite3': ['sqlite3'],
            'import psycopg.sql': ['psycopg.sql'],
            'from socket import socket': ['socket', 'socket.socket'],
            'from urllib import request': ['urllib.request'],
            'from http import client': ['http.client'],
            'import urllib.request as r': ['urllib.request'],
            'def f():\n    import subprocess': ['subprocess'],
            "__import__('asyncpg')": ['asyncpg'],
            "import importlib\nimportlib.import_module('psutil')": ['psutil'],
            'import requests': ['requests'],
            'import json, urllib.parse\nfrom http import HTTPStatus': [],
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(banned_imports(source), expected)


if __name__ == '__main__':
    unittest.main()
