import pytest
from math_backtest.research.learning_event_log import LearningEvent,learning_event_id
from math_backtest.research.decision_memory import DecisionTrace,ObservedOutcome
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research.learning_replay import LearningReplayEngine
from math_backtest.research.durable_learning_log import DurableLearningLog


def event(seq,decision,attrs,regime='R'):
    out=ObservedOutcome(decision,'h',1.,seq)
    return LearningEvent(seq,learning_event_id(out),decision,'h',1.,seq,regime,attrs)


@pytest.mark.parametrize('attrs,regime',[
    ((('c',.1),('c',.9)),'R'),(((1,.1),('1',.9)),'R'),
    ((('c',.1),),7),((('c',float('nan')),),'R')])
def test_invalid_attribution_suffix_refuses_before_first_event(attrs,regime):
    org=ScientificOrganismController()
    for d in ('a','b'):org.remember_decision(DecisionTrace(d,1,'HOLD',(),'ctx'))
    with pytest.raises(ValueError):
        LearningReplayEngine().replay(org,[event(1,'a',(('c',1.),)),event(2,'b',attrs,regime)])
    assert org.last_applied_learning_sequence==0
    assert not org.applied_learning_events and not org.decision_memory.outcomes
    assert not org.homeostasis.health and not org.credit_assigner._scores


@pytest.mark.parametrize('attrs,regime',[
    ((('c',.1),('c',.9)),'R'),(((1,.1),('1',.9)),'R'),((('c',.1),),7)])
def test_durable_append_refuses_before_store(attrs,regime):
    class Store:
        calls=0
        def append_learning_log(self,*a,**kw):self.calls+=1
    store=Store()
    with pytest.raises(ValueError):DurableLearningLog(store).append(event(1,'a',attrs,regime))
    assert store.calls==0


def test_distinct_string_keys_and_valid_suffix():
    org=ScientificOrganismController()
    for d in ('a','b'):org.remember_decision(DecisionTrace(d,1,'HOLD',(),'ctx'))
    events=[event(1,'a',(('1',.1),('01',.9))),event(2,'b',(('1',.3),))]
    result=LearningReplayEngine().replay(org,events)
    assert result.applied==2 and result.end_sequence==2
    assert list(org.credit_assigner._scores['1'])==[.1,.3]
    assert list(org.credit_assigner._scores['01'])==[.9]
    assert LearningReplayEngine().replay(org,events).applied==0
