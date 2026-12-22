"""Math K: independent exact-arithmetic oracle for closed-trade statistics.

Small synthetic inputs exercise the actual research kernel, not Grid/CLI/E2E.
The quadratic interval oracle is intentionally test-only.
"""
from fractions import Fraction
from math import inf
from types import SimpleNamespace

import pytest
from math_backtest.research.statistics import evaluate_trades


def _rows(nets):
    return [SimpleNamespace(net_pnl=n, gross_pnl=n, fees=0.0,
                            entry_time=i * 10, exit_time=i * 10 + 5)
            for i, n in enumerate(nets)]


def _drawdown(nets):
    # Any peak-to-trough drop is the negative sum of a contiguous interval.
    q = tuple(Fraction.from_float(float(n)) for n in nets)
    return max([Fraction(0)] + [-sum(q[i:j], Fraction(0))
                               for i in range(len(q))
                               for j in range(i + 1, len(q) + 1)])


@pytest.mark.parametrize('nets', [(), (2, 0, -1, -3, 5), (-4, -2, 0, -3),
                                  (1, 2, 3), (0, 0)],
                         ids=['empty', 'mixed', 'losses', 'wins', 'flat'])
def test_exact_metric_oracle(nets):
    m = evaluate_trades(_rows(nets))
    q = [Fraction.from_float(float(n)) for n in nets]
    gains = sum((n for n in q if n > 0), Fraction(0))
    losses = -sum((n for n in q if n < 0), Fraction(0))
    total = sum(q, Fraction(0))
    assert (m.trades, m.wins, m.losses) == (len(q), sum(n > 0 for n in q),
                                           sum(n < 0 for n in q))
    assert m.win_rate == float(Fraction(m.wins, len(q))) if q else m.win_rate == 0
    assert m.net_pnl == m.gross_pnl == float(total)
    assert m.fees == 0
    assert m.expectancy == (float(total / len(q)) if q else 0)
    assert m.profit_factor == (float(gains / losses) if losses else inf if gains else 0)
    assert m.max_drawdown == float(_drawdown(nets))
    assert m.avg_holding_ms == (5 if q else 0)


@pytest.mark.parametrize('nets', [(1e16, -1.0, -1.0), (1e6, -1e-12)],
                         ids=['large-equity-unit-loss', 'small-loss-after-peak'])
def test_drawdown_preserves_representable_loss(nets):
    expected = float(_drawdown(nets))
    assert expected > 0
    assert evaluate_trades(_rows(nets)).max_drawdown == expected


def test_drawdown_exhaustive_short_paths():
    """Finite binary64 inputs; round the exact interval maximum only once."""
    from itertools import product

    values = (-1e16, -1.0, 0.0, 1.0, 1e16)
    mismatches = []
    for length in range(5):
        for nets in product(values, repeat=length):
            expected = float(_drawdown(nets))
            actual = evaluate_trades(_rows(nets)).max_drawdown
            if actual != expected:
                mismatches.append((nets, expected, actual))
    assert not mismatches, (len(mismatches), mismatches[:5])


@pytest.mark.parametrize('bad', [float('nan'), inf, -inf],
                         ids=['nan', 'positive-inf', 'negative-inf'])
def test_nonfinite_net_refused(bad):
    # Proposed fail-closed numeric boundary; exception mapping belongs to owner.
    with pytest.raises((ValueError, OverflowError)):
        evaluate_trades(_rows([bad]))


@pytest.mark.parametrize('field', ['gross_pnl', 'fees', 'metadata'])
def test_nonfinite_auxiliary_refused(field):
    rows = _rows([1.0])
    setattr(rows[0], field, {'mae': float('nan')} if field == 'metadata' else float('nan'))
    with pytest.raises((ValueError, OverflowError)):
        evaluate_trades(rows)


def test_profit_factor_finite_denominator_overflow_refused():
    with pytest.raises((ValueError, OverflowError)):
        evaluate_trades(_rows([1e308, -1e-308]))


def test_profit_factor_rounded_once():
    nets = [639.4628557780379, 25.10825414714467,
            -275.10181543728237, -223.28841707500786]
    q = list(map(Fraction, nets))
    expected = float(sum(x for x in q if x > 0) / -sum(x for x in q if x < 0))
    assert evaluate_trades(_rows(nets)).profit_factor == expected


def test_representable_total_after_intermediate_overflow():
    from sys import float_info

    m = float_info.max
    metrics = evaluate_trades(_rows([m, m, -m]))
    assert metrics.net_pnl == metrics.gross_pnl == m
    assert metrics.profit_factor == 2.0
    assert metrics.max_drawdown == m


def test_unrepresentable_total_refused():
    from sys import float_info

    with pytest.raises((ValueError, OverflowError)):
        evaluate_trades(_rows([float_info.max, float_info.max]))


def test_subnormal_drawdown_and_no_loss_sentinel():
    assert evaluate_trades(_rows([5e-324, -5e-324])).max_drawdown == 5e-324
    assert evaluate_trades(_rows([1.0])).profit_factor == inf


def test_long_repeated_path_exact_drawdown():
    # Linear-size input, no wall-clock threshold in portable CI.
    nets = [1e16, -1., -1., -1e16, 1., 2.] * 2000
    metrics = evaluate_trades(_rows(nets))
    assert metrics.max_drawdown == 10000000000000002.0
    assert metrics.net_pnl == 2000.0
