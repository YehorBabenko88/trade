import json, hashlib, math
from types import SimpleNamespace
import pytest
from math_backtest.research.organism_controller import ScientificOrganismController as Org
from math_backtest.research.credit_assignment import CreditAssigner
from math_backtest.research.timescale_memory import MultiTimescaleMemory as Memory
from math_backtest.research import organism_checkpoint as cp

@pytest.mark.parametrize('bad',[1,True,[],None])
@pytest.mark.parametrize('field',['channel','regime'])
def test_runtime_identity_atomic(field,bad):
    m=Memory();m.add('c',.25,'R')
    before=repr((m._short,m._regime,m._long))
    with pytest.raises((ValueError,TypeError)):
        m.add(bad if field=='channel' else 'c',.5,bad if field=='regime' else 'R')
    assert repr((m._short,m._regime,m._long))==before

@pytest.mark.parametrize('part',['short','regime','long','credit'])
def test_invalid_live_key_save(tmp_path,part):
    o=Org();m=o.timescale_memory;m.add('1',.1,'R');o.credit_assigner._scores['1'].append(.1)
    p=tmp_path/'state.json';cp.save_checkpoint(o,p);raw=p.read_bytes()
    if part=='short':m._short[1].append(.9)
    elif part=='regime':m._regime[('1',1)].append(.9)
    elif part=='long':m._long[1].append(.9)
    else:o.credit_assigner._scores[1].append(.9)
    with pytest.raises((ValueError,TypeError)):cp.save_checkpoint(o,p)
    assert p.read_bytes()==raw and set(tmp_path.iterdir())=={p}

@pytest.mark.parametrize('src,dst,scores',[
    ({'min_samples':2},{'min_samples':9},[1.]*8),
    ({'min_samples':2,'z':0.},{'min_samples':2,'z':10.},[1.,2.,-1.,2.]),
    ({'min_samples':2,'max_modulation':.1},{'min_samples':2,'max_modulation':.2},[1.]*8),
])
def test_credit_policy_continuation(tmp_path,src,dst,scores):
    a=Org(credit_assigner=CreditAssigner(**src));b=Org(credit_assigner=CreditAssigner(**dst));c=Org(credit_assigner=CreditAssigner(**src))
    for score in scores:a.credit_assigner.add('c',SimpleNamespace(realized_utility=score,regret=None))
    p=tmp_path/'state.json';d=cp.save_checkpoint(a,p);raw=p.read_bytes();before=cp.export_state(b)
    with pytest.raises(ValueError):cp.load_checkpoint(b,p)
    assert cp.export_state(b)==before and p.read_bytes()==raw
    assert cp.load_checkpoint(c,p)==d
    assert a.credit_assigner.assess('c')==c.credit_assigner.assess('c')
    for x in (a,c):x.credit_assigner.add('c',SimpleNamespace(realized_utility=.5,regret=None))
    assert a.credit_assigner.assess('c')==c.credit_assigner.assess('c')

@pytest.mark.parametrize('bad',[float('nan'),float('inf'),float('-inf'),-.2])
@pytest.mark.parametrize('method',['cap','tolerance'])
def test_invalid_threshold_refusal(bad,method):
    m=Memory()
    for _ in range(16):m.add('c',-1.,'B')
    m.add('c',1.,'A');before=repr((m._short,m._regime,m._long))
    with pytest.raises(ValueError):
        if method=='cap':m.reactive_modifier('c','A',cap=bad)
        else:m.consolidation_candidate('c','A',agreement_tolerance=bad)
    assert repr((m._short,m._regime,m._long))==before
