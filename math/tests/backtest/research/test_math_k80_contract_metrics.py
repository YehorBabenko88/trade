from decimal import Decimal
from fractions import Fraction
from itertools import permutations
import pytest
from math_backtest.contract import _variant_metrics

@pytest.mark.parametrize('nets', sorted(set(permutations((1e308,1e308,-1e308)))), ids=['negative-first','negative-middle','negative-last'])
def test_representable_total_is_order_independent(nets):
    rows = [dict(net_pnl=n,gross_pnl=n,fees=0.0) for n in nets]
    expected = float(sum(map(Fraction,nets),Fraction(0)))
    out = _variant_metrics(rows, Decimal('1000'))
    assert float(out['net_pnl']) == float(out['gross_pnl']) == expected

@pytest.mark.parametrize('nets', [(1e308,-1e308)*2,(5e-324,-5e-324),()], ids=['alternating','subnormal','empty'])
def test_finite_control(nets):
    rows = [dict(net_pnl=n,gross_pnl=n,fees=0.0) for n in nets]
    out = _variant_metrics(rows, Decimal('1000'))
    assert out['net_pnl'] == out['gross_pnl'] == out['return_on_capital'] == '0'

@pytest.mark.parametrize('field', ['net_pnl','gross_pnl'])
def test_representable_field_after_intermediate_overflow(field):
    rows = [dict(net_pnl=0.0,gross_pnl=0.0,fees=0.0) for _ in range(3)]
    for row,value in zip(rows,(1e308,1e308,-1e308)):
        row[field] = value
    out = _variant_metrics(rows, None)
    assert float(out[field]) == 1e308
