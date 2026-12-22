"""Run against actual selected Math checkout: PYTHONPATH=python python -m pytest ..."""
from decimal import Decimal as D, localcontext
from fractions import Fraction
import pytest
import market_math as kernel
import orderflow_metrics as adapter

class Probe:
    def __init__(self): self.reads = 0
    def __iter__(self):
        self.reads += 1
        raise AssertionError('iterator accessed before domain refusal')

@pytest.mark.parametrize('seed', [D('1e1001'), D('1e-1001'), D('9'*129)])
def test_domain_refuses_before_iter(seed):
    p = Probe()
    with pytest.raises(ValueError, match='ORDERFLOW_DECIMAL_DOMAIN'):
        adapter.calculate(p, initial_delta=seed)
    assert p.reads == 0

@pytest.mark.parametrize('seed', [D('NaN'), D('Infinity'), '0'])
def test_original_invalid_seed_error(seed):
    p = Probe()
    with pytest.raises(ValueError, match='initial_delta must be a finite Decimal'):
        adapter.calculate(p, initial_delta=seed)
    assert p.reads == 0

@pytest.mark.parametrize('rows', [[object()], [None]*20001])
def test_mixed_invalid_seed_precedes_row_validation(rows):
    with pytest.raises(ValueError, match='ORDERFLOW_DECIMAL_DOMAIN'):
        adapter.calculate(rows, initial_delta=D('1e1001'))

@pytest.mark.parametrize('seed', [D('1e1000'), D('1e-1000'), D('-1e1000'), D('9'*128)])
def test_boundary_and_single_kernel(seed):
    rows = [adapter.Trade(0,D('100'),D('3'),'buy'),adapter.Trade(1,D('101'),D('1'),'sell'),adapter.Trade(2,D('102'),D('7'),'unknown')]
    with localcontext() as ctx:
        ctx.prec=3
        result=adapter.calculate(iter(rows),initial_delta=seed)
    expected=kernel.orderflow_volume_metrics([(t.price,t.volume,t.side) for t in rows],seed)
    assert adapter.orderflow_volume_metrics is kernel.orderflow_volume_metrics
    assert vars(result)==expected
    assert Fraction(result.cumulative_delta)==Fraction(seed)+2
    assert result.imbalance==D('.5')

@pytest.mark.parametrize('count',[0,20000])
def test_existing_batch_boundary(count):
    row=adapter.Trade(0,D(1),D(1),'buy')
    assert adapter.calculate(iter([row]*count)).trade_count==count

def test_batch_limit_and_excess_read():
    row=adapter.Trade(0,D(1),D(1),'buy')
    seen=[]
    def source():
        for i in range(20002):
            seen.append(i)
            yield row
    with pytest.raises(ValueError,match='invalid trade batch'):
        adapter.calculate(source())
    assert len(seen)==20001
