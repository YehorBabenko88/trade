"""Bounded joint historical v1.1 / scientific v2.1 worker using the single Math-owned Node bundle.

Argument 1 is the operator-pinned Node executable, never an input JSON command.
The caller must independently admit the Grid envelope and pin the installed Math artifact and Node executable.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig

# -I excludes the script directory; import only this committed sibling directory.
if __spec__ is None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from history_contract import evaluate_timed_request, digest
from history_worker import canonical

LIMIT = 2 * 1024 * 1024


def _runner():
    # The wheel installs the exact canonical source files as data, preserving
    # their relative imports. Only explicit source-script invocation may use
    # the checkout; installed module invocation must not fall back to it.
    if __spec__ is None:
        root = Path(__file__).resolve().parents[1]
    else:
        root = Path(sysconfig.get_path("data")) / "share" / "math-sdk"
    runner = root / "scripts" / "history" / "scientific-stdio.mjs"
    if not runner.is_file():
        raise ValueError("SCIENTIFIC_BUNDLE_UNAVAILABLE")
    return runner


def evaluate_joint(q, node):
    if (type(q) is not dict or set(q) != {'schema', 'history', 'graph'} or
            q['schema'] != 'math.history.scientific.request.v1'):
        raise ValueError('JOINT_SCHEMA')
    history = evaluate_timed_request(q['history'])
    h, g = q['history'], q['graph']
    if history['forecast_target_event_end_ms'] <= h['decision_ms']:
        raise ValueError('HORIZON_ALREADY_KNOWN')
    if (type(g) is not dict or set(g) != {'nodes', 'edges', 'outputs'} or
            type(g['nodes']) is not list or any(type(n) is not dict or
            n.get('kind') == 'source' or n.get('id') == 'history' for n in g['nodes'])):
        raise ValueError('EXTERNAL_SOURCE_DENIED')
    rows = h['rows']
    # Event end, first availability and source event bounds remain different clocks.
    source = {'id': 'history', 'kind': 'source', 'type': 'series',
              'unit': h['units']['price'], 'values': [r['close'] for r in rows],
              'timestamps': [r['event_end_ms'] for r in rows],
              'availableAt': [r['available_at_ms'] for r in rows],
              'provenance': {'sourceId': h['source']['identity'],
                             'version': h['source']['source_revision'],
                             'sha256': history['prefix_digest']}}
    graph = {'schema': 'math.scientific.graph.v2', 'mode': 'HISTORICAL_RESEARCH',
             'execution_authority': False, 'asOf': h['decision_ms'],
             'nodes': [source] + g['nodes'], 'edges': g['edges'], 'outputs': g['outputs']}
    raw = canonical(graph)
    if len(raw) > 262144:
        raise ValueError('GRAPH_LIMIT')
    executable = Path(node)
    if not executable.is_absolute() or not executable.is_file():
        raise ValueError("SCIENTIFIC_NODE_UNAVAILABLE")
    runner = _runner()
    # Do not let inherited Node preload configuration change the pinned engine.
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in {"NODE_OPTIONS", "NODE_PATH"}}
    p = subprocess.run([str(executable), '--max-old-space-size=128', str(runner)], input=raw,
                       capture_output=True, timeout=8, cwd=runner.parent, env=env)
    if p.returncode or len(p.stdout) > LIMIT:
        raise ValueError('SCIENTIFIC_FAILED')
    scientific = json.loads(p.stdout)
    if (type(scientific) is not dict
            or scientific.get("schema") != "math.scientific.result.v2"
            or scientific.get("status") != "RESEARCH_ONLY"
            or any(scientific.get(k) is not False for k in
                   ("execution_authority", "training_authorized", "trading_authorized"))):
        raise ValueError("SCIENTIFIC_RESULT_REFUSED")
    result = {'schema': 'math.history.scientific.result.v1', 'api_revision': 'history-1.1+scientific-2.1',
              'request_digest': digest(q), 'history': history, 'scientific': scientific,
              'provenance': {k: h[k] for k in ('dataset_id', 'dataset_fingerprint', 'source',
                              'market', 'units', 'decision_ms', 'rows')},
              'source_authenticity': 'NOT_EVALUATED_BY_MATH', 'training_authorized': False,
              'execution_authority': False, 'trading_authorized': False}
    if len(canonical(result)) > 2 * LIMIT:
        raise ValueError('RESULT_LIMIT')
    return result


def main():
    try:
        raw = sys.stdin.buffer.read(LIMIT + 1)
        if len(raw) > LIMIT or len(sys.argv) != 2:
            raise ValueError('INPUT_LIMIT')
        result = evaluate_joint(json.loads(raw), sys.argv[1])
        sys.stdout.buffer.write(canonical(result))
    except subprocess.TimeoutExpired:
        # Distinguish an exhausted execution budget from invalid input or engine refusal.
        # No partial result or child diagnostics cross the stdio boundary.
        sys.stderr.write('JOINT_SCIENTIFIC_TIMEOUT\n')
        return 2
    except (ValueError, TypeError, KeyError, OSError, OverflowError, subprocess.SubprocessError):
        sys.stderr.write('JOINT_REQUEST_REJECTED\n')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
