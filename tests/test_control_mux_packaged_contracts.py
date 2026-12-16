"""The control-mux pinned contracts must load from the installed package, not the repo root.

The installed UNI wheel previously failed to import control_mux.{codec,commands,
consul_store,http_api,reconciliation} with FileNotFoundError because the pinned
contracts were read via Path(__file__).parents[2] (release/ and docs/ are not in
the wheel). The package now carries byte-identical copies under
unified_system/control_mux/contracts/; the originals remain the provenance record.
"""
import fnmatch
import hashlib
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / 'unified_system'
CONTRACTS = PACKAGE / 'control_mux' / 'contracts'
ORIGINALS = {
    'control-mux-closed.schema.json': ROOT / 'release/contracts/control-mux-closed-review4/control-mux-closed.schema.json',
    'codec-bounds.json': ROOT / 'release/contracts/control-mux-closed-review4/codec-bounds.json',
    'operation-result-matrix.json': ROOT / 'release/contracts/control-mux-closed-review4/operation-result-matrix.json',
    'reconciliation-v3-review2.schema.json': ROOT / 'docs/control-mux/contracts/reconciliation-v3-review2.schema.json',
}
PINS = {
    'control-mux-closed.schema.json': '335cda8e5d451fd9ab90586b6f6a4d6fbaf5f52eabb5a11762d9100ed92fefdf',
    'codec-bounds.json': 'be9a0eb518ab14683cbb8e002e18f05e03d948b8c5d1537d635736bde8789203',
    'operation-result-matrix.json': '104039ed4383ad9bd34c25aaa5e73cf7bc1606f7d789a82a1962ebe40e65d6cd',
    'reconciliation-v3-review2.schema.json': 'a7c9730c6125320c537bd41ddb0d364cfc08eb92ec05d9eb20e73c956868c64e',
}


def _package_data():
    config = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf8'))
    return config['tool']['setuptools']['package-data']


def _wheel_like_tree(target):
    """Copy what setuptools would install: package .py files plus declared package-data."""
    data = _package_data()
    for path in sorted(PACKAGE.rglob('*')):
        if not path.is_file() or '__pycache__' in path.parts:
            continue
        relative = path.relative_to(ROOT)
        package_dir = path.parent
        included = path.suffix == '.py'
        while not included and package_dir != ROOT:
            name = '.'.join(package_dir.relative_to(ROOT).parts)
            inner = path.relative_to(package_dir).as_posix()
            included = any(fnmatch.fnmatch(inner, pattern) for pattern in data.get(name, ()))
            package_dir = package_dir.parent
        if included:
            out = target / relative
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, out)


class PackagedContractTests(unittest.TestCase):
    def test_package_copies_are_byte_identical_to_pinned_originals(self):
        for name, original in ORIGINALS.items():
            with self.subTest(name=name):
                packaged = (CONTRACTS / name).read_bytes()
                self.assertEqual(packaged, original.read_bytes())
                self.assertEqual(hashlib.sha256(packaged).hexdigest(), PINS[name])

    def test_package_data_declares_contracts(self):
        patterns = _package_data().get('unified_system.control_mux', ())
        for name in ORIGINALS:
            with self.subTest(name=name):
                self.assertTrue(any(fnmatch.fnmatch(f'contracts/{name}', p) for p in patterns))

    @unittest.skipIf(importlib.util.find_spec('jsonschema') is None, 'jsonschema not installed')
    def test_control_mux_imports_without_repository_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary) / 'site'
            cwd = Path(temporary) / 'cwd'
            cwd.mkdir()
            _wheel_like_tree(site)
            self.assertFalse((site / 'release').exists() or (site / 'docs').exists())
            probe = (
                'import sys;sys.path.insert(0,sys.argv[1]);'
                'import importlib,json;'
                'mods=["codec","commands","consul_store","http_api","reconciliation"];'
                'out={m:importlib.import_module("unified_system.control_mux."+m).__file__ for m in mods};'
                'print(json.dumps(out))'
            )
            result = subprocess.run([sys.executable, '-I', '-B', '-c', probe, str(site)], cwd=cwd,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr[-2000:])
            for name, path in __import__('json').loads(result.stdout).items():
                with self.subTest(module=name):
                    self.assertTrue(Path(path).is_relative_to(site))


if __name__ == '__main__':
    unittest.main()
