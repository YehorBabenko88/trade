"""Math-owned negative acceptance for migrated offline reference contracts."""
from decimal import Decimal
import hashlib
import pytest
from math_research.oracles.independent_timestamp_units import convert_timestamp
from math_research.oracles.independent_time_oracles import aggregate_closed_bars, validate_candle
from math_research.oracles.independent_snapshot_integrity import verify_snapshot_bytes
from math_research.oracles.independent_purge_oracle import validate_disjoint_labels
from math_research.oracles.independent_asof_revisions import select_asof_revisions
from math_research.oracles.independent_dependency_oracle import validate_dependency_closure
from math_research.oracles.independent_decimal_oracles import decimal_returns
from math_research.oracles.independent_normalization_oracle import train_only_zscore
from math_research.oracles.math_contract_reference import log_returns

@pytest.mark.parametrize('value,source,target', [(True,'s','ns'),(-1,'ns','s'),(1,'ns','ms'),(1,'minute','ns')])
def test_units_fail_closed(value,source,target):
    with pytest.raises(ValueError):
        convert_timestamp(value,source,target)

def test_units_exact_integer_roundtrip():
    stamp=1700000000123
    assert convert_timestamp(convert_timestamp(stamp,'ms','ns'),'ns','ms') == stamp

@pytest.mark.parametrize('values', [(0,10,11,10,10),(0,10,10,10,9),(0,10,9,10,10)])
def test_no_open_future_or_unwatermarked_candle(values):
    with pytest.raises(ValueError):
        validate_candle(*values)

def test_decimal_aggregation_and_nonfinite():
    bars=[(0,10,'1','2','1','2','0.1',10),(10,20,'2','3','2','3','0.2',20)]
    assert aggregate_closed_bars(bars,10,20,20)[4] == Decimal('0.3')
    bars[1]=(10,20,'2','NaN','2','3','0.2',20)
    with pytest.raises(ValueError):
        aggregate_closed_bars(bars,10,20,20)

def test_snapshot_byte_binding_and_budget():
    payload=b'exact snapshot';digest=hashlib.sha256(payload).hexdigest()
    assert verify_snapshot_bytes(payload,digest)
    for corrupted,limit in [(payload+b'!',100),(payload,1),(b'',100)]:
        with pytest.raises(ValueError):
            verify_snapshot_bytes(corrupted,digest,max_bytes=limit)

@pytest.mark.parametrize('train,evaluation,embargo', [([(0,10)],[(10,20)],0), ([(0,10)],[(12,20)],2), ([(10,0)],[],0)])
def test_purge_inclusive_overlap_and_embargo(train,evaluation,embargo):
    with pytest.raises(ValueError):
        validate_disjoint_labels(train,evaluation,embargo)

def test_asof_arrival_time_excludes_late_revision():
    digest='a'*64
    assert select_asof_revisions([('x',0,1,2,digest),('x',1,1,20,digest)],10)['x'][0] == 0

@pytest.mark.parametrize('nodes,edges', [({'a':1,'b':20},[('a','b')]),({'a':1,'b':2},[('a','b'),('b','a')])])
def test_dependency_future_and_cycle(nodes,edges):
    with pytest.raises(ValueError):
        validate_dependency_closure(nodes,edges,10)

def test_decimal_high_precision_and_nan():
    assert decimal_returns(['100','110'])[0][1] == Decimal('0.1')
    with pytest.raises(ValueError):
        decimal_returns(['1','NaN'])
    with pytest.raises(ValueError):
        log_returns([1,float('nan')])

def test_train_statistics_do_not_look_at_evaluation():
    assert train_only_zscore([1,3],[1000])[1] == (2,1)
    with pytest.raises(ValueError):
        train_only_zscore([1,1],[2])

def test_numpy_mask_and_nan_handling():
    np=pytest.importorskip('numpy')
    from math_research.oracles.independent_numpy_oracles import masked_attention_reference, triangle_outgoing_reference
    q=np.array([[1.,0.],[0.,1.]])
    mask=np.array([[True,False],[False,False]])
    assert np.array_equal(masked_attention_reference(q,q,q,mask),np.array([[1.,0.],[0.,0.]]))
    with pytest.raises(ValueError):
        masked_attention_reference([[float('nan')]],[[1.]],[[1.]],[[True]])
    with pytest.raises(ValueError):
        triangle_outgoing_reference([[[float('nan')]]],[[True]])

def test_finite_difference_and_precision_fail_closed():
    from math_research.oracles.independent_gradient_oracles import central_difference
    from math_research.oracles.independent_precision_oracle import float32, assert_precision_close
    assert central_difference(lambda x:x[0]**2,[3],0) == pytest.approx(6)
    with pytest.raises(ValueError):
        central_difference(lambda x:float('nan'),[3],0)
    with pytest.raises(ValueError):
        float32(1e100)
    with pytest.raises(ValueError):
        assert_precision_close(1,float('nan'))

def test_finite_input_gradient_overflow_is_refused():
    from math_research.oracles.independent_gradient_oracles import central_difference, gaussian_nll_gradient
    with pytest.raises(ValueError):
        central_difference(lambda x:1e308 if x[0]>0 else -1e308,[0],0)
    for args in [(True,1.,0.),(0.,1e-308,1.),(1e308,1.,-1e308)]:
        with pytest.raises(ValueError):
            gaussian_nll_gradient(*args)
    with pytest.raises(ValueError):
        central_difference(lambda x:x[0],[1],True)

def test_finite_input_matrix_overflow_is_refused():
    pytest.importorskip('numpy')
    from math_research.oracles.independent_numpy_oracles import masked_attention_reference, triangle_outgoing_reference
    with pytest.raises(ValueError):
        masked_attention_reference([[1e308]],[[1e308]],[[1.]],[[True]])
    with pytest.raises(ValueError):
        triangle_outgoing_reference([[[1e308]]],[[True]])

def test_upstream_tiny_masked_reference():
    torch=pytest.importorskip('torch')
    from math_research.oracles.upstream_mechanism_reference import outer_product_reference, triangle_reference, attention_reference
    x=torch.ones((1,2,1),dtype=torch.float64)
    mask=torch.tensor([[True,False]])
    result=outer_product_reference(x,x,mask)
    assert result[0,0,0,0] == 1 and result[1,1,0,0] == 0
    pair=torch.ones((2,2,1),dtype=torch.float64)
    assert torch.equal(triangle_reference(pair,pair,torch.zeros((2,2),dtype=torch.bool),incoming=True),torch.zeros_like(pair))
    assert torch.equal(attention_reference(x.reshape(2,1,1),x.reshape(2,1,1),x.reshape(2,1,1),torch.zeros((1,2,2)),torch.tensor([False,False])),torch.zeros((2,1,1),dtype=torch.float64))

def test_upstream_nonfinite_shape_and_overflow_refused():
    torch=pytest.importorskip('torch')
    from math_research.oracles.upstream_mechanism_reference import outer_product_reference, attention_reference
    huge=torch.full((1,1,1),1e308,dtype=torch.float64)
    mask=torch.ones((1,1),dtype=torch.bool)
    with pytest.raises(ValueError):
        outer_product_reference(huge,huge,mask)
    with pytest.raises(ValueError):
        outer_product_reference(torch.ones((1,)),torch.ones((1,)),mask)
    with pytest.raises(ValueError):
        attention_reference(huge,huge,huge,torch.zeros((1,1,1)),torch.ones((1,),dtype=torch.bool))
