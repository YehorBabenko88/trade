import pytest
from math_backtest.persistence.result_store import ResultStore

IDENTITY = dict(request_sha256='a'*64, history_sha256='b'*64,
                variant_id='v1', result_sha256='c'*64)

@pytest.mark.parametrize('bad', ['Infinity', '-Infinity', '+Infinity', 'null', None, 'NaN', float('inf'), float('nan')])
def test_bound_stage_rejects_ambiguous_metrics(tmp_path, bad):
    store = ResultStore.open(tmp_path / 'results.sqlite')
    try:
        with pytest.raises(ValueError):
            store.stage('bad', 'run', 'BTCUSDT', 'A', '1',
                        {'nested': [1, {'metric': bad}]}, job_id='job',
                        lease_token=4, node_generation=3,
                        scientific_identity=IDENTITY)
        assert store.con.execute('SELECT count(*) FROM staged_research_results').fetchone() == (0,)
        assert store.con.execute('SELECT count(*) FROM research_results').fetchone() == (0,)
    finally:
        store.close()

def test_bound_stage_valid_and_legacy_compatibility(tmp_path):
    store = ResultStore.open(tmp_path / 'results.sqlite')
    try:
        store.stage('valid', 'run', 'BTCUSDT', 'A', '1',
                    {'trades': 5, 'net': 15, 'label': 'finite'}, job_id='job',
                    lease_token=4, node_generation=3, scientific_identity=IDENTITY)
        assert store.promote('valid', lambda: True, scientific_validator=lambda row: True)
        store.stage('legacy', 'legacy', 'BTCUSDT', 'A', '1', {'old': None})
        assert store.promote('legacy', lambda: True)
        assert store.con.execute('SELECT count(*) FROM research_results').fetchone() == (2,)
    finally:
        store.close()
