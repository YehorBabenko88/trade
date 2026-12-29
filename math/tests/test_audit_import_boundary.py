"""Importing source research commands must not replace the installed SDK."""
import subprocess
import sys
from pathlib import Path

import pytest


def test_audit_commands_keep_the_installed_sdk_boundary():
    pytest.importorskip("numpy")
    root = Path(__file__).resolve().parents[1]
    code = """
import importlib, pathlib, sys
root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root / 'scripts'))
for name in ('books', 'catalogue', 'run_conditions', 'run_guards', 'run_templates', 'run_book', 'guard_book'):
    importlib.import_module('strategy_audit.' + name)
assert root / 'python' not in [pathlib.Path(p).resolve() for p in sys.path], 'audit command shadows SDK'
import math_backtest, market_compute_api
assert not pathlib.Path(math_backtest.__file__).resolve().is_relative_to(root / 'python')
assert not pathlib.Path(market_compute_api.__file__).resolve().is_relative_to(root / 'python')
"""
    result = subprocess.run([sys.executable, "-I", "-c", code, str(root)], capture_output=True,
                            text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
