import hashlib

import pytest

from math_backtest.research.experiment_manifest import (
    ResearchManifest, freeze_research_manifest,
)


def _inputs():
    histories = {'ETHUSDT': b'{"symbol":"ETHUSDT"}', 'BTCUSDT': b'{"symbol":"BTCUSDT"}'}
    request = {
        'schema': 'math.research.v1', 'job_id': 'job-1', 'operation': 'discovery',
        'seed': 7, 'math_artifact_sha256': 'a' * 64,
        'history_sha256': {s: hashlib.sha256(b).hexdigest() for s, b in histories.items()},
        'fold': {'train_size': 4, 'validation_size': 2, 'test_size': 2, 'step': 1},
        'parameters': {},
    }
    return request, histories


def test_manifest_identity_positive_control():
    request, _ = _inputs()
    manifest = freeze_research_manifest(request)
    request['seed'] = 8
    request['fold']['step'] = 9
    assert manifest.document()['seed'] == 7
    assert manifest.document()['fold']['step'] == 1
    assert manifest.sha256 == hashlib.sha256(manifest.canonical_bytes).hexdigest()


def test_bound_history_is_exact_sorted_and_detached():
    request, histories = _inputs()
    manifest = freeze_research_manifest(request)
    original = histories['BTCUSDT']
    bound = manifest.bind_history_bytes(histories)
    assert tuple(s for s, _ in bound) == ('BTCUSDT', 'ETHUSDT')
    assert bound[0][1] is original
    histories['BTCUSDT'] = b'changed'
    request['history_sha256']['BTCUSDT'] = 'b' * 64
    assert bound[0][1] == original
    assert manifest.document()['history_sha256']['BTCUSDT'] == hashlib.sha256(original).hexdigest()


@pytest.mark.parametrize('change', ['missing', 'extra', 'modified', 'swapped', 'mutable'])
def test_refuses_unbound_history(change):
    request, histories = _inputs()
    manifest = freeze_research_manifest(request)
    if change == 'missing':
        del histories['ETHUSDT']
    elif change == 'extra':
        histories['SOLUSDT'] = b'{}'
    elif change == 'modified':
        histories['BTCUSDT'] += b' '
    elif change == 'swapped':
        histories['BTCUSDT'], histories['ETHUSDT'] = histories['ETHUSDT'], histories['BTCUSDT']
    else:
        histories['BTCUSDT'] = bytearray(histories['BTCUSDT'])
    with pytest.raises(ValueError):
        manifest.bind_history_bytes(histories)


def test_direct_constructor_rejects_mutable_bytes():
    request, _ = _inputs()
    with pytest.raises(ValueError):
        ResearchManifest(bytearray(freeze_research_manifest(request).canonical_bytes))
