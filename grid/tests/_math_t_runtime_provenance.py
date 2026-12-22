"""Local interpreter admission only; J owns exact wheel/source SHA and lab receipts."""
import json
import pathlib
import subprocess


_PROBE = r'''
import base64, hashlib, importlib.metadata as md, importlib.util, json, pathlib, sys, sysconfig
name, package, entry = sys.argv[1:]
root = pathlib.Path(sys.prefix).resolve()
if root == pathlib.Path(sys.base_prefix).resolve():
    raise SystemExit('dedicated virtual environment required')
paths = {pathlib.Path(sysconfig.get_path(k)).resolve() for k in ('purelib', 'platlib')}
dist = md.distribution(name)
files = {str(f).replace('\\', '/'): f for f in (dist.files or ())}
meta = [f for k, f in files.items() if k.endswith('.dist-info/METADATA')]
if len(meta) != 1:
    raise SystemExit('installed dist-info RECORD required')
# Validate the actual import origin, and the CLI/server file it will use.
spec = importlib.util.find_spec(package)
if spec is None or spec.origin is None:
    raise SystemExit('runtime module absent')
origin = pathlib.Path(spec.origin).resolve()
for key in (str(meta[0]).replace('\\', '/'), package + '/__init__.py', package + '/' + entry):
    f = files.get(key)
    if f is None or f.hash is None or f.hash.mode != 'sha256':
        raise SystemExit('installed RECORD hash missing: ' + key)
    p = pathlib.Path(dist.locate_file(f)).resolve()
    if not any(p.is_relative_to(s) and s.is_relative_to(root) for s in paths):
        raise SystemExit('runtime outside dedicated site-packages: ' + key)
    if key.endswith('/__init__.py') and p != origin:
        raise SystemExit('import origin does not match installed RECORD')
    got = base64.urlsafe_b64encode(hashlib.sha256(p.read_bytes()).digest()).decode().rstrip('=')
    if got != f.hash.value:
        raise SystemExit('installed RECORD hash mismatch: ' + key)
# The tested wheel is already authorized for execution. Resolve the real
# submodule after package initialization, not just its RECORD pathname.
entry_spec = importlib.util.find_spec(package + '.' + entry[:-3])
expected_entry = pathlib.Path(dist.locate_file(files[package + '/' + entry])).resolve()
if (entry_spec is None or entry_spec.origin is None or
        pathlib.Path(entry_spec.origin).resolve() != expected_entry):
    raise SystemExit('entrypoint import origin does not match installed RECORD')
print(json.dumps({'prefix': str(root), 'distribution': name, 'version': dist.version, 'origin': str(origin)}))
'''


def probe_runtime(python, distribution, package, entry, env, cwd):
    proc = subprocess.run([python, '-I', '-c', _PROBE, distribution, package, entry],
                          env=env, cwd=cwd, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise AssertionError(f'{distribution} runtime admission failed: {proc.stderr.strip()}')
    return json.loads(proc.stdout)


def verify_runtime_pair(math, terminan, env, cwd):
    m = probe_runtime(math, 'math-sdk', 'math_backtest', '__main__.py', env, cwd)
    t = probe_runtime(terminan, 'unified-terminan', 'terminan', 'server.py', env, cwd)
    if pathlib.Path(m['prefix']) == pathlib.Path(t['prefix']):
        raise AssertionError('Math and Terminan share one virtual environment')
    return m, t
