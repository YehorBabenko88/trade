import pytest
from math_backtest.persistence.result_store import ResultStore


def publish(store, stage, *, job='j1', token=7, generation=3, value=1, at=10):
    store.stage(stage, 'r', 'BTCUSDT', 'A', '1', {'value': value},
                created_at=at, job_id=job, lease_token=token, node_generation=generation)
    return store.promote(stage, lambda: True)


def read(store):
    return store.latest_fenced('BTCUSDT', 'A', lambda *args: True)


def test_legacy_write_cannot_replace_managed_row(tmp_path):
    store=ResultStore.open(tmp_path/'results.db')
    assert publish(store, 'first')
    with pytest.raises(ValueError):
        store.put('r', 'BTCUSDT', 'A', '1', {'value': 99})
    store.close()
    store=ResultStore.open(tmp_path/'results.db')
    assert read(store)['metrics']=={'value': 1}
    store.close()


@pytest.mark.parametrize('job,token,generation,value', [
    ('j2', 8, 3, 1), (None, 8, 3, 1), ('j1', 7, 4, 1), ('j1', 7, 3, 2),
])
def test_conflicting_managed_publication_refused(tmp_path, job, token, generation, value):
    store=ResultStore.open(tmp_path/'results.db')
    assert publish(store, 'first')
    assert not publish(store, 'conflict', job=job, token=token, generation=generation, value=value)
    assert read(store)['job_id']=='j1'
    assert read(store)['node_generation']==3
    assert read(store)['metrics']=={'value': 1}
    store.close()


def test_exact_replay_preserves_publication_time(tmp_path):
    store=ResultStore.open(tmp_path/'results.db')
    assert publish(store, 'first')
    assert publish(store, 'replay', at=99)
    store.close()
    store=ResultStore.open(tmp_path/'results.db')
    assert read(store)['created_at']==10
    store.close()


def test_newer_attempt_and_legacy_rows_preserve_existing_behavior(tmp_path):
    store=ResultStore.open(tmp_path/'results.db')
    store.put('r', 'BTCUSDT', 'A', '1', {'value': 0})
    assert publish(store, 'first')
    assert publish(store, 'newer', token=8, generation=4, value=2)
    assert read(store)['metrics']=={'value': 2}
    store.put('old', 'ETHUSDT', 'A', '1', {'value': 0})
    store.put('old', 'ETHUSDT', 'A', '1', {'value': 3})
    assert store.latest('ETHUSDT', 'A')['metrics']=={'value': 3}
    store.close()
