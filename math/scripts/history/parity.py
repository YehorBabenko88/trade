"""Independent pinned-source parity; no databases, servers or external services."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]
HISTORY = '3a9c542841e160f8b1924f155aaa2d1a676dfd04'
SCIENTIFIC = '1f97e56701c0fce01dc8dd05952111fa8df3f2d1'
KERNELS = ('history_timeseries.py', 'history_nonlinear.py', 'history_stochastic.py',
           'history_statistics.py', 'history_sizing.py', 'history_worker.py', 'history_timed_worker.py')


# Explicit source profiles; finite evidence is NOT original raw-byte parity.
ORIGINAL_KERNEL_SHA256={'python/history_timeseries.py': '0fe1848d0ba8b341c374456817f65ad4f3d86b7833bce3510d509a373b76729a', 'python/history_nonlinear.py': '1d300514b9cfcb7309dd4bb9f234d00e6dd4b28eb16e01b68f27425bbf266c9c', 'python/history_stochastic.py': 'cda119031acf375f3f7226722fe2eeccb292eaa93519a3781ad798d209cb5f65', 'python/history_statistics.py': 'c34418236c92f9cc47653efcd53a07d61ecc6b5f3de52b5ec99f8ff60f0f4ea4', 'python/history_sizing.py': 'ad050a83871842d9fa77559738dee7b71fd5ba75325bc3f633956729d460ef73', 'python/history_worker.py': 'c0f3f47f9613cd3bfde6e2b0a96e8f6a3c8699bfa9d162c98ad0f3166f9ddaba', 'python/history_timed_worker.py': '7eb2bd26b68f97ad3c6ea6180b55440fb9dcd4c12b2dace2502be439f0a1dd41'}
FINITE_STATISTICS_SHA256='c6db429dd77c88abe263c52dd0db4e5e76f321657dec53eb1ccec44280197371'
UNIFIED_STATISTICS_SHA256='c1cf9c4bd6abaf08ba36494751ff149a189bf197682bffbda5b489ec7a666419'

SIZING_PATH = 'python/history_sizing.py'
STATISTICS_PATH = 'python/history_statistics.py'
RESEARCH_PROFILE = 'observation-bootstrap-v4'
RESEARCH_STATISTICS_SHA256 = 'f0bf8ed71b3fea49062972a79788e6a8d17e6f525cdae55d2fa35b8b282d453b'
PROFILES = ('original-v1', 'finite-bootstrap-v2', 'unified-bootstrap-v3', RESEARCH_PROFILE)

def validate_kernel_profile(profile,original,current):
    paths={'python/'+name for name in KERNELS}
    if profile not in PROFILES:
        raise ValueError('UNKNOWN_HISTORY_KERNEL_PROFILE')
    current_paths = paths - {SIZING_PATH} if profile == RESEARCH_PROFILE else paths
    if type(original) is not dict or type(current) is not dict or set(original)!=paths or set(current)!=current_paths:
        raise ValueError('HISTORY_KERNEL_PROFILE_PATHS')
    hashes={};preserved={};changed=[]
    for path in sorted(paths):
        old=original[path]
        if path not in current_paths:
            if type(old) is not bytes or hashlib.sha256(old).hexdigest()!=ORIGINAL_KERNEL_SHA256[path]:
                raise ValueError('HISTORY_REFERENCE_PIN_MISMATCH:'+path)
            changed.append(path)
            continue
        new=current[path]
        if type(old) is not bytes or type(new) is not bytes:
            raise ValueError('HISTORY_KERNEL_PROFILE_BYTES')
        old_sha=hashlib.sha256(old).hexdigest();new_sha=hashlib.sha256(new).hexdigest()
        if old_sha!=ORIGINAL_KERNEL_SHA256[path]:
            raise ValueError('HISTORY_REFERENCE_PIN_MISMATCH:'+path)
        if profile == RESEARCH_PROFILE and path == STATISTICS_PATH:
            if new_sha != RESEARCH_STATISTICS_SHA256:
                raise ValueError('RESEARCH_KERNEL_PROFILE_PIN_MISMATCH:'+path)
        elif profile in ('finite-bootstrap-v2','unified-bootstrap-v3') and path==STATISTICS_PATH:
            pin=FINITE_STATISTICS_SHA256 if profile=='finite-bootstrap-v2' else UNIFIED_STATISTICS_SHA256
            if new_sha!=pin:
                marker='FINITE' if profile=='finite-bootstrap-v2' else 'UNIFIED'
                raise ValueError(marker+'_KERNEL_PROFILE_PIN_MISMATCH:'+path)
        elif old!=new:raise ValueError('HISTORICAL_KERNEL_SOURCE_MISMATCH:'+path)
        hashes[path]=new_sha
        if old==new:preserved[path]=new_sha
        else:changed.append(path)
    return {'kernel_profile':profile,'comparison_mode':{'original-v1':'ORIGINAL_RAW_BYTE_PARITY','finite-bootstrap-v2':'PINNED_FINITE_PROFILE_NOT_ORIGINAL_BYTE_PARITY','unified-bootstrap-v3':'PINNED_UNIFIED_PROFILE_NOT_ORIGINAL_BYTE_PARITY', RESEARCH_PROFILE:'PINNED_OBSERVATION_PROFILE_NOT_ORIGINAL_BYTE_PARITY'}[profile],
            'current_kernel_sha256':hashes,'preserved_original_kernel_sha256':preserved,'changed_kernel_paths':changed,
            'semantic_equivalence':'NOT_CLAIMED_BY_SOURCE_PROFILE','numerical_qualification':'SEPARATE_REQUIRED'}

# The integrated r81 kernels are not historical byte-equivalent. Keep the
# old profiles immutable and attest this approved cohort separately.
CANDIDATE_PROFILE = 'candidate-r82'
CANDIDATE_REFERENCE = '7b3697dc0a007a9ef5c783f5446abf1b4522c0c3'
CANDIDATE_BLOBS = {
    "python/history_nonlinear.py": "f65c91370957cb6fa8d7d3c025477f976e999206",
    "python/history_statistics.py": "6569c6afe7527bf09ca49128a641197bbda9f81b",
    "python/history_stochastic.py": "3e3b666336b00b010f99b4c4f9e1bff66d671b4a",
    "python/history_timed_worker.py": "32e265e880baae24fb759af027da649d9507b2e0",
    "python/history_timeseries.py": "2f016b1b3e50dde1e7d421a565bde0d734ed2853",
    "python/history_worker.py": "9e081c38b4f8de95306cf6738bdb3560fd6aa5c1"
}
CANDIDATE_CHANGED = ('python/history_sizing.py', 'python/history_statistics.py',
                     'python/history_stochastic.py', 'python/history_timeseries.py')


def blob_sha1(data):
    return hashlib.sha1(b'blob ' + str(len(data)).encode('ascii') + b'\0' + data).hexdigest()


def validate_candidate_profile(original, current):
    paths = {'python/' + name for name in KERNELS}
    if type(original) is not dict or set(original) != paths:
        raise ValueError('HISTORY_KERNEL_PROFILE_PATHS')
    if type(current) is not dict or set(current) != set(CANDIDATE_BLOBS):
        raise ValueError('CANDIDATE_KERNEL_PROFILE_PATHS')
    for path in sorted(paths):
        data = original[path]
        if type(data) is not bytes or hashlib.sha256(data).hexdigest() != ORIGINAL_KERNEL_SHA256[path]:
            raise ValueError('HISTORY_REFERENCE_PIN_MISMATCH:' + path)
    for path, oid in CANDIDATE_BLOBS.items():
        data = current[path]
        if type(data) is not bytes or blob_sha1(data) != oid:
            raise ValueError('CANDIDATE_KERNEL_PROFILE_PIN_MISMATCH:' + path)
    changed = sorted(p for p in paths if p not in current or original[p] != current[p])
    if changed != list(CANDIDATE_CHANGED):
        raise ValueError('CANDIDATE_KERNEL_CHANGED_PATHS')
    return {
        'kernel_profile': CANDIDATE_PROFILE,
        'candidate_reference': CANDIDATE_REFERENCE,
        'comparison_mode': 'PINNED_CANDIDATE_SOURCE_NOT_ORIGINAL_BYTE_PARITY',
        'current_kernel_sha256': {p: hashlib.sha256(v).hexdigest() for p, v in current.items()},
        'preserved_original_kernel_sha256': {p: hashlib.sha256(v).hexdigest() for p, v in current.items() if original[p] == v},
        'changed_kernel_paths': changed,
        'semantic_equivalence': 'NOT_CLAIMED_BY_SOURCE_PROFILE',
        'numerical_qualification': 'SEPARATE_REQUIRED',
    }


def git(*args):
    return subprocess.check_output(['git', '--no-replace-objects', '-C', str(ROOT), *args], timeout=30)


def scientific(root):
    script = """import {pathToFileURL} from 'node:url';import {readFileSync} from 'node:fs';
