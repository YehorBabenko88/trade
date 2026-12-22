"""Graph of invariant structural market states.

Nodes are structural equivalence classes; directed edges are observed transitions.
Prediction is empirical and confidence-gated. Novel transitions remain visible but
cannot silently become execution authority.
"""
from __future__ import annotations
from dataclasses import dataclass
from collections import Counter,defaultdict
from math import log2,isfinite,fsum

@dataclass(frozen=True)
class StateNode:
    signature:str
    visits:int
    mean_utility:float
    regimes:tuple[str,...]

@dataclass(frozen=True)
class TransitionForecast:
    source:str
    ranked:tuple[tuple[str,float,int],...]
    entropy:float
    confidence:float
    familiar:bool
    samples:int=0
    posterior_strength:float=0.0

class StructuralStateGraph:
    def __init__(self,*,min_transition_samples=5,min_confidence=.65,prior_strength=1.0):
        self.min_transition_samples=int(min_transition_samples)
        self.min_confidence=float(min_confidence);self.prior_strength=float(prior_strength)
        if self.min_transition_samples<1 or not isfinite(self.min_confidence) or not 0<=self.min_confidence<=1 or not isfinite(self.prior_strength) or self.prior_strength<=0:
            raise ValueError("invalid transition thresholds")
        self._visits=Counter();self._utility=defaultdict(list);self._regimes=defaultdict(set)
        self._edges=Counter();self._last=None;self._last_sequence=None;self._outcome_ids=set()

    def observe_state(self,signature:str,*,regime:str,sequence:int):
        sequence=int(sequence)
        if self._last_sequence is not None and sequence<=self._last_sequence:
            raise ValueError("non-monotonic structural sequence")
        self._visits[signature]+=1;self._regimes[signature].add(regime)
        if self._last is not None:self._edges[(self._last,signature)]+=1
        self._last=signature;self._last_sequence=sequence

    def observe_outcome(self,signature:str,*,utility:float,outcome_id:str|None=None):
        utility=float(utility)
        if not isfinite(utility):raise ValueError("non-finite structural utility")
        if outcome_id is not None:
            oid=str(outcome_id)
            if oid in self._outcome_ids:return False
            self._outcome_ids.add(oid)
        self._utility[signature].append(utility);return True

    def observe(self,signature:str,*,regime:str,utility:float=0.0):
        """Compatibility path for synchronous observations."""
        utility=float(utility)
        if not isfinite(utility):raise ValueError("non-finite structural utility")
        seq=0 if self._last_sequence is None else self._last_sequence+1
        self.observe_state(signature,regime=regime,sequence=seq)
        self.observe_outcome(signature,utility=utility)

    def node(self,signature:str):
        xs=self._utility.get(signature,[])
        mean=sum(xs)/len(xs) if xs else 0.0
        if xs and not isfinite(mean):
            scale=max(map(abs,xs))
            mean=(fsum(x/scale for x in xs)/len(xs))*scale
        return StateNode(signature,self._visits[signature],mean,
                         tuple(sorted(self._regimes.get(signature,set()))))

    def forecast(self,source:str):
        outs=[(t,n) for (s,t),n in self._edges.items() if s==source]
        total=sum(n for _,n in outs)
        if not total:return TransitionForecast(source,(),0.0,0.0,False,0,self.prior_strength)
        k=len(outs)
        try:
            denom=total+self.prior_strength*k
        except OverflowError:
            # Python converts the unbounded count to float before addition.
            # Preserve exact counts and the binary-float prior as a rational;
            # integer true division rounds only the final bounded probability.
            prior_num,prior_den=self.prior_strength.as_integer_ratio()
            exact_denom=total*prior_den+prior_num*k
            probabilities=((t,(n*prior_den+prior_num)/exact_denom,n) for t,n in outs)
        else:
            if isfinite(denom):
                probabilities=((t,(n+self.prior_strength)/denom,n) for t,n in outs)
            else:
                scale=max(total,self.prior_strength)
                scaled_prior=self.prior_strength/scale
                scaled_denom=total/scale+scaled_prior*k
                probabilities=((t,(n/scale+scaled_prior)/scaled_denom,n) for t,n in outs)
        ranked=tuple(sorted(probabilities,key=lambda x:(-x[1],x[0])))
        entropy=-sum(p*log2(p) for _,p,_ in ranked if p>0)
        max_entropy=log2(k) if k>1 else 0.0
        concentration=1.0 if max_entropy==0 else max(0.0,1-entropy/max_entropy)
        # Confidence is deliberately sample-limited: concentration cannot make
        # one or two deterministic observations look scientifically mature.
        sample_factor=total/(total+self.min_transition_samples)
        confidence=sample_factor*(.5+.5*concentration)
        familiar=total>=self.min_transition_samples and confidence>=self.min_confidence
        return TransitionForecast(source,ranked,entropy,confidence,familiar,total,self.prior_strength)

    def predicted_targets(self,source:str,*,min_probability=.1):
        f=self.forecast(source)
        if not f.familiar:return ()
        return tuple(t for t,p,_ in f.ranked if p>=min_probability)

    def transition_surprise(self,source:str,target:str):
        f=self.forecast(source)
        probs={t:p for t,p,_ in f.ranked}
        p=probs.get(target,0.0)
        return 1.0 if p<=0 else min(1.0,-log2(p)/16)

    def execution_permission(self,source:str):
        f=self.forecast(source)
        if not f.familiar:return False,("transition_graph_unfamiliar",)
        return True,()
