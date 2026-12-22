"""Relocation guards: no Grid internals, optional dependencies stay optional."""
import ast
import pathlib
import subprocess
import sys

import math_backtest

PACKAGE = pathlib.Path(math_backtest.__file__).parent
FORBIDDEN = ('grid', 'market_data')


def test_no_grid_or_market_data_imports():
    offenders = []
    for path in PACKAGE.rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            offenders += [f'{path.relative_to(PACKAGE)}:{n}' for n in names if n.split('.')[0] in FORBIDDEN]
    assert offenders == []


def test_package_and_service_import_without_optional_dependencies():
    blocked = ('psycopg', 'psutil', 'asyncpg', 'numpy')
    code = (
        'import sys\n'
        f'for name in {blocked!r}: sys.modules[name] = None\n'
        'import math_backtest, math_backtest.service, math_backtest.persistence.postgres_state_store\n'
        'import math_backtest.market_store, math_backtest.research.runner\n'
        f'assert not any(sys.modules.get(n) for n in {blocked!r})\n'
    )
    subprocess.run([sys.executable, '-c', code], check=True, cwd=PACKAGE.parent)
