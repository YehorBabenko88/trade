"""F2 (unified-system#156): no TLS/private-key material in the tree or in built distributions.

Ported from donor meta_analyse gpt/f-meta-artifact-guard-20261126 (902db7e)
tests/test_no_private_key_material.py, blob 4b3ef7c03ea901ca6599bef8c1c9f4eec6924204.
Meta-only cases (removed Meta tls-loopback fixtures, Meta pyproject/MANIFEST.in
packaging) are not applicable to UNI, which has neither; all checker cases kept.
"""
import contextlib
import importlib.util
import io
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'check_no_private_key_material.py'
_spec = importlib.util.spec_from_file_location('check_no_private_key_material', SCRIPT)
checker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checker)

# Built at runtime so this file never contains a literal PEM header.
DASH = '-' * 5
PRIVATE = (DASH + 'BEGIN ' + 'PRIVATE KEY' + DASH + '\nZmFrZQ==\n' + DASH + 'END ' + 'PRIVATE KEY' + DASH + '\n').encode()
CERT = (DASH + 'BEGIN ' + 'CERTIFICATE' + DASH + '\nZmFrZQ==\n' + DASH + 'END ' + 'CERTIFICATE' + DASH + '\n').encode()


def _wheel(path, members):
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in members.items():
            archive.writestr(name, data)


def _sdist(path, members):
    with tarfile.open(path, 'w:gz') as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def _main(argv):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return checker.main(argv)


class NoPrivateKeyMaterialTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def mkdir(self, name):
        path = self.tmp / name
        path.mkdir()
        return path

    def test_tracked_tree_has_no_private_key_material(self):
        if not (ROOT / '.git').exists():
            self.skipTest('not a git checkout')
        findings, members = checker.check_tree(ROOT)
        self.assertGreater(members, 100)
        self.assertEqual(findings, [])

    def test_unified_system_sources_have_no_key_material(self):
        for path in (ROOT / 'unified_system').rglob('*'):
            if path.is_file() and '__pycache__' not in path.parts:
                self.assertEqual(checker.offending(path.name, path.read_bytes()), [], path)

    def test_checker_rejects_key_material_in_built_wheel_and_sdist(self):
        dirty = self.mkdir('dirty')
        _wheel(dirty / 'unified_system-0.1.0-py3-none-any.whl', {
            'unified_system/__init__.py': b'',
            'unified_system/fixture.key': b'opaque',
            'unified_system/data/blob.txt': PRIVATE,
        })
        _sdist(dirty / 'unified_system-0.1.0.tar.gz', {
            'unified_system-0.1.0/pyproject.toml': b'[project]\n',
            'unified_system-0.1.0/docs/tls-loopback/good.pem': CERT,
        })
        findings, members = checker.check_dist(dirty, True, True)
        self.assertEqual(members, 5)
        self.assertEqual(sorted(findings), [
            'unified_system-0.1.0-py3-none-any.whl!unified_system/data/blob.txt: pem-marker',
            'unified_system-0.1.0-py3-none-any.whl!unified_system/fixture.key: suffix',
            'unified_system-0.1.0.tar.gz!unified_system-0.1.0/docs/tls-loopback/good.pem: suffix,pem-marker',
        ])
        self.assertEqual(_main(['--dist', str(dirty), '--require-wheel', '--require-sdist']), 1)

    def test_checker_rejects_key_material_in_tracked_tree(self):
        repo = self.mkdir('repo')
        import subprocess
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        (repo / 'ok.txt').write_bytes(b'ok\n')
        (repo / 'leak.txt').write_bytes(PRIVATE)
        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
        findings, members = checker.check_tree(repo)
        self.assertEqual((findings, members), (['leak.txt: pem-marker'], 2))
        self.assertEqual(_main(['--git-tree', str(repo)]), 1)

    def test_checker_accepts_clean_distributions_and_refuses_missing_ones(self):
        clean = self.mkdir('clean')
        _wheel(clean / 'unified_system-0.1.0-py3-none-any.whl', {'unified_system/__init__.py': b'"""ok"""\n'})
        _sdist(clean / 'unified_system-0.1.0.tar.gz', {'unified_system-0.1.0/README.md': b'ok\n'})
        self.assertEqual(_main(['--dist', str(clean), '--require-wheel', '--require-sdist']), 0)
        empty = self.mkdir('empty')
        self.assertEqual(_main(['--dist', str(empty)]), 2)
        only_wheel = self.mkdir('only-wheel')
        _wheel(only_wheel / 'unified_system-0.1.0-py3-none-any.whl', {'unified_system/__init__.py': b''})
        self.assertEqual(_main(['--dist', str(only_wheel), '--require-wheel', '--require-sdist']), 2)

    def test_checker_rejects_oversized_wheel_member_without_extracting(self):
        dirty = self.mkdir('large-wheel')
        _wheel(dirty / 'unified_system-0.1.0-py3-none-any.whl', {
            'unified_system/oversized.bin': b'x' * (checker.MAX_MEMBER_BYTES + 1),
        })
        self.assertEqual(_main(['--dist', str(dirty)]), 2)

    def test_checker_rejects_archive_symlinks(self):
        dirty = self.mkdir('links')
        with tarfile.open(dirty / 'unified_system-0.1.0.tar.gz', 'w:gz') as archive:
            link = tarfile.TarInfo('unified_system-0.1.0/docs/external')
            link.type = tarfile.SYMTYPE
            link.linkname = '../../external'
            archive.addfile(link)
        self.assertEqual(_main(['--dist', str(dirty)]), 2)

    def test_checker_rejects_symlink_in_wheel(self):
        dirty = self.mkdir('wheel-link')
        with zipfile.ZipFile(dirty / 'unified_system-0.1.0-py3-none-any.whl', 'w') as archive:
            link = zipfile.ZipInfo('unified_system/external')
            link.create_system = 3
            link.external_attr = (0o120777 << 16)
            archive.writestr(link, '../../external')
        self.assertEqual(_main(['--dist', str(dirty)]), 2)

    def test_checker_rejects_oversized_sdist_member(self):
        dirty = self.mkdir('large-sdist')
        _sdist(dirty / 'unified_system-0.1.0.tar.gz', {
            'unified_system-0.1.0/large.bin': b'x' * (checker.MAX_MEMBER_BYTES + 1),
        })
        self.assertEqual(_main(['--dist', str(dirty)]), 2)

    def _with_total_bound(self, value):
        original = checker.MAX_TOTAL_BYTES
        checker.MAX_TOTAL_BYTES = value
        self.addCleanup(setattr, checker, 'MAX_TOTAL_BYTES', original)

    def test_checker_rejects_cumulative_zip_expansion(self):
        dirty = self.mkdir('total-large')
        self._with_total_bound(15)
        _wheel(dirty / 'unified_system-0.1.0-py3-none-any.whl', {
            'unified_system/first.bin': b'a' * 10,
            'unified_system/second.bin': b'b' * 10,
        })
        self.assertEqual(_main(['--dist', str(dirty)]), 2)

    def test_checker_rejects_cumulative_sdist_expansion(self):
        dirty = self.mkdir('total-sdist')
        self._with_total_bound(15)
        _sdist(dirty / 'unified_system-0.1.0.tar.gz', {
            'unified_system-0.1.0/first.bin': b'a' * 10,
            'unified_system-0.1.0/second.bin': b'b' * 10,
        })
        self.assertEqual(_main(['--dist', str(dirty)]), 2)


class PrivateKeyGuardWiringTests(unittest.TestCase):
    def test_offline_ci_runs_tracked_tree_guard_before_suite(self):
        text = (ROOT.parent / '.github' / 'workflows' / 'uni-tests.yml').read_text(encoding='utf-8')
        step = 'python scripts/check_no_private_key_material.py --git-tree .'
        self.assertIn(step, text)
        self.assertLess(text.index(step), text.index('python scripts/ci_unittest.py'))
        self.assertNotIn('secrets.', text)


if __name__ == '__main__':
    unittest.main()
