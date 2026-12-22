import pytest
from math_backtest.research.validation import chronological_split, walk_forward_folds


@pytest.mark.parametrize('name', ['train_size', 'validation_size', 'test_size'])
@pytest.mark.parametrize('invalid', [-1, 0, True, 1.0])
def test_split_refuses_invalid_size(name, invalid):
    sizes = dict(train_size=2, validation_size=2, test_size=2)
    sizes[name] = invalid
    with pytest.raises(ValueError, match='positive integers'):
        chronological_split(range(10), **sizes)


@pytest.mark.parametrize('name', ['train_size', 'validation_size', 'test_size', 'step'])
@pytest.mark.parametrize('invalid', [True, 1.0])
def test_fold_refuses_non_integer_size(name, invalid):
    sizes = dict(train_size=2, validation_size=2, test_size=2, step=1)
    sizes[name] = invalid
    with pytest.raises(ValueError, match='positive integers'):
        walk_forward_folds(range(10), **sizes)


def test_invalid_sizes_do_not_consume_history():
    def history():
        raise AssertionError('history was consumed before size admission')
        yield
    with pytest.raises(ValueError, match='positive integers'):
        chronological_split(history(), train_size=-1, validation_size=2, test_size=2)
    with pytest.raises(ValueError, match='positive integers'):
        walk_forward_folds(history(), train_size=2, validation_size=2, test_size=2, step=True)
