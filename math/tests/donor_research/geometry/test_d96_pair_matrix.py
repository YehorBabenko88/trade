"""Synthetic P4 integration against existing C/V; not a full owner permit."""
from hashlib import sha256
import math
import sys

import pytest
import history_metric_core as core
from math_resource_budget import BudgetCounter, BudgetExceeded, BudgetLimits
from math_research import _historical_geometry as stage

CAPS = (10**9, 2**24, 2**24, 2**26, 2**18)
KINDS = ('comparison', 'coordinate', 'other')
PAIR = (1146880, 48, 48, 114688, 8)
EMERGENCY = (128, 16, 16, 32, 8)


def quote(n, contacts=False):
    # Synthetic test envelope ONLY. Not an approved tariff or memory guarantee.
    payload = n * n * (1 if contacts else 8)
    overhead = (100 + 10 * n * n, 24 * n, 2 * payload + 16,
                8 * payload + 256, 2 * payload + 16)
    pairs = n * (n - 1) // 2
    total = tuple(a + b for a, b in zip(overhead, (
        pairs * PAIR[0], pairs * PAIR[1], pairs * PAIR[2],
        PAIR[3] if pairs else 0, pairs * PAIR[4])))
    return overhead, total


def opened(row, kinds=KINDS):
    rows = tuple(row if i == 4 else EMERGENCY if i in (7, 9) else (0,) * 5
                 for i in range(10))
    source, attempt = '12' * 32, '34' * 32
    raw = (b'V26.p0-p9.constituents.v1\0' + bytes.fromhex(source) + bytes.fromhex(attempt)
           + b''.join(v.to_bytes(8, 'big') for v in CAPS + (0,) * 6)
           + b''.join(bytes((i, int(i == 4))) + b''.join(v.to_bytes(8, 'big') for v in r)
                      for i, r in enumerate(rows))
           + len(kinds).to_bytes(2, 'big')
           + b''.join(bytes((len(k),)) + k.encode('ascii') for k in kinds))
    digest = sha256(raw).hexdigest()
    b = BudgetCounter(BudgetLimits(*CAPS))
    b.bind_p0_p9(rows, source_digest=source, attempt_digest=attempt,
                 expected_plan_digest=digest, constituent_phases=(4,), constituent_kinds=kinds)
    b.reserve_bound_emergency(digest)
    for i in range(4):
        b.prepay_bound_phase(i, digest)
        b.close_bound_phase(i, digest)
    b.begin_bound_constituent_phase(4, digest)
    return b, digest


def points(n):
    return tuple((float(i), 0., 0.) for i in range(n))


def spy(monkeypatch):
    calls = []
    original = core.checked_distance
    def wrapped(a, b, *, budget):
        calls.append((a, b, budget))
        return original(a, b, budget=budget)
    monkeypatch.setattr(core, 'checked_distance', wrapped)
    return calls


@pytest.mark.parametrize('n', [0, 1, 7, 42])
def test_dense_matrix_actual_shared_p4(n, monkeypatch):
    overhead, total = quote(n)
    b, digest = opened(total)
    calls = spy(monkeypatch)
    result = stage._pair_matrix(points(n), budget=b, matrix_quote=overhead)
    assert result == [[float(abs(i-j)) for j in range(n)] for i in range(n)]
    assert len(calls) == n * (n - 1) // 2
    assert all(c[2] is b for c in calls)
    p = b.phase_usage()
    pairs = len(calls)
    assert p['used'][1:] == (overhead[1] + pairs * 48,
                              overhead[2] + pairs * 24,
                              overhead[3], overhead[4] + pairs * 8)
    assert overhead[0] <= p['used'][0] <= total[0]
    assert p['peak_bytes'] == total[3]
    assert b.effect_live_bytes() == overhead[3]
    b.close_bound_phase(4, digest)
    assert b.effect_live_bytes() == overhead[3]


