"""Review-only checkpoint graph consistency witnesses; not an approved schema."""
import hashlib,json,tempfile,unittest
from pathlib import Path
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research.structural_state_graph import StructuralStateGraph
from math_backtest.research.organism_checkpoint import save_checkpoint,load_checkpoint,export_state

def make():
    g=StructuralStateGraph(min_transition_samples=2,min_confidence=.45)
    o=ScientificOrganismController(structural_state_graph=g)
    for i,s in enumerate(('A','B','A','B','A','C'),1):
        g.observe_state(s,regime='R',sequence=i)
        g.observe_outcome(s,utility=float(i),outcome_id=f'out-{i}')
    return o

class CheckpointIntegrity(unittest.TestCase):
    def refusal(self, mutate, *, rehash=True):
        src=make(); dst=make(); before=export_state(dst)
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'state.json';save_checkpoint(src,p)
            env=json.loads(p.read_text());mutate(env['payload']['structural_graph'])
            if rehash:
                raw=json.dumps(env['payload'],sort_keys=True,separators=(',',':'),ensure_ascii=True)
                env['sha256']=hashlib.sha256(raw.encode()).hexdigest()
            p.write_text(json.dumps(env))
            with self.assertRaises(ValueError):load_checkpoint(dst,p)
        self.assertEqual(export_state(dst),before)
    def test_checksum_mismatch_refused_without_mutation(self):
        self.refusal(lambda g:g['visits'].__setitem__('A',-1),rehash=False)
    def test_invalid_non_numeric_utility_refused_without_mutation(self):
        self.refusal(lambda g:g['utility'].__setitem__('A',['not-a-number']))
    def test_negative_visit_count_refused(self):
        self.refusal(lambda g:g['visits'].__setitem__('A',-1))
    def test_negative_edge_count_refused(self):
        self.refusal(lambda g:g['edges'][0].__setitem__(2,-2))
    def test_conflicting_duplicate_edge_refused(self):
        self.refusal(lambda g:g['edges'].append([g['edges'][0][0],g['edges'][0][1],17]))
    def test_string_sequence_refused(self):
        self.refusal(lambda g:g.__setitem__('last_sequence','6'))
    def test_fractional_visit_count_refused(self):
        self.refusal(lambda g:g['visits'].__setitem__('A',3.75))

if __name__=='__main__':unittest.main()
