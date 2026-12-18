import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
REPOS = {'market_data': 'YehorBabenko88/bybit-cluster-grid',
         'math': 'YehorBabenko88/math', 'terminan': 'YehorBabenko88/Terminan',
         'unified_system': 'YehorBabenko88/unified-system'}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class PreparationBoundary(unittest.TestCase):
    def run_preparer(self, version, *, sidecars=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            output = root / 'output'; output.mkdir()
            artifacts = root / 'artifacts'; (artifacts / 'modules').mkdir(parents=True)
            modules = {}
            for name, repo in REPOS.items():
                raw = name.encode('ascii')
                fmt = 'zipapp' if name == 'terminan' else 'wheel'
                suffix = '.zip' if version == 4 else ('.pyz' if fmt == 'zipapp' else '.whl')
                path = 'modules/' + name + suffix
                (artifacts / path).write_bytes(raw)
                descriptor = dict(path=path, sha256=digest(raw), bytes=len(raw))
                if version == 5:
                    descriptor.update(format=fmt, source_manifest_sha256=digest(b'source'),
                                      runtime_lock_sha256=digest(b'lock'))
                    if sidecars:
                        (artifacts / 'modules' / (name + '.source.json')).write_bytes(b'source')
                        (artifacts / 'modules' / (name + '.lock.json')).write_bytes(b'lock')
                modules[name] = dict(version='1.0.0', commit='a'*40, tree='b'*40,
                                     api_major=1, dependencies={}, artifact=descriptor,
                                     provenance=dict(repository=repo, run_id='1', attempt=1,
                                                     workflow_sha='a'*40))
            manifest = dict(schema=f'unified.release.v{version}', release_id='review',
                            sequence=1, publisher_sha256='d'*64, modules=modules,
                            execution_authority=False, trading_authorized=False)
            template = root / 'template.json'; template.write_text(json.dumps(manifest))
            # In-tree when applied; source/ is the independently verified local subset.
            source = ROOT / 'source' if (ROOT / 'source' / 'unified_system').is_dir() else ROOT
            pins = {f'unified_system/{name}.py': digest((source / 'unified_system' / (name + '.py')).read_bytes())
                    for name in ('__init__', 'module_catalog', 'release_manifest')}
            pinfile = root / 'pins.json'; pinfile.write_text(json.dumps(pins))
            command = [sys.executable, '-I', '-S', '-B', str(source / 'scripts/prepare_unified_release.py'),
                       '--source-root', str(source), '--source-pins', str(pinfile),
                       '--source-pins-sha256', digest(pinfile.read_bytes()), '--template', str(template),
                       '--artifact-root', str(artifacts), '--output', str(output), '--publisher', 'd'*64]
            result = subprocess.run(command, capture_output=True, text=True, timeout=15)
            files = sorted(p.relative_to(output).as_posix() for p in output.rglob('*'))
            return result, files

    def test_v5_without_sidecars_refused_before_output(self):
        result, files = self.run_preparer(5)
        self.assertEqual((result.returncode, files), (1, []))
        self.assertIn('RELEASE_PREPARATION_REJECTED', result.stderr)

    def test_v5_unbound_sidecars_do_not_grant_preparation(self):
        result, files = self.run_preparer(5, sidecars=True)
        self.assertEqual((result.returncode, files), (1, []))
        self.assertIn('RELEASE_PREPARATION_REJECTED', result.stderr)

    def test_v4_historical_source_preparation_unchanged(self):
        result, files = self.run_preparer(4)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(files, ['modules'] + ['modules/' + n + '.zip' for n in sorted(REPOS)] + ['release.json'])
        self.assertIs(json.loads(result.stdout)['signed'], False)


if __name__ == '__main__':
    unittest.main()
