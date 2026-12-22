"""Deterministic event log for scientific learning.

The log is the source of truth: unique decision/horizon events are replayed in
sequence order. Derived adaptive state may be rebuilt after a crash.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Mapping,Sequence
import hashlib,json,math
from .decision_memory import ObservedOutcome,CounterfactualEstimate

@dataclass(frozen=True)
class LearningEvent:
    sequence:int
    event_id:str
    decision_id:str
    horizon:str
    utility:float
    timestamp_ms:int
    regime:str
    attribution:tuple[tuple[str,float],...]
    counterfactuals:tuple[CounterfactualEstimate,...]=()

def learning_event_id(outcome:ObservedOutcome)->str:
    raw=f"{outcome.decision_id}\0{outcome.horizon}".encode()
    return hashlib.sha256(raw).hexdigest()

def validated_attribution_pairs(pairs,regime):
    """Reject key erasure before conversion to a mapping on every ingress."""
    if type(regime) is not str:
        raise ValueError("invalid learning event regime")
    seen=set();attrs=[]
    for key,value in pairs:
        if type(key) is not str or key in seen:
            raise ValueError("invalid or duplicate learning attribution key")
        try:v=float(value)
        except (TypeError,ValueError,OverflowError) as exc:
            raise ValueError("invalid learning attribution") from exc
        if not math.isfinite(v):raise ValueError("non-finite attribution")
        seen.add(key);attrs.append((key,v))
    return tuple(attrs)


class LearningEventLog:
    SCHEMA_VERSION=1
    def __init__(self):
        self._events:dict[tuple[str,str],LearningEvent]={}
        self._next=1

    def append(self,outcome:ObservedOutcome,attribution:Mapping[str,float],*,regime:str,
               counterfactuals:Sequence[CounterfactualEstimate]=()):
        if not math.isfinite(outcome.utility):raise ValueError("non-finite utility")
        attrs=tuple(sorted(validated_attribution_pairs(attribution.items(),regime)))
        key=(outcome.decision_id,outcome.horizon)
        existing=self._events.get(key)
        candidate=(float(outcome.utility),int(outcome.timestamp_ms),str(regime),attrs,tuple(counterfactuals))
        if existing is not None:
            prior=(existing.utility,existing.timestamp_ms,existing.regime,existing.attribution,existing.counterfactuals)
            if prior!=candidate:raise ValueError("learning event collision")
            return existing,False
        e=LearningEvent(self._next,learning_event_id(outcome),outcome.decision_id,outcome.horizon,
                        float(outcome.utility),int(outcome.timestamp_ms),str(regime),attrs,tuple(counterfactuals))
        self._events[key]=e;self._next+=1
        return e,True

    def events(self,after_sequence=0):
        return tuple(sorted((e for e in self._events.values() if e.sequence>after_sequence),
                            key=lambda e:e.sequence))

    def export(self):
        return {"schema_version":self.SCHEMA_VERSION,"events":[
            {"sequence":e.sequence,"event_id":e.event_id,"decision_id":e.decision_id,
             "horizon":e.horizon,"utility":e.utility,"timestamp_ms":e.timestamp_ms,
             "regime":e.regime,"attribution":list(e.attribution),
             "counterfactuals":[{"decision_id":x.decision_id,"horizon":x.horizon,
                "alternative_action":x.alternative_action,"estimated_utility":x.estimated_utility,
                "confidence":x.confidence,"estimator":x.estimator,"assumptions":list(x.assumptions)}
                for x in e.counterfactuals]}
            for e in self.events()]}

    @classmethod
    def restore(cls,payload):
        if int(payload.get("schema_version",-1))!=cls.SCHEMA_VERSION:raise ValueError("unsupported learning log schema")
        log=cls();last=0
        for raw in payload.get("events",[]):
            seq=int(raw["sequence"])
            if seq<=last:raise ValueError("non-monotonic learning log sequence")
            cfs=tuple(CounterfactualEstimate(**{**x,"assumptions":tuple(x.get("assumptions",()))})
                      for x in raw.get("counterfactuals",[]))
            outcome=ObservedOutcome(str(raw["decision_id"]),str(raw["horizon"]),
                                    float(raw["utility"]),int(raw["timestamp_ms"]))
            attrs=dict(validated_attribution_pairs(raw.get("attribution",[]),raw["regime"]))
            event,new=log.append(outcome,attrs,regime=raw["regime"],counterfactuals=cfs)
            if event.event_id!=str(raw["event_id"]):raise ValueError("learning event id mismatch")
            # Preserve durable sequence numbers; gaps are allowed for DB sequences.
            log._events[(event.decision_id,event.horizon)]=LearningEvent(
                seq,event.event_id,event.decision_id,event.horizon,event.utility,event.timestamp_ms,
                event.regime,event.attribution,event.counterfactuals)
            last=seq
        log._next=last+1
        return log
