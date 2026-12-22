import hashlib
import pytest


def request():
    return dict(schema='math.research.v1', job_id='r1', operation='pattern_discovery',
                seed=7, math_artifact_sha256='a'*64,
                history_sha256={'ETHUSDT': 'b'*64, 'BTCUSDT': 'c'*64},
                fold=dict(train_size=10, validation_size=3, test_size=3, step=3),
                parameters={'nested': [1, {'threshold': 0.7}]})


def freeze(value):
    from math_backtest.research.experiment_manifest import freeze_research_manifest
    return freeze_research_manifest(value)


def test_manifest_detaches_source_and_returned_document():
    r = request()
    m = freeze(r)
    original = m.canonical_bytes
    r['parameters']['nested'][1]['threshold'] = 99
    r['history_sha256']['ETHUSDT'] = 'd'*64
    view = m.document()
    view['fold']['step'] = 99
    assert m.document() == request()
    assert m.canonical_bytes == original
    assert m.sha256 == hashlib.sha256(original).hexdigest()


def test_manifest_order_independent():
    r = request()
    reordered = dict(reversed(list(r.items())))
    reordered['history_sha256'] = dict(reversed(list(r['history_sha256'].items())))
    assert freeze(r) == freeze(reordered)


@pytest.mark.parametrize('key,value', [
    ('seed', 8), ('job_id', 'r2'), ('operation', 'other'),
    ('math_artifact_sha256', 'd'*64), ('history_sha256', {'ETHUSDT': 'd'*64}),
    ('fold', dict(train_size=11, validation_size=3, test_size=3, step=3)),
    ('parameters', {'nested': [2]}),
])
def test_every_identity_dimension_changes_digest(key, value):
    r = request()
    before = freeze(r).sha256
    r[key] = value
    assert freeze(r).sha256 != before


@pytest.mark.parametrize('key,value', [
    ('schema', 'math.backtest.job.v1'), ('seed', True), ('seed', -1),
    ('seed', 2**53), ('seed', 1.0), ('job_id', '../r'),
    ('math_artifact_sha256', 'A'*64), ('history_sha256', {}),
    ('history_sha256', {'../ETH': 'b'*64}), ('history_sha256', {'ETH': 'bad'}),
    ('fold', dict(train_size=True, validation_size=3, test_size=3, step=3)),
    ('fold', dict(train_size=0, validation_size=3, test_size=3, step=3)),
    ('fold', dict(train_size=2**53, validation_size=3, test_size=3, step=3)),
    ('parameters', {'x': float('nan')}), ('parameters', {'x': float('inf')}),
    ('parameters', {1: 'x'}), ('parameters', {'x': (1, 2)}),
    ('parameters', {'x': 2**53}),
])
def test_manifest_refuses_invalid_input(key, value):
    r = request()
    r[key] = value
    with pytest.raises(ValueError):
        freeze(r)


def test_manifest_refuses_unknown_and_missing_fields():
    r = request()
    r['trading_authorized'] = True
    with pytest.raises(ValueError):
        freeze(r)
    r = request()
    del r['seed']
    with pytest.raises(ValueError):
        freeze(r)


def test_manifest_refuses_cycle():
    r = request()
    r['parameters']['cycle'] = r['parameters']
    with pytest.raises(ValueError):
        freeze(r)
