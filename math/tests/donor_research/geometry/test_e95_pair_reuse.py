"""E r95 independent primitive/ledger controls; not a pair-map implementation.

These tests exercise installed C and V directly, with synthetic points only.
Aggregate preflight here is a diagnostic lower-scope quote, not API admission,
reservation, transport/serialization cost, or an approved tariff.
"""
import itertools
import math

import pytest
from history_metric_core import checked_distance
from math_resource_budget import BudgetCounter, BudgetExceeded, BudgetLimits


# Pinned C source ffe9ebb0: 3 dimensions, 2 vectors, root upper bound.
PAIR_OPS = 12 * 8192 + 64 * 16384
PAIR_READ = 3 * 2 * 8
PAIR_WRITE = 3 * 16  # conservative preflight ceiling
PAIR_WRITE_ACTUAL = 3 * 8  # one logical 8-byte write per coordinate
PAIR_SCRATCH = (12 + 16) * 4096
PAIR_OUTPUT = 8
PAIR_AXES = (PAIR_OPS, PAIR_READ, PAIR_WRITE, PAIR_SCRATCH, PAIR_OUTPUT)


def _limits(axes):
    return BudgetCounter(BudgetLimits(*axes))


def _preflight(counter, axes):
    counter.preflight(**dict(zip(
        ('ops', 'read_bytes', 'write_bytes', 'live_bytes', 'output_bytes'), axes)))


@pytest.mark.parametrize('axis', range(5), ids=['ops', 'read', 'write', 'live', 'output'])
def test_primitive_one_short_preflight_is_terminal_and_nondebit(axis):
    axes = list(PAIR_AXES)
    axes[axis] -= 1
    counter = _limits(axes)
    before = counter.snapshot()
    with pytest.raises(BudgetExceeded, match='BUDGET_EXCEEDED'):
        checked_distance((0., 0., 0.), (3., 4., 0.), budget=counter)
    after = counter.snapshot()
    assert after == {**before, 'failed': True}
    with pytest.raises(BudgetExceeded):
        checked_distance((0., 0., 0.), (0., 0., 0.), budget=counter)


def test_exact_primitive_bound_and_released_scratch():
    counter = _limits(PAIR_AXES)
    assert checked_distance((0., 0., 0.), (3., 4., 0.), budget=counter) == 5.
    s = counter.snapshot()
    assert not s['failed'] and s['live_bytes'] == 0
    assert s['peak_bytes'] == PAIR_SCRATCH
    assert s['read_bytes'] == PAIR_READ and s['output_bytes'] == 8
    assert s['ops'] <= PAIR_OPS
    assert s['write_bytes'] == PAIR_WRITE_ACTUAL
    # Fixed nonzero 3-4-5 fixture: 63 root steps plus midpoint comparison.
    assert s['by_kind']['comparison'] == 64 * 16384
    assert sum(s['by_kind'].values()) == s['ops']


def test_numeric_refusal_releases_scratch_without_result():
    counter = _limits(PAIR_AXES)
    with pytest.raises(ValueError, match='INVALID_NUMBER'):
        checked_distance((0., 0., 0.), (True, 4., 0.), budget=counter)
    s = counter.snapshot()
    assert s['live_bytes'] == s['output_bytes'] == 0
    assert s['ops'] > 0 and s['read_bytes'] > 0


def test_shared_counter_for_21_distinct_pairs():
    points = [(float(i), 0., 0.) for i in range(7)]
    n = len(points)
    pairs = n * (n - 1) // 2
    axes = (pairs * PAIR_OPS, pairs * PAIR_READ, pairs * PAIR_WRITE,
            PAIR_SCRATCH, pairs * PAIR_OUTPUT)
    counter = _limits(axes)
    before = counter.snapshot()
    _preflight(counter, axes)
    assert counter.snapshot() == before  # preflight is NOT debit
    for i, j in itertools.combinations(range(n), 2):
        assert checked_distance(points[i], points[j], budget=counter) == float(j-i)
    s = counter.snapshot()
    assert s['read_bytes'] == pairs * PAIR_READ
    assert s['write_bytes'] == pairs * PAIR_WRITE_ACTUAL
    assert s['output_bytes'] == pairs * PAIR_OUTPUT
    assert s['live_bytes'] == 0 and s['peak_bytes'] == PAIR_SCRATCH
    assert s['ops'] <= axes[0] and not s['failed']
    # Unique primitive outputs are not a full matrix serialization charge.
    assert s['output_bytes'] < n * n * 8


def test_full_pair_quote_refuses_before_first_primitive_call():
    n = 2048  # historical export cap, not an approved runtime allowance
    pairs = n * (n - 1) // 2
    axes = (pairs * PAIR_OPS, pairs * PAIR_READ, pairs * PAIR_WRITE,
            PAIR_SCRATCH, pairs * PAIR_OUTPUT)
    counter = _limits((PAIR_OPS, axes[1], axes[2], axes[3], axes[4]))
    before = counter.snapshot()
    with pytest.raises(BudgetExceeded):
        _preflight(counter, axes)
    assert counter.snapshot() == {**before, 'failed': True}
    # This proves the modeled preflight only; no source read/matrix allocation.