const root=process.argv[1];const {executeScientificGraph}=await import(pathToFileURL(root+'/src/scientific-engine.mjs'));
process.stdout.write(JSON.stringify(executeScientificGraph(JSON.parse(readFileSync(root+'/examples/scientific-composition.v21.json')))));"""
    return subprocess.check_output([shutil.which('node'), '--input-type=module', '-e', script, str(root)], timeout=15)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--kernel-profile',choices=PROFILES+(CANDIDATE_PROFILE,),default='original-v1')
    args=parser.parse_args()
    original={};current={}
    for name in KERNELS:
        path='python/'+name
        original[path]=git('show',HISTORY+':'+path)
        if args.kernel_profile in (RESEARCH_PROFILE, CANDIDATE_PROFILE) and path == SIZING_PATH:
            if git('ls-tree', 'HEAD', '--', path) or (ROOT / path).exists():
                raise ValueError('RETIRED_HISTORY_SIZING_PRESENT')
        else:
            current[path]=git('show','HEAD:./'+path)
    if args.kernel_profile == CANDIDATE_PROFILE:
        # Fixed source pins above identify the approved cohort, not a mutable
        # branch name. Refuse a dirty tracked checkout or any mismatching blob.
        if git('status', '--porcelain', '--untracked-files=no').strip():
            raise ValueError('CANDIDATE_DIRTY_SOURCE')
        for path, data in current.items():
            checked = (ROOT / path).read_bytes()
            if checked not in (data, data.replace(b'\n', b'\r\n')):
                raise ValueError('CANDIDATE_SOURCE_BYTES:' + path)
        profile=validate_candidate_profile(original,current)
    else:
        profile=validate_kernel_profile(args.kernel_profile,original,current)
    kernels=profile['preserved_original_kernel_sha256']
    with tempfile.TemporaryDirectory(prefix='math-scientific-parity-') as temp:
        archive = git('archive', SCIENTIFIC, '--', 'src', 'examples')
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(temp, filter='data')
        before = scientific(Path(temp))
    after = scientific(ROOT)
    if before != after: raise ValueError('SCIENTIFIC_RESULT_PARITY')
    out = ROOT / '.history-evidence'; out.mkdir(exist_ok=True)
    receipt = {'schema': 'math.history.scientific.parity.v1', 'head': git('rev-parse', 'HEAD').decode().strip(),
               'tree': git('rev-parse', 'HEAD^{tree}').decode().strip(),
               'history_reference': HISTORY, 'scientific_reference': SCIENTIFIC,
               'preserved_git_blob_sha256': kernels,
               'scientific_full_result_sha256': hashlib.sha256(after).hexdigest(),
               'status': 'PASS', 'source_authenticity': 'NOT_EVALUATED', 'trading_authorized': False}
    if args.kernel_profile == CANDIDATE_PROFILE:
        receipt.update(schema='math.history.scientific.candidate-parity.v1', **profile)
    elif args.kernel_profile == RESEARCH_PROFILE:
        receipt.update(schema='math.history.scientific.profile-parity.v4', **profile)
    elif args.kernel_profile!='original-v1':
        receipt.update(schema='math.history.scientific.profile-parity.v3' if args.kernel_profile=='unified-bootstrap-v3' else 'math.history.scientific.profile-parity.v2',**profile)
    (out / 'parity.json').write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding='utf8')
    print(json.dumps(receipt, sort_keys=True))


if __name__ == '__main__': main()
