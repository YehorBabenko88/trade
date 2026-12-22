import sys
import pytest
from math_backtest.research.learning_event_log import LearningEvent,learning_event_id
from math_backtest.research.learning_replay import LearningReplayEngine
from math_backtest.research.decision_memory import DecisionTrace,ObservedOutcome,CounterfactualEstimate
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research.organism_checkpoint import export_state


def event(seq,d,utility=1.,attr=1.,cfs=()):
    out=ObservedOutcome(d,'h',utility,seq)
    return LearningEvent(seq,learning_event_id(out),d,'h',utility,seq,'R',(('c',attr),),cfs)


def organism():
    org=ScientificOrganismController()
    for d in ('a','b','c'):org.remember_decision(DecisionTrace(d,1,'HOLD',(),'ctx'))
    return org


@pytest.mark.parametrize('bad',[
    event(2,'b',float('nan')),
    event(2,'b',1.,1.,(CounterfactualEstimate('b','alt','h',2.,'',.9),)),
    event(2,'b',1e308,2.),
    event(2,'b',1e-200,1e-200),
    event(2,'b',1.,1.,(CounterfactualEstimate('missing','alt','h',2.,'est',.9),)),
])
def test_invalid_derived_suffix_is_atomic(bad):
    org=organism(); before=export_state(org)
    with pytest.raises(ValueError):LearningReplayEngine().replay(org,[event(1,'a'),bad])
    assert export_state(org)==before
    report=LearningReplayEngine().replay(org,[event(1,'a'),event(2,'b')])
    assert report.applied==2 and report.end_sequence==2
    assert list(org.credit_assigner._scores['c'])==[1.,1.]


def test_cumulative_credit_refusal_is_atomic():
    org=organism();before=export_state(org)
    with pytest.raises(ValueError):LearningReplayEngine().replay(org,[event(1,'a',sys.float_info.max),event(2,'b',-sys.float_info.max)])
    assert export_state(org)==before


def test_valid_batch_matches_sequential():
    events=[event(1,'a',1.),event(3,'b',2.,.5),event(4,'c',-1.)]
    one=organism();seq=organism();engine=LearningReplayEngine()
    assert engine.replay(one,events).applied==3
    for e in events:assert engine.replay(seq,[e]).applied==1
    assert export_state(one)==export_state(seq)
    assert engine.replay(one,events).applied==0
