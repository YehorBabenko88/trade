import hashlib,json,unittest
from math_backtest.research.durable_learning_log import decode_row
from math_backtest.research.learning_event_log import LearningEvent,LearningEventLog,learning_event_id
from math_backtest.research.learning_replay import LearningReplayEngine
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research.decision_memory import DecisionTrace,ObservedOutcome

def row(attrs,regime='R'):
    payload={'utility':1.0,'timestamp_ms':2,'regime':regime,'attribution':attrs,'counterfactuals':[]}
    return {'sequence':1,'event_id':learning_event_id(ObservedOutcome('d','h',1.0,2)),'decision_id':'d','horizon':'h','payload':payload,'payload_hash':hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()}
def org():
    o=ScientificOrganismController();o.remember_decision(DecisionTrace('d',1,'HOLD',(),'ctx'));return o
class Boundary(unittest.TestCase):
    def test_valid_durable_roundtrip_and_retry(self):
        e=decode_row(row([['c',.25],['q',.75]]));o=org();a=LearningReplayEngine();self.assertEqual(a.replay(o,[e]).applied,1);self.assertEqual(a.replay(o,[e]).applied,0);self.assertEqual(o.credit_assigner.assess('c').mean_score,.25);self.assertEqual(o.credit_assigner.assess('q').mean_score,.75)
    def test_corrupt_hash_refused(self):
        r=row([['c',.25]]);r['payload']['utility']=2
        with self.assertRaises(ValueError):decode_row(r)
    def test_exact_restore_duplicate_refused(self):
        l=LearningEventLog();l.append(ObservedOutcome('d','h',1.,2),{'c':.25},regime='R');p=l.export();p['events'][0]['attribution'].append(('c',.75))
        with self.assertRaises(ValueError):LearningEventLog.restore(p)
    def test_durable_duplicate_no_mutation(self):
        self.assert_refusal(row([['c',.25],['c',.75]]))
    def test_durable_mixed_key_no_mutation(self):
        self.assert_refusal(row([[1,.25],['1',.75]]))
    def test_durable_invalid_regime_no_mutation(self):
        self.assert_refusal(row([['c',.25]],regime=7))
    def assert_refusal(self,r):
        o=org();err=None
        try:LearningReplayEngine().replay(o,[decode_row(r)])
        except ValueError as ex:err=ex
        print('observed',r['payload']['attribution'],r['payload']['regime'],'error',err,'boundary',o.last_applied_learning_sequence,'scores',dict(o.credit_assigner._scores),flush=True)
        self.assertIsNotNone(err);self.assertEqual(o.last_applied_learning_sequence,0);self.assertFalse(o.credit_assigner._scores);self.assertFalse(o.applied_learning_events);self.assertFalse(o.decision_memory.outcomes)
    def test_direct_replay_duplicate_no_mutation(self):
        o=org();e=LearningEvent(1,learning_event_id(ObservedOutcome('d','h',1.,2)),'d','h',1.,2,'R',(('c',.25),('c',.75)))
        err=None
        try:LearningReplayEngine().replay(o,[e])
        except ValueError as ex:err=ex
        print('direct duplicate error',err,'boundary',o.last_applied_learning_sequence,'scores',dict(o.credit_assigner._scores),flush=True)
        self.assertIsNotNone(err);self.assertEqual(o.last_applied_learning_sequence,0);self.assertFalse(o.credit_assigner._scores)
if __name__=='__main__':unittest.main(verbosity=2)
