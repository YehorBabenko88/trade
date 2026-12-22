import hashlib,json
import pytest
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research.structural_state_graph import StructuralStateGraph
from math_backtest.research.organism_checkpoint import save_checkpoint,load_checkpoint,export_state

def seeded(prior=1.,samples=2,confidence=.45):
    g=StructuralStateGraph(prior_strength=prior,min_transition_samples=samples,min_confidence=confidence)
    o=ScientificOrganismController(structural_state_graph=g)
    for i,s in enumerate(('A','B','A','B','A','C'),1):
        g.observe_state(s,regime='R',sequence=i)
        g.observe_outcome(s,utility=float(i),outcome_id=f'out-{i}')
    return o

def rewrite(path,payload):
    raw=json.dumps(payload,sort_keys=True,separators=(',',':'),ensure_ascii=True)
    path.write_text(json.dumps({'payload':payload,'sha256':hashlib.sha256(raw.encode()).hexdigest()},sort_keys=True,separators=(',',':'),ensure_ascii=True))

def refused(dst,path,code=None):
    before=export_state(dst);data=path.read_bytes()
    with pytest.raises(ValueError) as err:load_checkpoint(dst,path)
    if code:assert getattr(err.value,'code',None)==code
    assert export_state(dst)==before and path.read_bytes()==data

@pytest.mark.parametrize('other',[{'prior':100.},{'samples':3},{'confidence':.7}])
def test_policy_mismatch(tmp_path,other):
    path=tmp_path/'state.json';save_checkpoint(seeded(),path)
    refused(seeded(**other),path,'GRAPH_POLICY_MISMATCH')

def test_policy_in_digest(tmp_path):
    a=tmp_path/'a';b=tmp_path/'b'
    assert save_checkpoint(seeded(1.),a)!=save_checkpoint(seeded(100.),b)
    assert a.read_bytes()!=b.read_bytes()

def test_v4_is_preserved_and_refused(tmp_path):
    path=tmp_path/'old.json';p=export_state(seeded());p['schema_version']=4;p.pop('structural_graph_policy',None);rewrite(path,p)
    refused(seeded(),path,'LEGACY_GRAPH_POLICY_UNBOUND')

def test_policy_missing(tmp_path):
    path=tmp_path/'bad.json';p=export_state(seeded());p.pop('structural_graph_policy',None);rewrite(path,p)
    refused(seeded(),path,'INVALID_GRAPH_POLICY')

def test_raw_duplicate(tmp_path):
    path=tmp_path/'bad.json';save_checkpoint(seeded(),path)
    s=path.read_text();assert '"visits":{"A":3,' in s
    path.write_text(s.replace('"visits":{"A":3,','"visits":{"A":99,"A":3,',1))
    refused(seeded(),path,'DUPLICATE_CHECKPOINT_KEY')

def test_valid_roundtrip(tmp_path):
    path=tmp_path/'state.json';src=seeded(3.);dst=seeded(3.)
    digest=save_checkpoint(src,path);assert load_checkpoint(dst,path)==digest
    assert export_state(dst)==export_state(src)
    a=src.structural_state_graph;b=dst.structural_state_graph
    assert a.forecast('A')==b.forecast('A')
    with pytest.raises(ValueError):b.observe_state('B',regime='R',sequence=6)
    assert not b.observe_outcome('A',utility=100,outcome_id='out-1')
    for g in (a,b):g.observe_state('B',regime='R',sequence=7)
    assert a.forecast('C')==b.forecast('C')

@pytest.mark.parametrize('mutate',[
    lambda p:p.pop('structural_graph'),
    lambda p:p['structural_graph']['visits'].update(A=True),
    lambda p:p['structural_graph']['visits'].update(A=-1),
    lambda p:p['structural_graph']['visits'].update(A=3.75),
    lambda p:p['structural_graph']['utility'].update(A=['NaN']),
    lambda p:p['structural_graph']['edges'][0].__setitem__(2,-2),
    lambda p:p['structural_graph']['edges'].append(p['structural_graph']['edges'][0][:]),
    lambda p:p['structural_graph'].update(last_sequence='6'),
    lambda p:p['structural_graph'].update(outcome_ids=[1,'1']),
])
def test_corrupt_state(tmp_path,mutate):
    path=tmp_path/'bad.json';p=export_state(seeded());mutate(p);rewrite(path,p)
    refused(seeded(),path)
