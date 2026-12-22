"""Explicit installed Math scientific bundle qualification (not a runtime dependency)."""
import argparse
import base64
import hashlib
import importlib.metadata as metadata
import importlib.util
import json
from pathlib import Path
import subprocess
import sysconfig
import tomllib


def verify(source, expected_head):
    def git(*args):
        return subprocess.check_output(['git', '--no-replace-objects', '-C', str(source), *args], timeout=30)
    if git('rev-parse', 'HEAD').decode().strip() != expected_head:
        raise ValueError('SOURCE_HEAD_MISMATCH')
    manifest = tomllib.loads(git('show', 'HEAD:./pyproject.toml').decode('utf-8'))
    dist = metadata.distribution(manifest['project']['name'])
    if dist.version != manifest['project']['version'] or set(dist.metadata['Requires-Python'].split(',')) != set(manifest['project']['requires-python'].split(',')):
        raise ValueError('DISTRIBUTION_METADATA_MISMATCH')
    prefix = Path(sysconfig.get_path('data')).resolve()
    root = prefix / 'share' / 'math-sdk'
    expected = {}
    for directory, paths in manifest['tool']['setuptools']['data-files'].items():
        if directory == 'share/math-sdk' or directory.startswith('share/math-sdk/'):
            for path in paths:
                target = prefix / directory / Path(path).name
                if target in expected:
                    raise ValueError('DUPLICATE_BUNDLE_TARGET')
                expected[target] = path
    if not expected or dist.files is None:
        raise ValueError('BUNDLE_OR_RECORD_MISSING')
    records = {}
    for item in dist.files:
        target = Path(dist.locate_file(item)).resolve()
        if target.is_relative_to(root):
            if target in records:
                raise ValueError('DUPLICATE_RECORD_TARGET')
            records[target] = item
    if set(records) != set(expected) or {p for p in root.rglob('*') if p.is_file()} != set(expected):
        raise ValueError('BUNDLE_ROSTER_MISMATCH')
    def check(target, item, path):
        raw = target.read_bytes()
        digest = hashlib.sha256(raw).digest()
        record = base64.urlsafe_b64encode(digest).decode().rstrip('=')
        if item.hash is None or item.hash.mode != 'sha256' or item.hash.value != record or item.size != len(raw):
            raise ValueError('RECORD_MISMATCH:' + path)
        if raw != git('show', 'HEAD:./' + path):
            raise ValueError('SOURCE_BYTES_MISMATCH:' + path)
        return digest.hex()
    result = {path: check(target, records[target], path) for target, path in sorted(expected.items())}
    spec = importlib.util.find_spec('history_scientific_worker')
    workers = [item for item in dist.files if str(item) == 'history_scientific_worker.py']
    if spec is None or len(workers) != 1 or Path(spec.origin).resolve() != Path(dist.locate_file(workers[0])).resolve():
        raise ValueError('WORKER_NOT_FROM_RECORD')
    result['python/history_scientific_worker.py'] = check(Path(spec.origin), workers[0], 'python/history_scientific_worker.py')
    return {'head': expected_head, 'distribution': dist.metadata['Name'], 'version': dist.version,
            'requires_python': dist.metadata['Requires-Python'], 'files_sha256': result,
            'evidence': 'INSTALLED_RECORD_AND_COMMITTED_BYTES_ONLY'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('expected_head')
    args = parser.parse_args()
    print(json.dumps(verify(args.source.resolve(), args.expected_head), sort_keys=True))
