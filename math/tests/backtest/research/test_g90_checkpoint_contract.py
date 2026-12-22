import hashlib,json,math,tempfile,unittest
from pathlib import Path
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research.structural_state_graph import StructuralStateGraph
from math_backtest.research.organism_checkpoint import save_checkpoint,load_checkpoint,export_state

def make(prior=1.0):
    g=StructuralStateGraph(min_transition_samples=2,min_confidence=.45,prior_strength=prior)
    o=ScientificOrganismController(structural_state_graph=g)
    for i,s in enumerate(('A','B','A','B','A','C'),1):
        g.observe_state(s,regime='R',sequence=i)
        g.observe_outcome(s,utility=float(i),outcome_id=f'out-{i}')
    return o

class CheckpointContract(unittest.TestCase):
    def test_matching_configuration_preserves_forecast_and_replay_boundary(self):
        o=make(3.0); dst=make(3.0)
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'state.json'; sha=save_checkpoint(o,p)
            self.assertEqual(load_checkpoint(dst,p),sha)
        a=o.structural_state_graph;b=dst.structural_state_graph
        self.assertEqual(a.forecast('A'),b.forecast('A'))
        self.assertEqual(a.node('A'),b.node('A'))
        with self.assertRaises(ValueError): b.observe_state('B',regime='R',sequence=6)
        self.assertFalse(b.observe_outcome('A',utility=100,outcome_id='out-1'))
        for g in (a,b): g.observe_state('B',regime='R',sequence=7)
        self.assertEqual(a.forecast('C'),b.forecast('C'))
    def test_configuration_mismatch_must_refuse_or_preserve_forecast(self):
        o=make(100.0); dst=make(1.0)
        before=export_state(dst)
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'state.json'; save_checkpoint(o,p)
            try: load_checkpoint(dst,p)
            except ValueError:
                self.assertEqual(export_state(dst),before); return
        self.assertEqual(o.structural_state_graph.forecast('A'),dst.structural_state_graph.forecast('A'))
    def test_checksum_consistent_invalid_graph_utility_is_refused_atomically(self):
        o=make(); dst=make(); before=export_state(dst)
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'state.json';save_checkpoint(o,p)
            envelope=json.loads(p.read_text());envelope['payload']['structural_graph']['utility']['A']=['NaN']
            canonical=json.dumps(envelope['payload'],sort_keys=True,separators=(',',':'),ensure_ascii=True)
            envelope['sha256']=hashlib.sha256(canonical.encode()).hexdigest()
            p.write_text(json.dumps(envelope))
            with self.assertRaises(ValueError): load_checkpoint(dst,p)
        self.assertEqual(export_state(dst),before)

if __name__=='__main__': unittest.main()
