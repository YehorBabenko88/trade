import copy, math
import pytest
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research.organism_checkpoint import save_checkpoint,load_checkpoint,export_state
from math_backtest.research.timescale_memory import MultiTimescaleMemory

def snapshot(m):
    return (m.windows,m.decays,tuple(tuple(sorted((k,tuple(v),v.maxlen) for k,v in x.items())) for x in (m._short,m._regime,m._long)))

@pytest.mark.parametrize('bad',[float('nan'),float('inf'),float('-inf')])
def test_invalid_add_no_mutation(bad):
    m=MultiTimescaleMemory();m.add('c',1.,'R');before=snapshot(m)
    try:m.add('c',bad,'R')
    except ValueError:pass
    assert snapshot(m)==before

@pytest.mark.parametrize('good',[0.,1e308,-1e308])
def test_finite_add_control(good):
    m=MultiTimescaleMemory();before=snapshot(m)
    for _ in range(16):m.add('c',good,'R')
    assert snapshot(m)!=before
    assert m.consolidation_candidate('c','R')==good
    assert math.isfinite(m.reactive_modifier('c','R'))

def test_copy_factory_policy_identity():
    source=MultiTimescaleMemory();clone=copy.deepcopy(source)
    try:clone.windows=(2,3,4)
    except (AttributeError,ValueError,TypeError):return
    clone.add('new',1.,'R')
    assert tuple(q.maxlen for q in (clone._short['new'],clone._regime[('new','R')],clone._long['new']))==clone.windows
    assert not source._short and not source._regime and not source._long

def test_same_policy_restore_and_continue(tmp_path):
    a=ScientificOrganismController(timescale_memory=MultiTimescaleMemory(short_decay=.1))
    b=ScientificOrganismController(timescale_memory=MultiTimescaleMemory(short_decay=.1))
    for v in (0.,1.,0.,1.):a.timescale_memory.add('c',v,'R')
    p=tmp_path/'state.json';save_checkpoint(a,p);raw=p.read_bytes();load_checkpoint(b,p)
    assert export_state(a)==export_state(b) and p.read_bytes()==raw
    a.timescale_memory.add('c',.5,'R');b.timescale_memory.add('c',.5,'R')
    assert a.timescale_memory.state('c','R')==b.timescale_memory.state('c','R')
