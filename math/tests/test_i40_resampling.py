"""Independent numerical oracle for the I38 wrapper-only placement gate."""
from fractions import Fraction
import random

import pytest
import history_statistics as hs


def rounded_prefixes(values):
    prefix = 0.0
    for value in values:
        prefix = float(Fraction(prefix) + Fraction(value))
        yield prefix


def ordered_mean(values):
    return float(Fraction(tuple(rounded_prefixes(values))[-1]) / len(values))


def iid_oracle(values, count, seed, confidence):
    rng = random.Random(seed)
    means = sorted(ordered_mean(tuple(values[rng.randrange(len(values))]
                                      for _ in values)) for _ in range(count))
    alpha = (1.0 - confidence) / 2.0
    def linear(q):
        x = (count - 1) * q
        i = int(x)
        f = x - i
        return means[i] * (1.0 - f) + means[min(i + 1, count - 1)] * f
    return (linear(alpha), ordered_mean(values), linear(1.0 - alpha))


@pytest.mark.parametrize('values,runs,seed,confidence', [
    ((1e16, 1., -1e16, 2.), 17, 0, .8),
    ((-1e16, 1., 1e16, -2.), 19, 13, .95),
    ((3., -4., 7., -0.), 1, 2147483647, .5),
])
def test_iid_exact_ordered_interval(values, runs, seed, confidence):
    got = hs.bootstrap_expectancy(values, iterations=runs, seed=seed, confidence=confidence)
    expected = iid_oracle(values, runs, seed, confidence)
    assert tuple(x.hex() for x in (got.lower, got.mean, got.upper)) == tuple(x.hex() for x in expected)


@pytest.mark.parametrize('values,runs,seed', [
    ((1e16, 1., -1e16, -3.), 23, 0),
    ((-4., 7., -5., 2., -0.), 11, 2147483647),
])
def test_permutation_exact_ordered_drawdowns(values, runs, seed):
    rng = random.Random(seed)
    expected = []
    for _ in range(runs):
        path = list(values)
        rng.shuffle(path)
        prefixes = (0., *rounded_prefixes(path))
        expected.append(max(float(Fraction(max(prefixes[:i+1])) - Fraction(x))
                            for i, x in enumerate(prefixes)))
    actual = hs.monte_carlo_max_drawdowns(values, iterations=runs, seed=seed)
    assert tuple(x.hex() for x in actual) == tuple(x.hex() for x in expected)


def test_donor_default_seed_and_no_global_rng_mutation():
    before = random.getstate()
    values = (1., -2., 4.)
    interval = hs.bootstrap_expectancy(values, iterations=13)
    assert (interval.lower, interval.mean, interval.upper) == iid_oracle(values, 13, 0, .95)
    assert hs.monte_carlo_max_drawdowns(values, iterations=13) == hs.monte_carlo_max_drawdowns(values, iterations=13, seed=0)
    assert random.getstate() == before


def test_existing_paired_and_block_keep_compensated_mean():
    values = (1e16, 1., -1e16)
    paired = hs.paired_observation_bootstrap(tuple(enumerate((0., 0., 0.))), tuple(enumerate(values)), runs=3)
    block = hs.block_observation_bootstrap(values, block_size=3, runs=3)
    assert paired['delta_mean'] == 1/3
    assert block['ci95'] == [1/3, 1/3]
