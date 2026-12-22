"""G r97 scoped regression witnesses; original suites remain unchanged."""
import math
import pytest
from math_backtest.research.credit_assignment import CreditAssigner,CreditNumericRefusal
from math_backtest.research.decision_memory import DecisionTrace,ObservedOutcome,LearningSignal
from math_backtest.research.learning_event_log import LearningEventLog
from math_backtest.research.organism_controller import ScientificOrganismController

@pytest.mark.parametrize("scores",[[1e-200,-1e-200],[1e200,-1e200],[1e308,1e308]])
def test_credit_extreme_finite(scores):
    c=CreditAssigner(min_samples=2,z=1)
    for x in scores:
        c.add("c",LearningSignal("d",x,None,None,0,True))
    r=c.assess("c")
    assert all(math.isfinite(x) for x in (r.mean_score,r.standard_error,r.confidence_margin,r.modulation))
    if scores[0]==-scores[1]:
        assert r.standard_error>0 and r.verdict=="UNCERTAIN"
    else:
        assert r.mean_score==1e308 and r.verdict=="BENEFICIAL"

def test_overflow_credit_refused_before_append():
    c=CreditAssigner()
    with pytest.raises(CreditNumericRefusal):
        c.add("c",LearningSignal("d",1e308,None,None,0,True),2)
    assert c.assess("c").samples==0

@pytest.mark.parametrize("attrs,regime", [({"c":1},[]),({1:1,"1":1},"R"),({"c":float("nan")},"R"),({"a":1,"b":float("inf")},"R")])
def test_preclaim_refusal(attrs,regime):
    org=ScientificOrganismController()
    org.remember_decision(DecisionTrace("d",1,"HOLD",(),"ctx"))
    class Store:
        calls=0
        def claim_learning_event(self,*args,**kwargs):
            self.calls+=1
            return True
    store=Store()
    with pytest.raises(ValueError):
        org.learn_decision(ObservedOutcome("d","h",1.,2),attrs,regime=regime,learning_store=store)
    assert store.calls==0
    assert not org.decision_memory.outcomes
    assert not org.homeostasis.health
    assert not org.timescale_memory._short
    assert not org.credit_assigner._scores
    assert not org.applied_learning_events

def test_log_mixed_key_refusal():
    log=LearningEventLog()
    with pytest.raises(ValueError):
        log.append(ObservedOutcome("d","h",1.,2),{1:1,"1":1},regime="R")
    assert not log.events()

def test_log_duplicate_restore_refusal():
    log=LearningEventLog()
    log.append(ObservedOutcome("d","h",1.,2),{"c":1},regime="R")
    payload=log.export()
    payload["events"][0]["attribution"].append(("c",2))
    with pytest.raises(ValueError):
        LearningEventLog.restore(payload)
