"""G95 review-only acceptance witness; not a new product implementation."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from math_backtest.research import organism_checkpoint as checkpoint
from math_backtest.research.organism_controller import ScientificOrganismController


def seeded(potential=.2):
    org = ScientificOrganismController()
    org.brain.potential = potential
    g = org.structural_state_graph
    for i, state in enumerate(('A', 'B', 'A', 'C'), 1):
        g.observe_state(state, regime='R', sequence=i)
    return org


def rewrite(path, payload):
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    path.write_text(json.dumps({'payload': payload, 'sha256': hashlib.sha256(raw.encode()).hexdigest()}))


@pytest.mark.parametrize('counts', [(10**400, 1), (10**308, 10**308)], ids=['single-overflow', 'aggregate-overflow'])
def test_oversized_counts_refused_or_forecast_remains_finite(tmp_path, counts):
    source = seeded(); target = seeded(.7); before = checkpoint.export_state(target)
    path = tmp_path / 'state.json'; p = checkpoint.export_state(source)
    for row, count in zip([r for r in p['structural_graph']['edges'] if r[0] == 'A'], counts):
        row[2] = count
    rewrite(path, p); original = path.read_bytes()
    try:
        checkpoint.load_checkpoint(target, path)
    except ValueError:
        assert checkpoint.export_state(target) == before
        assert path.read_bytes() == original
        return
    import math
    f = target.structural_state_graph.forecast('A')
    assert all(math.isfinite(prob) and 0 <= prob <= 1 for _, prob, _ in f.ranked)
    assert math.isclose(sum(prob for _, prob, _ in f.ranked), 1.)
    assert math.isfinite(f.entropy) and 0 <= f.confidence <= 1


def test_normal_roundtrip(tmp_path):
    source = seeded(); target = seeded(.7); path = tmp_path / 'state.json'
    digest = checkpoint.save_checkpoint(source, path)
    assert checkpoint.load_checkpoint(target, path) == digest
    assert checkpoint.export_state(target) == checkpoint.export_state(source)
    assert target.structural_state_graph.forecast('A') == source.structural_state_graph.forecast('A')


def test_concurrent_save_receipt_matches_published_bytes(tmp_path, monkeypatch):
    """Schedule actual writes, fsync and rename; only control rename timing.

    If overlapping saves are disallowed, an explicit refusal is acceptable;
    any reported success must identify the bytes published by that writer.
    """
    path = tmp_path / 'state.json'; a = seeded(.2); b = seeded(.8)
    checkpoint.save_checkpoint(seeded(.1), path)
    a_ready = Event(); b_ready = Event(); a_done = Event(); release_a = Event()
    from threading import current_thread
    real_replace = checkpoint.os.replace
    observed = {}

    def scheduled_replace(src, dst):
        role = current_thread().name
        if role.startswith('g95-a'):
            a_ready.set()
            assert release_a.wait(5), 'schedule did not release A rename'
            try:
                real_replace(src, dst)
                observed['a_published'] = json.loads(path.read_text())['sha256']
            finally:
                a_done.set()
        else:
            b_ready.set()
            assert a_done.wait(5), 'schedule did not release B rename'
            real_replace(src, dst)
            observed['b_published'] = json.loads(path.read_text())['sha256']

    monkeypatch.setattr(checkpoint.os, 'replace', scheduled_replace)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='g95-a') as pa, ThreadPoolExecutor(max_workers=1, thread_name_prefix='g95-b') as pb:
        fa = pa.submit(checkpoint.save_checkpoint, a, path)
        assert a_ready.wait(5), 'schedule did not reach A rename'
        fb = pb.submit(checkpoint.save_checkpoint, b, path)
        # A serialized or explicitly refused B may never reach rename while A waits.
        # Release A in that case as well; do not require concurrent rename for PASS.
        b_ready.wait(.5)
        release_a.set()
        da = fa.result(timeout=10)
        try:
            db = fb.result(timeout=10)
        except (OSError, ValueError):
            db = None
    assert da == observed['a_published'], f'A receipt {da} != bytes published at A rename {observed["a_published"]}; B receipt={db}'
    if db is not None:
        assert db == observed['b_published']