@pytest.mark.parametrize('axis', range(5), ids=['ops','read','write','live','output'])
def test_aggregate_one_short_no_pair_or_debit(axis, monkeypatch):
    overhead, total = quote(42)
    row = list(total); row[axis] -= 1
    b, _ = opened(tuple(row))
    before = b.snapshot()
    calls = spy(monkeypatch)
    with pytest.raises(BudgetExceeded):
        stage._pair_matrix(points(42), budget=b, matrix_quote=overhead)
    assert calls == []
    assert b.snapshot() == {**before, 'failed': True}
    with pytest.raises(BudgetExceeded):
        stage._pair_matrix(points(42), budget=b, matrix_quote=overhead)
    assert calls == []


def test_43_points_refused_before_any_pair(monkeypatch):
    overhead, total = quote(43)
    row = (CAPS[0] - 2*EMERGENCY[0], *total[1:])
    b, _ = opened(row)
    before = b.snapshot()
    calls = spy(monkeypatch)
    with pytest.raises(BudgetExceeded):
        stage._pair_matrix(points(43), budget=b, matrix_quote=overhead)
    assert calls == []
    assert b.snapshot() == {**before, 'failed': True}


@pytest.mark.parametrize('bad', [(0., float('nan'), 0.), (0.,0.), (True,0.,0.),
                                 (0., float('inf'), 0.), [0.,0.,0.]])
def test_singleton_validation_before_any_pair(bad, monkeypatch):
    overhead, total = quote(1)
    b, _ = opened(total)
    calls = spy(monkeypatch)
    with pytest.raises(ValueError):
        stage._pair_matrix((bad,), budget=b, matrix_quote=overhead)
    assert calls == []
    assert b.phase_usage()['live_bytes'] == 0
    assert b.phase_usage()['used'][0] == overhead[0]  # no refund of validation work


@pytest.mark.parametrize('point,expected_hex', [
    ((.1,.1,.1),'0x1.62b9586ad0a22p-3'),
    ((.1,.4,1.),'0x1.14e805c3a692cp+0'),
    ((1e-200,0.,0.),float(1e-200).hex()),
    ((1e200,0.,0.),float(1e200).hex()),
])
def test_contacts_are_rounded_matrix_inclusive(point, expected_hex):
    src = ((0.,0.,0.), point)
    expected = float.fromhex(expected_hex)
    overhead, total = quote(2)
    b, _ = opened(total)
    d = stage._pair_matrix(src, budget=b, matrix_quote=overhead)
    assert d[0][1].hex() == expected_hex
    for threshold in (expected, math.nextafter(expected, 0.)):
        overhead, total = quote(2, contacts=True)
        b, _ = opened(total)
        got = stage._pair_matrix(src, budget=b, matrix_quote=overhead, threshold=threshold)
        v = expected <= threshold
        assert got == [[False, v], [v, False]]


def test_numeric_overflow_retains_spend_releases_custody(monkeypatch):
    high = sys.float_info.max
    src = ((0.,0.,0.), (1.,0.,0.), (high,0.,0.), (-high,0.,0.))
    overhead, total = quote(4)
    b, _ = opened(total)
    calls = spy(monkeypatch)
    with pytest.raises(ValueError, match='NUMERIC_OVERFLOW'):
        stage._pair_matrix(src, budget=b, matrix_quote=overhead)
    assert len(calls) > 1
    assert b.phase_usage()['live_bytes'] == 0
    assert b.phase_usage()['used'][0] > overhead[0]
    assert b.phase_usage()['used'][4] >= overhead[4]


def test_reject_unbound_and_underquoted_dense_stage(monkeypatch):
    overhead, total = quote(7)
    calls = spy(monkeypatch)
    with pytest.raises(ValueError):
        stage._pair_matrix(points(7), budget=BudgetCounter(BudgetLimits(*CAPS)), matrix_quote=overhead)
    b, _ = opened(total)
    before = b.snapshot()
    with pytest.raises(ValueError, match='UNDER_DENSE_PAYLOAD'):
        stage._pair_matrix(points(7), budget=b, matrix_quote=(1,1,1,1,1))
    assert calls == []
    assert b.snapshot() == before
