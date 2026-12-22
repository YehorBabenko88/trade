import pytest


def run(rows, **changes):
    from math_backtest.research.pattern_discovery import discover_patterns
    args = dict(train_size=6, as_of_ms=100, input_unit="dimensionless", target_unit="dimensionless")
    args.update(changes)
    return discover_patterns(rows, **args)


def rows():
    xs = (-1.0, -0.75, -0.5, 0.25, 0.5, 1.0, -0.25, 0.75)
    return tuple((10*i+2, 10*i+1, 10*i+3, x, x*x) for i, x in enumerate(xs))


def test_quadratic_recovery_and_determinism():
    out = run(rows())
    assert out == run(rows())
    assert out['formula'] == 'x^2'
    assert out['slope'] == pytest.approx(1)
    assert out['holdout_mse'] < 1e-20
    assert out['holdout_baseline_mse'] > out['holdout_mse']
    assert out['status'] == 'RESEARCH_ONLY'
    assert out['execution_authority'] is out['trading_authorized'] is False


def test_holdout_changes_cannot_select_or_fit():
    data = rows()
    a = run(data)
    b = run(data[:6] + tuple(r[:4]+(-1.0,) for r in data[6:]))
    for key in ('formula', 'slope', 'intercept', 'train_mse', 'candidate_count'):
        assert a[key] == b[key]
    assert b['holdout_mse'] > a['holdout_mse']


def test_development_prediction_duplicates():
    data = tuple(r[:3]+(abs(r[3]), abs(r[3])) for r in rows())
    out = run(data)
    assert out['formula'] == 'x'
    assert out['development_duplicates'] >= 1


def test_constant_fallback():
    data = tuple(r[:3]+(0.0, 0.5) for r in rows())
    out = run(data)
    assert out['formula'] == 'constant'
    assert out['candidate_count'] == 1
    assert out['holdout_mse'] == 0


@pytest.mark.parametrize('change,error', [
    ({'input_unit':'USD'}, 'DISCOVERY_UNITS'),
    ({'target_unit':True}, 'DISCOVERY_UNITS'),
    ({'train_size':True}, 'DISCOVERY_SPLIT'),
    ({'train_size':7}, 'DISCOVERY_SPLIT'),
    ({'as_of_ms':70}, 'DISCOVERY_CAUSALITY'),
])
def test_invalid_parameters(change, error):
    with pytest.raises(ValueError, match=error):
        run(rows(), **change)


@pytest.mark.parametrize('value', [True, float('nan'), float('inf'), 2, 10**1000])
def test_invalid_numeric(value):
    data = rows()
    with pytest.raises(ValueError, match='DISCOVERY_NORMALIZED_VALUE'):
        run((data[0][:3]+(value, data[0][4]),)+data[1:])


def test_label_at_holdout_cutoff_refused():
    data = rows()
    r = data[5]
    with pytest.raises(ValueError, match='DISCOVERY_LABEL_LEAKAGE'):
        run(data[:5]+((r[0],r[1],data[6][0],r[3],r[4]),)+data[6:])


def test_feature_at_decision_refused():
    data = rows()
    r = data[0]
    with pytest.raises(ValueError, match='DISCOVERY_CAUSALITY'):
        run(((r[0],r[0],r[2],r[3],r[4]),)+data[1:])


def test_row_limit_before_row_validation():
    with pytest.raises(ValueError, match='DISCOVERY_ROW_LIMIT'):
        run((None,)*1025)


def test_nonchronological_refused():
    data = rows()
    with pytest.raises(ValueError, match='DISCOVERY_CAUSALITY'):
        run((data[1],data[0])+data[2:])
