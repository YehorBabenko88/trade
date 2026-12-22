import hashlib,json
import pytest
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research.organism_checkpoint import save_checkpoint,load_checkpoint,export_state

def populated():
    org=ScientificOrganismController();g=org.structural_state_graph
    g.observe_state('A',regime='R',sequence=-2)
    g.observe_state('B',regime='R',sequence=0)
    g.observe_outcome('unvisited',utility=3.0,outcome_id='deferred')
    return org

@pytest.mark.parametrize('mutate',[
    lambda g:g['visits'].__setitem__('A',True),
    lambda g:g['edges'][0].__setitem__(2,True),
    lambda g:g['edges'][0].__setitem__(2,1.5),
    lambda g:g['edges'].append(g['edges'][0][:]),
    lambda g:g['utility'].__setitem__('A',[True]),
    lambda g:g['regimes'].__setitem__('A',['R','R']),
    lambda g:g['outcome_ids'].append('deferred'),
    lambda g:g.__setitem__('last_sequence',False),
    lambda g:g.pop('last_sequence'),
])
def test_lossy_graph_decode_refused(tmp_path,mutate):
    src=populated();live=ScientificOrganismController();before=export_state(live)
    p=tmp_path/'state.json';save_checkpoint(src,p)
    env=json.loads(p.read_text());mutate(env['payload']['structural_graph'])
    raw=json.dumps(env['payload'],sort_keys=True,separators=(',',':'),ensure_ascii=True)
    env['sha256']=hashlib.sha256(raw.encode()).hexdigest();p.write_text(json.dumps(env))
    with pytest.raises(ValueError):load_checkpoint(live,p)
    assert export_state(live)==before

def test_existing_checkpoint_valid_signed_sequence_and_deferred_outcome(tmp_path):
    src=populated();dst=ScientificOrganismController();p=tmp_path/'state.json'
    digest=save_checkpoint(src,p);assert load_checkpoint(dst,p)==digest
    assert export_state(src)==export_state(dst)

def test_invalid_graph_save_preserves_previous_bytes(tmp_path):
    src=populated();p=tmp_path/'state.json';save_checkpoint(src,p);before=p.read_bytes()
    src.structural_state_graph._visits['A']=-1
    with pytest.raises(ValueError):save_checkpoint(src,p)
    assert p.read_bytes()==before and not p.with_suffix('.json.tmp').exists()
