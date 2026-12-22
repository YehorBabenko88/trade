import hashlib,json,tempfile,unittest
from pathlib import Path
from math_backtest.research.organism_checkpoint import export_state,load_checkpoint
from math_backtest.research.organism_controller import ScientificOrganismController

def canonical(x):
    return json.dumps(x,sort_keys=True,separators=(',',':'),ensure_ascii=True)

def seeded():
    o=ScientificOrganismController()
    g=o.structural_state_graph
    g.observe_state('A',regime='QUIET',sequence=0)
    g.observe_state('B',regime='QUIET',sequence=1)
    g.observe_outcome('B',utility=0.25,outcome_id='1')
    return o

class CheckpointAdmission(unittest.TestCase):
    def setUp(self):
        self.org=seeded()
        self.before=export_state(self.org)
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'state.json'
    def write(self,mutator=lambda p:None,raw_mutator=lambda s:s):
        payload=export_state(seeded())
        mutator(payload)
        envelope={'payload':payload,'sha256':hashlib.sha256(canonical(payload).encode()).hexdigest()}
        self.path.write_text(raw_mutator(canonical(envelope)),encoding='utf-8')
    def refuse(self):
        try:
            load_checkpoint(self.org,self.path)
        except (ValueError,TypeError):
            self.assertEqual(export_state(self.org),self.before)
        else:
            print('ACCEPTED',export_state(self.org)['structural_graph'],flush=True)
            self.fail('malformed checkpoint accepted')
    def test_valid(self):
        self.write();load_checkpoint(self.org,self.path)
        self.assertEqual(export_state(self.org),self.before)
    def test_bool_visit(self):
        self.write(lambda p:p['structural_graph']['visits'].update(A=True));self.refuse()
    def test_mixed_outcome_identity(self):
        self.write(lambda p:p['structural_graph'].update(outcome_ids=[1,'1']));self.refuse()
    def test_missing_graph(self):
        self.write(lambda p:p.pop('structural_graph'));self.refuse()
    def test_raw_duplicate_key(self):
        self.write(raw_mutator=lambda s:s.replace('"visits":{"A":1,','"visits":{"A":99,"A":1,',1));self.refuse()

if __name__=='__main__':unittest.main(verbosity=2)
