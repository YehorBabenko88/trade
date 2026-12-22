import json, math, sys, hashlib, random
from fractions import Fraction
import pytest
from math_backtest.research.credit_assignment import CreditAssigner, CreditNumericRefusal, _moments
from math_backtest.research.decision_memory import LearningSignal
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research import organism_checkpoint as cp

@pytest.mark.parametrize('a,b',[(1e-200,1e-200),(-1e-200,1e-200)])
def test_score_underflow_refuses(a,b):
    c=CreditAssigner(min_samples=2,z=0)
    with pytest.raises(CreditNumericRefusal):
        c.add('c',LearningSignal('d',a,None,None,0,True),b)
    assert c.assess('c').samples==0

def test_checkpoint_domain_refusal(tmp_path):
    src=ScientificOrganismController(); dst=ScientificOrganismController()
    dst.credit_assigner.add('live',LearningSignal('d',1,None,None,0,True))
    before=cp.export_state(dst)
    payload=cp.export_state(src)
    payload['learning']['credit_scores']={'c':[sys.float_info.max,-sys.float_info.max]}
    path=tmp_path/'legacy.json'
    data=cp._canonical({'payload':payload,'sha256':hashlib.sha256(cp._canonical(payload).encode()).hexdigest()})
    path.write_text(data)
    with pytest.raises(cp.CheckpointRefusal,match='CREDIT_NUMERIC_DOMAIN'):
        cp.load_checkpoint(dst,path)
    assert cp.export_state(dst)==before and path.read_text()==data
    src.credit_assigner._scores['c']=[sys.float_info.max,-sys.float_info.max]
    with pytest.raises(cp.CheckpointRefusal,match='CREDIT_NUMERIC_DOMAIN'):
        cp.save_checkpoint(src,path)
    assert path.read_text()==data

@pytest.mark.parametrize('xs',[[1.,2.,-1.,2.],[1e-200,2e-200,-1e-200,2e-200],[sys.float_info.max,-sys.float_info.max],[5e-324,1.,-1e308],[1e308]*4,[0.],[-0.,0.]])
def test_exact_moments(xs):
    v=list(map(Fraction.from_float,xs)); n=len(v); mean=sum(v)/n
    se2=sum((x-mean)**2 for x in v)/(n*(n-1)) if n>1 else None
    assert _moments(xs)==(mean,se2)

def test_random_exact_moments():
    rng=random.Random(97)
    for _ in range(50):
        xs=[math.ldexp(rng.uniform(-1,1),rng.randrange(-1074,1024)) for i in range(rng.randrange(2,30))]
        v=list(map(Fraction.from_float,xs)); n=len(v); mean=sum(v)/n
        assert _moments(xs)==(mean,sum((x-mean)**2 for x in v)/(n*(n-1)))

def test_genuine_i_cp10():
    from pathlib import Path
    path=Path(__file__).with_name('fixture_i_cp10.json')
    raw=path.read_bytes()
    assert hashlib.sha256(raw).hexdigest()=='c2222d68342b6bf5c7ad181156e2ab5079bdb8c5c3b25fe3918838a7bc9dcb1f'
    dst=ScientificOrganismController(credit_assigner=CreditAssigner(min_samples=2))
    dst.credit_assigner.add('live',LearningSignal('d',1,None,None,0,True))
    before=cp.export_state(dst)
    with pytest.raises(cp.CheckpointRefusal,match='CREDIT_NUMERIC_DOMAIN'):
        cp.load_checkpoint(dst,path)
    assert cp.export_state(dst)==before and path.read_bytes()==raw
