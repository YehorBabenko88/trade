import pytest
from math_backtest.research import pattern_discovery as discovery


def test_exact_workload_at_minimum():
    q = discovery.discovery_workload(6, train_size=4)
    assert tuple(q) == (6, 4, 2, 5, 22, 24, 20)
    with pytest.raises(AttributeError):
        q.rows = 7


@pytest.mark.parametrize('count,train', [(1023, 1021), (1024, 1022), (1024, 4)])
def test_workload_boundaries(count, train):
    q = discovery.discovery_workload(count, train_size=train)
    assert q.rows == count
    assert q.train_rows + q.holdout_rows == count
    assert q.max_basis_evaluations == 5 * train + count - train
    assert q.max_loss_terms == 5 * train + 2 * (count - train)
    assert q.max_development_prediction_values == 5 * train


@pytest.mark.parametrize('count', [True, 5, 1025, 6.0])
def test_refuse_invalid_row_count(count):
    with pytest.raises(ValueError, match='DISCOVERY_ROW_LIMIT'):
        discovery.discovery_workload(count, train_size=4)


@pytest.mark.parametrize('train', [True, 3, 5, 4.0])
def test_refuse_invalid_split(train):
    with pytest.raises(ValueError, match='DISCOVERY_SPLIT'):
        discovery.discovery_workload(6, train_size=train)


def test_kernel_uses_same_shape_admission(monkeypatch):
    seen = []
    original = discovery.discovery_workload

    def observe(count, *, train_size):
        seen.append((count, train_size))
        return original(count, train_size=train_size)

    monkeypatch.setattr(discovery, 'discovery_workload', observe)
    data = tuple((10*i+2, 10*i+1, 10*i+3, i/8, i/8) for i in range(8))
    result = discovery.discover_patterns(data, train_size=6, as_of_ms=100,
                                         input_unit='dimensionless', target_unit='dimensionless')
    assert seen == [(8, 6)]
    assert result['status'] == 'RESEARCH_ONLY'


def test_actual_basis_and_loss_counts_do_not_exceed_quote(monkeypatch):
    counts = {'basis': 0, 'loss': 0}
    basis, mse = discovery._basis, discovery._mse

    def counted_basis(*args):
        counts['basis'] += 1
        return basis(*args)

    def counted_mse(actual, predicted):
        counts['loss'] += len(actual)
        return mse(actual, predicted)

    monkeypatch.setattr(discovery, '_basis', counted_basis)
    monkeypatch.setattr(discovery, '_mse', counted_mse)
    xs = (-1.0, -0.75, -0.5, 0.25, 0.5, 1.0, -0.25, 0.75)
    data = tuple((10*i+2, 10*i+1, 10*i+3, x, x*x) for i, x in enumerate(xs))
    q = discovery.discovery_workload(len(data), train_size=6)
    result = discovery.discover_patterns(data, train_size=6, as_of_ms=100,
                                         input_unit='dimensionless', target_unit='dimensionless')
    assert result['formula'] == 'x^2'
    assert counts['basis'] == q.max_basis_evaluations
    assert counts['loss'] == q.max_loss_terms
