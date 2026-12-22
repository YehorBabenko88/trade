from dataclasses import dataclass

# REVIEW candidate: structural split only, not a source attestation or admission.
@dataclass(frozen=True)
class ResearchSplitClock:
    decision_ms:int
    feature_available_hi_ms:int
    feature_maturity_ms:int
    label_end_ms:int
    label_available_hi_ms:int
    label_maturity_ms:int


def purged_chronological_split(rows, *, fit_cutoff_ms, selection_cutoff_ms,
                               evaluation_cutoff_ms):
    """Explicit three-way chronological split; return indices, not evidence.

    Clocks must already be bound to the existing Grid roster by its owner.
    No source acquisition, witness selection, fitting, or execution authority.
    Labels crossing the respective strict boundary are purged, never reassigned.
    """
    def clock(v):
        return type(v) is int and 0 <= v <= 2**53-1
    cuts=(fit_cutoff_ms,selection_cutoff_ms,evaluation_cutoff_ms)
    if not all(map(clock,cuts)) or not cuts[0]<cuts[1]<cuts[2]:
        raise ValueError('SPLIT_CUTOFF')
    if type(rows) is not tuple or not 1<=len(rows)<=1000:
        raise ValueError('SPLIT_DIMENSION')
    groups=[[],[],[]];purged=[];previous=-1
    for i,r in enumerate(rows):
        if type(r) is not ResearchSplitClock:
            raise ValueError('SPLIT_CLOCK')
        d,a,m,e,la,lm=(r.decision_ms,r.feature_available_hi_ms,
                     r.feature_maturity_ms,r.label_end_ms,
                     r.label_available_hi_ms,r.label_maturity_ms)
        if not all(map(clock,(d,a,m,e,la,lm))) or not (
            previous<d and a<d and m<d and d<e and e<=la and e<=lm):
            raise ValueError('SPLIT_CLOCK')
        previous=d
        if d>=cuts[2]:
            raise ValueError('SPLIT_OUTSIDE_WINDOW')
        group=0 if d<cuts[0] else 1 if d<cuts[1] else 2
        if max(e,la,lm)>=cuts[group]:
            purged.append(i)
        else:
            groups[group].append(i)
    return {'train':tuple(groups[0]),'validation':tuple(groups[1]),
            'test':tuple(groups[2]),'purged':tuple(purged),
            'structurally_eligible':all(bool(g) for g in groups),
            'qualified':False,'execution_authority':False,'trading_authorized':False}

# Internal Math REVIEW only. Caller-declared clocks, not market attestation.
import math
from statistics import mean, pstdev
from math_paper.strategy_entries import _freeze


def _ml_clock(x):
    if type(x) is not int or not 0 <= x <= 2**53-1:
        raise ValueError('ML_CLOCK')
    return x


def _ml_number(x):
    if type(x) not in (int,float) or not math.isfinite(x) or abs(x)>1e150:
        raise ValueError('ML_NUMBER')
    return float(x)


@dataclass(frozen=True)
class ResearchBar:
    start_ms:int
    end_ms:int
    available_hi_ms:int
    maturity_ms:int
    open:float
    high:float
    low:float
    close:float
    volume:float


def _bars_checked(bars):
    if type(bars) is not tuple or not 1<=len(bars)<=1000:
        raise ValueError('ML_BARS')
    out=[]; previous=None; width=None
    for b in bars:
        if type(b) is not ResearchBar:raise ValueError('ML_BAR')
        s,e,a,m=map(_ml_clock,(b.start_ms,b.end_ms,b.available_hi_ms,b.maturity_ms))
        o,h,l,c,v=map(_ml_number,(b.open,b.high,b.low,b.close,b.volume))
        if not (s<e<=a and e<=m and 0<l<=min(o,c)<=max(o,c)<=h and v>=0):raise ValueError('ML_BAR')
        if previous is not None and (s!=previous or e-s!=width):raise ValueError('ML_BAR_CONTINUITY')
        previous=e;width=e-s
        out.append(ResearchBar(s,e,a,m,o,h,l,c,v))
    return tuple(out)


@dataclass(frozen=True)
class LabelRow:
    decision_ms:int
    horizon_bars:int
    future_return:float
    mfe:float
    mae:float
    up:int
    label_end_ms:int
    label_available_hi_ms:int
    label_maturity_ms:int
    label_basis:str="CALLER_DECLARED_UNQUALIFIED"


def build_labels(bars, decisions, *, horizon_bars, evaluation_cutoff_ms, label_basis="NEXT_FULL_BAR_OPEN_TO_CLOSE"):
    """Fixed bar-horizon diagnostic; never substitutes a market witness.

    Decision is strictly after reference bar availability/maturity. Entry is
    the first fully future bar open; the horizon is measured in full bars.
    Endpoint/availability/maturity must all precede evaluation cutoff.
    Missing or immature endpoints produce no label. Explicit single series.
    """
    bs=_bars_checked(bars); cut=_ml_clock(evaluation_cutoff_ms)
    if label_basis not in ("NEXT_FULL_BAR_OPEN_TO_CLOSE","CLOSE_CLOSE"):raise ValueError("ML_LABEL_BASIS")
    if type(horizon_bars) is not int or not 1<=horizon_bars<=60:raise ValueError('ML_HORIZON')
    if type(decisions) is not tuple or len(decisions)!=len(bs):raise ValueError('ML_DECISIONS')
    out=[];prev=-1
    for i,(b,d) in enumerate(zip(bs,decisions)):
        d=_ml_clock(d)
        if d<=prev or not b.end_ms<=d<b.end_ms+(b.end_ms-b.start_ms):raise ValueError('ML_DECISIONS')
        prev=d
        if max(b.available_hi_ms,b.maturity_ms)>=d:continue
        first=i+1
        while first<len(bs) and bs[first].start_ms<d:first+=1
        if label_basis=="CLOSE_CLOSE":first=i+1
        j=first+horizon_bars
        if j>len(bs):continue
        window=bs[first:j]; e=window[-1].end_ms
        a=max(x.available_hi_ms for x in window);m=max(x.maturity_ms for x in window)
        if not d<e or max(e,a,m)>=cut:continue
        entry=window[0].open if label_basis=="NEXT_FULL_BAR_OPEN_TO_CLOSE" else b.close
        ret=_ml_number(window[-1].close/entry-1)
        mfe=_ml_number(max(x.high/entry-1 for x in window));mae=_ml_number(min(x.low/entry-1 for x in window))
        out.append(LabelRow(d,horizon_bars,ret,mfe,mae,int(ret>0),e,a,m,label_basis))
    return tuple(out)


@dataclass(frozen=True)
class FeatureRow:
    decision_ms:int
    feature_available_hi_ms:int
    feature_maturity_ms:int
    values:object
    regime:str="UNKNOWN"


def build_feature_rows(bars, decisions, *, lookback=20):
    """OHLCV subset of donor features; no inferred signed flow or readiness.

    Full warmup only, strict clocks for the entire required prefix window.
    No training/normalization or target observation is used here.
    """
    bs=_bars_checked(bars)
    if type(lookback) is not int or not 2<=lookback<=60:raise ValueError('ML_LOOKBACK')
    if type(decisions) is not tuple or len(decisions)!=len(bs):raise ValueError('ML_DECISIONS')
    out=[];prev=-1
    for i,(b,d) in enumerate(zip(bs,decisions)):
        d=_ml_clock(d)
        if d<=prev or not b.end_ms<=d<b.end_ms+(b.end_ms-b.start_ms):raise ValueError('ML_DECISIONS')
        prev=d
        if i<lookback:continue
        hist=bs[i-lookback:i+1];a=max(x.available_hi_ms for x in hist);m=max(x.maturity_ms for x in hist)
        if max(a,m)>=d:continue
        returns=[q.close/p.close-1 for p,q in zip(hist,hist[1:])]
        vbase=mean(x.volume for x in hist[:-1]);p=hist[-2].close
        values={'return_1':returns[-1],'window_return':b.close/hist[0].close-1,
                'realized_vol':pstdev(returns),'range_pct':(b.high-b.low)/p,
                'body_pct':(b.close-b.open)/p,'volume':b.volume}
        # Missing or zero-volume baseline is not silently mapped to zero.
        if vbase>0:values['volume_expansion']=b.volume/vbase
        else:continue
        for x in values.values():_ml_number(x)
        regime_rows=tuple((q.end_ms,max(p.available_hi_ms,q.available_hi_ms),max(p.maturity_ms,q.maturity_ms),r,(q.high-q.low)/p.close) for p,q,r in zip(hist,hist[1:],returns))
        out.append(FeatureRow(d,a,m,_freeze(values),classify_regime(regime_rows,cutoff_ms=d)))
    return tuple(out)


@dataclass(frozen=True)
class ModelPrediction:
    probability_up:float
    score:float


def _ml_sigmoid(x):
    if not math.isfinite(x):raise ValueError('ML_SCORE')
    z=math.exp(-abs(x));return 1/(1+z) if x>=0 else z/(1+z)


def _pair_name(pair):
    import json
    return "@pair:"+json.dumps(pair,separators=(",",":"),ensure_ascii=True)


def _interaction_design(row,pairs):
    if any(type(k) is not str or k.startswith("@pair:") for k in row):raise ValueError('ML_FEATURE_SCHEMA')
    out=dict(row)
    for a,b in pairs:
        if a not in row or b not in row:raise ValueError('ML_INTERACTION_SCHEMA')
        out[_pair_name((a,b))]=_ml_number(_ml_number(row[a])*_ml_number(row[b]))
    return out


@dataclass(frozen=True)
class FrozenLogistic:
    feature_names:tuple
    means:tuple
    scales:tuple
    weights:tuple
    bias:float
    configuration:object

    def predict_one(self,row):
        row=_interaction_design(row,self.configuration.get("interaction_pairs",()))
        if set(row)!=set(self.feature_names):raise ValueError('ML_FEATURE_SCHEMA')
        x=tuple((_ml_number(row[k])-m)/s for k,m,s in zip(self.feature_names,self.means,self.scales))
        score=self.bias+math.fsum(w*v for w,v in zip(self.weights,x))
        return ModelPrediction(_ml_sigmoid(score),score)


class LogisticBaseline:
    balanced=False
    def __init__(self, *, learning_rate=.05, epochs=300, l2=1e-4, interaction_pairs=()):
        lr=_ml_number(learning_rate);pen=_ml_number(l2)
        if not 0<lr<=1 or not 0<=pen<=1 or type(epochs) is not int or not 1<=epochs<=2000:raise ValueError('ML_CONFIG')
        if type(interaction_pairs) is not tuple or len(interaction_pairs)>16 or any(type(pair) is not tuple or len(pair)!=2 or any(type(k) is not str or not k or k.startswith("@pair:") for k in pair) or pair[0]>=pair[1] for pair in interaction_pairs) or len(set(interaction_pairs))!=len(interaction_pairs):raise ValueError('ML_INTERACTION_SCHEMA')
        self.configuration=_freeze(dict(learning_rate=lr,epochs=epochs,l2=pen,balanced=self.balanced,interaction_pairs=interaction_pairs))
        self.snapshot=None

    def fit(self,rows,labels):
        if type(rows) not in (list,tuple) or type(labels) not in (list,tuple) or len(rows)>1000 or len(labels)>1000:raise ValueError('ML_TRAIN_SUPPORT')
        rows=tuple(_interaction_design(r,self.configuration["interaction_pairs"]) for r in rows);ys=tuple(labels)
        if not 2<=len(rows)<=1000 or len(rows)!=len(ys) or any(type(y) is not int or y not in (0,1) for y in ys) or set(ys)!={0,1}:raise ValueError('ML_TRAIN_SUPPORT')
        if not 1<=len(rows[0])<=64 or any(type(k) is not str for k in rows[0]):raise ValueError('ML_FEATURE_SCHEMA')
        names=tuple(sorted(rows[0]));n=len(rows)
        if not 1<=len(names)<=64 or any(set(row)!=set(names) for row in rows):raise ValueError('ML_FEATURE_SCHEMA')
        xs=[tuple(_ml_number(row[k]) for k in names) for row in rows]
        columns=list(zip(*xs));means=tuple(mean(c) for c in columns);scales=tuple(pstdev(c) or 1. for c in columns)
        xx=[tuple((v-m)/s for v,m,s in zip(r,means,scales)) for r in xs]
        counts=(ys.count(0),ys.count(1))
        sw=tuple(n/(2*counts[y]) if self.balanced else 1. for y in ys);total=sum(sw)
        w=[0.]*len(names);bias=0.;cfg=self.configuration
        for _ in range(cfg['epochs']):
            es=[(_ml_sigmoid(bias+math.fsum(a*b for a,b in zip(w,x)))-y)*q for x,y,q in zip(xx,ys,sw)]
            gw=[math.fsum(e*x[j] for e,x in zip(es,xx))/total for j in range(len(w))]
            w=[a-cfg['learning_rate']*(g+cfg['l2']*a) for a,g in zip(w,gw)]
            bias-=cfg['learning_rate']*math.fsum(es)/total
        if not all(map(math.isfinite,(*w,bias,*means,*scales))):raise ValueError('ML_FIT_NONFINITE')
        self.snapshot=FrozenLogistic(names,means,scales,tuple(w),bias,cfg)
        return self

    def predict_one(self,row):
        if self.snapshot is None:raise ValueError('ML_NOT_FITTED')
        return self.snapshot.predict_one(row)

    def coefficients(self):
        if self.snapshot is None:raise ValueError('ML_NOT_FITTED')
        return tuple(zip(self.snapshot.feature_names,self.snapshot.weights))


class BalancedLogisticBaseline(LogisticBaseline):
    balanced=True


def walk_forward_splits(clocks, *, cutoffs, embargo_ms=0):
    """Use accepted single purge implementation; disjoint test membership."""
    if type(cutoffs) is not tuple or not 1<=len(cutoffs)<=16:raise ValueError('ML_FOLDS')
    if type(clocks) is not tuple or not 1<=len(clocks)<=1000 or any(type(r) is not ResearchSplitClock for r in clocks):raise ValueError('ML_FOLD_CLOCKS')
    if any(_ml_clock(a.decision_ms)>=_ml_clock(b.decision_ms) for a,b in zip(clocks,clocks[1:])):raise ValueError('ML_FOLD_ORDER')
    _ml_clock(embargo_ms)
    out=[];previous=-1;used=set()
    for cuts in cutoffs:
        if type(cuts) is not tuple or len(cuts)!=3 or any(type(c) is not int for c in cuts) or cuts[0]<=previous:raise ValueError('ML_FOLDS')
        fit,sel,ev=map(_ml_clock,cuts)
        if not fit<sel<ev or fit+embargo_ms>=sel or sel+embargo_ms>=ev:raise ValueError('ML_FOLD_SUPPORT')
        prefix=tuple(r for r in clocks if r.decision_ms<cuts[2])
        # Prefix indices must be original indices; reject unordered input.
        if prefix!=clocks[:len(prefix)]:raise ValueError('ML_FOLD_ORDER')
        s=purged_chronological_split(prefix,fit_cutoff_ms=cuts[0],selection_cutoff_ms=cuts[1],evaluation_cutoff_ms=cuts[2])
        if embargo_ms:
            for k, boundary in (('validation',cuts[0]),('test',cuts[1])):
                removed=tuple(i for i in s[k] if clocks[i].decision_ms<boundary+embargo_ms)
                s[k]=tuple(i for i in s[k] if i not in removed)
                s['purged']=tuple(sorted((*s['purged'],*removed)))
            s['structurally_eligible']=all(s[k] for k in ('train','validation','test'))
        # Zero-gap diagnostic still purges equality with selection cutoff.
        equal=tuple(i for i in s['test'] if clocks[i].decision_ms==cuts[1])
        s['test']=tuple(i for i in s['test'] if i not in equal)
        s['purged']=tuple(sorted((*s['purged'],*equal)))
        s['structurally_eligible']=all(s[k] for k in ('train','validation','test'))
        s['embargo_mode']='FORWARD_GAP' if embargo_ms else 'ZERO_GAP_UNQUALIFIED_DIAGNOSTIC'
        if not s['structurally_eligible'] or used.intersection(s['test']):raise ValueError('ML_FOLD_SUPPORT')
        used.update(s['test']);previous=cuts[0];out.append(s)
    return tuple(out)


def forward_gap_membership(clocks, *, cutoffs, embargo_ms, bar_width_ms):
    """Shared structural membership for calibration; no provenance attestation."""
    if _ml_clock(bar_width_ms)==0 or _ml_clock(embargo_ms)<bar_width_ms:raise ValueError('ML_EMBARGO_REQUIRED')
    return _freeze(walk_forward_splits(clocks,cutoffs=(cutoffs,),embargo_ms=embargo_ms)[0])


def train_walk_forward(dataset, *, cutoffs, learning_rate=.05, epochs=300, l2=1e-4, embargo_ms=0, search_configs=None, interaction_pairs=()):
    """Caller-declared diagnostic only; cannot claim reconstructed label basis."""
    return _train_walk_forward(dataset, cutoffs=cutoffs, learning_rate=learning_rate, epochs=epochs, l2=l2, embargo_ms=embargo_ms, search_configs=search_configs, interaction_pairs=interaction_pairs)


def _train_walk_forward(dataset, *, cutoffs, learning_rate=.05, epochs=300, l2=1e-4, embargo_ms=0, search_configs=None, rebuilt_basis=None, interaction_pairs=()):
    """Candidate selection by validation only; frozen train fit scored on test.

    Input tuple of (FeatureRow, LabelRow); clocks are caller declared. No
    automatic refit, execution, publication, admission or market attestation.
    """
    if type(dataset) is not tuple or not 1<=len(dataset)<=1000:raise ValueError('ML_DATASET')
    fs=[];ys=[];clocks=[];basis=set();horizons=set()
    for pair in dataset:
        if type(pair) is not tuple or len(pair)!=2:raise ValueError('ML_DATASET')
        f,y=pair
        if type(f) is not FeatureRow or type(y) is not LabelRow or f.decision_ms!=y.decision_ms:raise ValueError('ML_JOIN')
        if type(y.up) is not int or y.up not in (0,1) or y.up!=int(_ml_number(y.future_return)>0):raise ValueError('ML_LABEL')
        _ml_number(y.mfe);_ml_number(y.mae)
        if type(y.label_basis) is not str or y.label_basis not in ("CALLER_DECLARED_UNQUALIFIED","NEXT_FULL_BAR_OPEN_TO_CLOSE","CLOSE_CLOSE") or type(y.horizon_bars) is not int or not 1<=y.horizon_bars<=60:raise ValueError("ML_LABEL_BASIS")
        basis.add(y.label_basis);horizons.add(y.horizon_bars)
        fs.append(_freeze(dict(f.values)));ys.append(y.up)
        clocks.append(ResearchSplitClock(f.decision_ms,f.feature_available_hi_ms,f.feature_maturity_ms,y.label_end_ms,y.label_available_hi_ms,y.label_maturity_ms))
    if len(basis)!=1 or len(horizons)!=1:raise ValueError("ML_LABEL_BASIS")
    splits=walk_forward_splits(tuple(clocks),cutoffs=cutoffs,embargo_ms=embargo_ms);reports=[]
    configs=((learning_rate,epochs,l2),) if search_configs is None else search_configs
    if type(configs) is not tuple or not 1<=len(configs)<=4 or any(type(c) is not tuple or len(c)!=3 for c in configs):raise ValueError("ML_SEARCH_CONFIG")
    if sum(c[1] for c in configs if type(c[1]) is int)>2000:raise ValueError("ML_SEARCH_BUDGET")
    for cuts,s in zip(cutoffs,splits):
        tr,va,te=(s[k] for k in ('train','validation','test'))
        candidates=[]
        for lr,ep,pen in configs:
            for name,factory in (('logistic',LogisticBaseline),('balanced_logistic',BalancedLogisticBaseline)):
                model=factory(learning_rate=lr,epochs=ep,l2=pen,interaction_pairs=interaction_pairs).fit([fs[i] for i in tr],[ys[i] for i in tr]).snapshot
                loss=mean((model.predict_one(fs[i]).probability_up-ys[i])**2 for i in va)
                candidates.append((loss,name,model))
        loss,name,model=min(candidates,key=lambda x:(x[0],x[1]))
        # All selection state detached before any test label is evaluated.
        import json, hashlib
        from dataclasses import asdict
        selected_inputs=[dict(clock=asdict(clocks[i]),features=dict(fs[i]),label=asdict(dataset[i][1])) for i in (*tr,*va)]
        input_digest=hashlib.sha256(json.dumps(selected_inputs,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
        selected=_freeze(dict(name=name,input_digest=input_digest,label_basis=rebuilt_basis or "CALLER_DECLARED_UNQUALIFIED",declared_label_basis=next(iter(basis)),label_provenance="REBUILT_FROM_DECLARED_BARS" if rebuilt_basis else "CALLER_DECLARED_UNQUALIFIED",horizon_bars=next(iter(horizons)),validation_brier=loss,fit_cutoff_ms=cuts[0],selection_cutoff_ms=cuts[1],embargo_ms=embargo_ms,embargo_mode=s['embargo_mode'],diagnostic_mode="DECLARED_BAR_REVIEW" if rebuilt_basis else "CALLER_DECLARED_UNQUALIFIED",train_indices=tr,validation_indices=va,train_clocks=tuple(clocks[i] for i in tr),validation_clocks=tuple(clocks[i] for i in va),configuration=dict(model.configuration),feature_names=model.feature_names,means=model.means,scales=model.scales,weights=model.weights,bias=model.bias))
        probs=tuple(model.predict_one(fs[i]).probability_up for i in te)
        base_rate=mean(ys[i] for i in tr)
        reports.append(_freeze(dict(selection=selected,model=model,split_clocks=tuple(clocks),split_cutoffs=cuts,purged_indices=s["purged"],test_indices=te,test_probabilities=probs,test_brier=mean((p-ys[i])**2 for p,i in zip(probs,te)),test_residuals=tuple(ys[i]-p for p,i in zip(probs,te)),train_base_rate=base_rate,test_naive_brier=mean((base_rate-ys[i])**2 for i in te),qualified=False,execution_authority=False,trading_authorized=False)))
    return tuple(reports)


def classify_regime(rows, *, cutoff_ms):
    """Legacy six-class ML regime on a bounded, already admitted causal prefix.

    Each row is (event_end_ms, availability_hi_ms, maturity_ms, return, range).
    No acquisition, completeness attestation, execution, or training authority.
    Caller must bind one contiguous roster/revision under the existing Grid gate.
    Missing, future, unordered or invalid inputs refuse rather than impute.
    """
    from math import isfinite, sqrt
    def clock(v):
        return type(v) is int and 0 <= v <= 2**53-1
    if not clock(cutoff_ms) or type(rows) is not tuple or len(rows)>1000:
        raise ValueError('REGIME_DOMAIN')
    if not rows:
        return 'UNKNOWN'
    previous=-1
    returns=[];ranges=[]
    for row in rows:
        if type(row) is not tuple or len(row)!=5:
            raise ValueError('REGIME_ROW')
        e,a,m,r,g=row
        if not all(map(clock,(e,a,m))) or not previous<e<=min(a,m) or max(a,m)>=cutoff_ms:
            raise ValueError('REGIME_CLOCK')
        if any(type(x) not in (int,float) or abs(x)>1e100 or not isfinite(x) or (type(x) is int and int(float(x))!=x) for x in (r,g)) or g<0:
            raise ValueError('REGIME_VALUE')
        returns.append(float(r));ranges.append(float(g));previous=e
    window=returns[-20:];span=ranges[-20:]
    recent=abs(window[-1]);baseline=sum(map(abs,window))/len(window) or 1e-12
    range_now=span[-1];range_base=sum(span)/len(span) or 1e-12
    if recent>3*baseline or range_now>2.5*range_base:return 'EXTREME'
    mean=sum(window)/len(window)
    rv=sqrt(sum((x-mean)**2 for x in window)/len(window)) if len(window)>=2 else 0.0
    if rv and recent>1.5*baseline:return 'EXPANSION'
    if recent<0.5*baseline and range_now<0.7*range_base:return 'COMPRESSION'
    if len(returns)>=4 and all(x>0 for x in returns[-3:]):return 'TREND_UP'
    if len(returns)>=4 and all(x<0 for x in returns[-3:]):return 'TREND_DOWN'
    return 'RANGE'

# CLOSE03: typed, causal strategy observations; diagnostic only.
@dataclass(frozen=True)
class StrategyObservation:
    decision_ms:int
    strategy_id:str
    event_end_ms:int
    available_hi_ms:int
    maturity_ms:int
    direction:int
    confidence:float
    expected_r:float


def attach_strategy_features(rows, observations, *, strategy_ids):
    if type(rows) is not tuple or type(observations) is not tuple or len(rows)>1000 or len(observations)>16000:
        raise ValueError('META_SUPPORT')
    if type(strategy_ids) is not tuple or not 1<=len(strategy_ids)<=16 or any(type(k) is not str or not k or len(k)>64 or not k.isascii() or not k.replace('_','').isalnum() for k in strategy_ids) or len(set(strategy_ids))!=len(strategy_ids):
        raise ValueError('META_IDS')
    ids=set(strategy_ids); index={}; decisions=set()
    for f in rows:
        if type(f) is not FeatureRow or f.decision_ms in decisions or not max(_ml_clock(f.feature_available_hi_ms),_ml_clock(f.feature_maturity_ms))<_ml_clock(f.decision_ms):raise ValueError('META_CLOCK')
        decisions.add(f.decision_ms)
    for o in observations:
        if type(o) is not StrategyObservation or o.strategy_id not in ids or o.decision_ms not in decisions:raise ValueError('META_OBSERVATION')
        d,e,a,m=map(_ml_clock,(o.decision_ms,o.event_end_ms,o.available_hi_ms,o.maturity_ms))
        if not e<=min(a,m) or max(a,m)>=d:raise ValueError('META_CLOCK')
        if type(o.direction) is not int or o.direction not in (-1,0,1) or not 0<=_ml_number(o.confidence)<=1:raise ValueError('META_VALUE')
        _ml_number(o.expected_r);key=(d,o.strategy_id)
        if key in index:raise ValueError('META_DUPLICATE')
        index[key]=o
    out=[]
    for f in rows:
        values=dict(f.values); a=f.feature_available_hi_ms;m=f.feature_maturity_ms
        for k in strategy_ids:
            o=index.get((f.decision_ms,k))
            if o is None:raise ValueError('META_MISSING')
            for field in ('direction','confidence','expected_r'):
                name='strategy_'+k+'_'+field
                if name in values:raise ValueError('META_COLLISION')
                values[name]=_ml_number(getattr(o,field))
            a=max(a,o.available_hi_ms);m=max(m,o.maturity_ms)
        out.append(FeatureRow(f.decision_ms,a,m,_freeze(values),f.regime))
    return tuple(out)


class StrategyMetaModel:
    """Only reuse frozen walk-forward selection; no unconstrained fit API."""
    def fit_walk_forward(self,dataset,**kwargs):
        return train_walk_forward(dataset,**kwargs)

    @staticmethod
    def important_interactions(report,row, *, limit=10):
        return important_interactions(report,row,limit=limit)

    @staticmethod
    def predict(report,row):
        from types import MappingProxyType
        if type(report) is not MappingProxyType or type(row) is not FeatureRow:raise ValueError('META_MODEL')
        snapshot=report["model"]; selection=report["selection"]
        if type(snapshot) is not FrozenLogistic or any(selection[k]!=getattr(snapshot,k) for k in ("feature_names","means","scales","weights","bias","configuration")):raise ValueError("META_MODEL")
        if max(_ml_clock(row.feature_available_hi_ms),_ml_clock(row.feature_maturity_ms),_ml_clock(selection["selection_cutoff_ms"]))>=_ml_clock(row.decision_ms):raise ValueError('META_CLOCK')
        return snapshot.predict_one(row.values)


@dataclass(frozen=True)
class FeatureStability:
    name:str
    windows:int
    positive:int
    negative:int
    mean_importance:float
    stable:bool


def feature_stability(models, *, min_windows=3,min_direction_share=.75):
    """Diagnostic coefficient consistency; not independent sample evidence."""
    if type(models) is not tuple or not 1<=len(models)<=16 or any(type(m) is not FrozenLogistic for m in models):raise ValueError('STABILITY_MODELS')
    if type(min_windows) is not int or not 1<=min_windows<=16 or not .5<=_ml_number(min_direction_share)<=1:raise ValueError('STABILITY_CONFIG')
    names=models[0].feature_names
    if any(m.feature_names!=names or len(m.weights)!=len(names) for m in models):raise ValueError('STABILITY_SCHEMA')
    out=[]
    for j,k in enumerate(names):
        vs=tuple(_ml_number(m.weights[j]) for m in models);p=sum(v>0 for v in vs);n=sum(v<0 for v in vs)
        out.append(FeatureStability(k,len(vs),p,n,mean(map(abs,vs)),len(vs)>=min_windows and max(p,n)/len(vs)>=min_direction_share))
    return tuple(sorted(out,key=lambda x:(not x.stable,-x.mean_importance,x.name)))

# CLOSE04 experimental internal route. Not an authenticated Grid roster.
class ResearchMLPipeline:
    """Single causal feature/label builder and bounded validation-only search."""
    def run(self, bars, decisions, *, horizon_bars, lookback, cutoffs,
            embargo_ms, configs=((.05, 300, .0001),), label_claims=None, interaction_pairs=(),
            label_basis="NEXT_FULL_BAR_OPEN_TO_CLOSE"):
        return controlled_search(bars, decisions, horizon_bars=horizon_bars,
            lookback=lookback,cutoffs=cutoffs,embargo_ms=embargo_ms,configs=configs,
            label_claims=label_claims,label_basis=label_basis,interaction_pairs=interaction_pairs)

    @staticmethod
    def forecast(report,row):
        """Probability forecast only; no price or trading authorization."""
        prediction=StrategyMetaModel.predict(report,row)
        return _freeze(dict(probability_up=prediction.probability_up,score=prediction.score,
            label_basis=report['selection']['label_basis'],horizon_bars=report['selection']['horizon_bars'],
            qualified=False,execution_authority=False,trading_authorized=False))


def controlled_search(bars, decisions, *, horizon_bars, lookback, cutoffs,
                      embargo_ms, configs, label_basis="NEXT_FULL_BAR_OPEN_TO_CLOSE",
                      label_claims=None, interaction_pairs=()):
    """Single-series REVIEW search; caller labels never enter fit directly."""
    bs=_bars_checked(bars)
    width=bs[0].end_ms-bs[0].start_ms
    if _ml_clock(embargo_ms)<width:raise ValueError('ML_EMBARGO_REQUIRED')
    if type(cutoffs) is not tuple or not 1<=len(cutoffs)<=16 or any(type(c) is not tuple or len(c)!=3 for c in cutoffs):raise ValueError('ML_FOLDS')
    for fit,sel,ev in cutoffs:
        fit,sel,ev=map(_ml_clock,(fit,sel,ev))
        if not fit+embargo_ms<sel or not sel+embargo_ms<ev:raise ValueError('ML_FOLD_SUPPORT')
    labels=build_labels(bs,decisions,horizon_bars=horizon_bars,evaluation_cutoff_ms=max(c[2] for c in cutoffs),label_basis=label_basis)
    if label_claims is not None and (type(label_claims) is not tuple or label_claims!=labels):raise ValueError('ML_LABEL_BIND')
    features=build_feature_rows(bs,decisions,lookback=lookback)
    idx={y.decision_ms:y for y in labels}
    dataset=tuple((f,idx[f.decision_ms]) for f in features if f.decision_ms in idx)
    return _train_walk_forward(dataset,cutoffs=cutoffs,embargo_ms=embargo_ms,search_configs=configs,rebuilt_basis=label_basis,interaction_pairs=interaction_pairs)


def fold_feature_stability(reports, *, min_windows=3,min_direction_share=.75):
    """One observation per distinct frozen selection window; no test metrics."""
    from types import MappingProxyType
    if type(reports) is not tuple or not 1<=len(reports)<=16:raise ValueError('STABILITY_MODELS')
    models=[];previous=-1;seen=set()
    for report in reports:
        if type(report) is not MappingProxyType:raise ValueError('STABILITY_REPORT')
        model=report['model'];selection=report['selection']
        if type(model) is not FrozenLogistic or any(selection[k]!=getattr(model,k) for k in ('feature_names','means','scales','weights','bias','configuration')):raise ValueError('STABILITY_REPORT')
        clock=_ml_clock(selection['selection_cutoff_ms']);digest=selection['input_digest']
        if clock<=previous or digest in seen:raise ValueError('STABILITY_DUPLICATE')
        previous=clock;seen.add(digest);models.append(model)
    return feature_stability(tuple(models),min_windows=min_windows,min_direction_share=min_direction_share)

# CLOSE06 REVIEW-only functionality. No source authentication or persistence.
def important_interactions(report, row, *, limit=10):
    """Rank frozen logit terms, including actual learned product terms when enabled."""
    StrategyMetaModel.predict(report,row)
    if type(limit) is not int or not 1<=limit<=64:raise ValueError('ML_INTERACTION_LIMIT')
    model=report['model']
    design=_interaction_design(row.values,model.configuration.get("interaction_pairs",()))
    terms=tuple((name,_ml_number(w*(_ml_number(design[name])-mu)/scale))
                for name,w,mu,scale in zip(model.feature_names,model.weights,model.means,model.scales))
    # Explicitly additive model: never invent a nonzero interaction coefficient.
    return _freeze(dict(contributions=tuple(sorted(terms,key=lambda x:(-abs(x[1]),x[0]))[:limit]),
        pair_interactions=tuple(sorted((t for t in terms if t[0].startswith('@pair:')),key=lambda t:(-abs(t[1]),t[0]))[:limit]), interaction_model='LEARNED_PAIR_PRODUCT_LOGIT' if model.configuration.get('interaction_pairs') else 'ADDITIVE_LOGIT_NO_PAIR_TERMS',qualified=False))


def market_features(bars, decisions, *, lookback=20):
    """Single causal OHLCV builder; declared-only, missing flow not inferred."""
    return build_feature_rows(bars,decisions,lookback=lookback)


def grouped_controlled_search(series, **kwargs):
    """Independent per-symbol fits; simultaneous clocks across symbols permitted.

    No pooled training, imputation, cross-symbol feature join or roster attestation.
    """
    if type(series) is not tuple or not 1<=len(series)<=8:raise ValueError('ML_SERIES')
    out={}
    for item in series:
        if type(item) is not tuple or len(item)!=3:raise ValueError('ML_SERIES')
        symbol,bars,decisions=item
        if type(symbol) is not str or not symbol or len(symbol)>64 or symbol in out:raise ValueError('ML_SYMBOL')
        out[symbol]=controlled_search(bars,decisions,**kwargs)
    return _freeze(dict(group_policy='INDEPENDENT_SYMBOL_MODELS',reports=out,qualified=False,execution_authority=False))


def forecasting(report, rows):
    """Frozen probability batch, no refit; strictly increasing decision clocks."""
    if type(rows) is not tuple or not 1<=len(rows)<=1000 or any(type(r) is not FeatureRow for r in rows):raise ValueError('ML_FORECAST_ROWS')
    if any(a.decision_ms>=b.decision_ms for a,b in zip(rows,rows[1:])):raise ValueError('ML_FORECAST_ORDER')
    return tuple(ResearchMLPipeline.forecast(report,r) for r in rows)


def _research_json(value):
    import json
    from dataclasses import fields,is_dataclass
    from collections.abc import Mapping
    def plain(v):
        if is_dataclass(v):return {f.name:plain(getattr(v,f.name)) for f in fields(v)}
        if isinstance(v,Mapping):return {k:plain(x) for k,x in v.items()}
        if isinstance(v,(tuple,list)):return [plain(x) for x in v]
        if v is None or type(v) in (str,int,float,bool):return v
        raise ValueError('ML_ARTIFACT_TYPE')
    return json.dumps(plain(value),sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')


def run_research_experiment(bars,decisions,*,source,symbol,revision,**kwargs):
    """Immutable declared experiment + actual data content digest; no authority."""
    import hashlib
    for v in (source,symbol,revision):
        if type(v) is not str or not v or len(v)>256:raise ValueError('ML_EXPERIMENT_ID')
    bs=_bars_checked(bars)
    reports=controlled_search(bs,decisions,**kwargs)
    declaration=dict(source=source,symbol=symbol,revision=revision,cadence_ms=bs[0].end_ms-bs[0].start_ms,
        bars_sha256=hashlib.sha256(_research_json(bs)).hexdigest(),decisions_sha256=hashlib.sha256(_research_json(decisions)).hexdigest(),
        parameters=kwargs,roster_status='NOT_ATTESTED',group_policy='SINGLE_SYMBOL')
    digest=hashlib.sha256(_research_json(declaration)).hexdigest()
    return _freeze(dict(experiment_id=digest,declaration=declaration,reports=reports,reports_sha256=hashlib.sha256(_research_json(reports)).hexdigest(),qualified=False,execution_authority=False,persisted=False))


def research_artifact(experiment):
    """Content-addressed diagnostic bytes; not an authenticated admission record."""
    import hashlib
    payload=_research_json(experiment)
    _inspect_experiment_payload(payload)
    if len(payload)>2**24:raise ValueError('ML_ARTIFACT_SIZE')
    return _freeze(dict(payload=payload,sha256=hashlib.sha256(payload).hexdigest(),schema='ML_REVIEW_EXPERIMENT_V1',persisted=False,qualified=False))


def inspect_research_artifact(artifact):
    """Validate byte identity and experiment declaration; not authentication."""
    import hashlib,json
    from collections.abc import Mapping
    if not isinstance(artifact,Mapping) or artifact.get('schema')!='ML_REVIEW_EXPERIMENT_V1':raise ValueError('ML_ARTIFACT_SCHEMA')
    payload=artifact.get('payload')
    if type(payload) is not bytes or len(payload)>2**24 or hashlib.sha256(payload).hexdigest()!=artifact.get('sha256'):raise ValueError('ML_ARTIFACT_DIGEST')
    obj=_inspect_experiment_payload(payload)
    return _freeze(dict(experiment_id=obj['experiment_id'],sha256=artifact['sha256'],integrity='CONTENT_MATCH_NOT_ATTESTED',qualified=False,persisted=False,execution_authority=False))


def _inspect_experiment_payload(payload):
    import hashlib,json
    if type(payload) is not bytes or len(payload)>2**24:raise ValueError('ML_ARTIFACT_SIZE')
    try:
        obj=json.loads(payload)
        if _research_json(obj)!=payload or not isinstance(obj,dict):raise ValueError('ML_ARTIFACT_CANONICAL')
        if hashlib.sha256(_research_json(obj['declaration'])).hexdigest()!=obj['experiment_id']:raise ValueError('ML_EXPERIMENT_DIGEST')
        if hashlib.sha256(_research_json(obj['reports'])).hexdigest()!=obj['reports_sha256']:raise ValueError('ML_REPORT_DIGEST')
        if obj['qualified'] is not False or obj['execution_authority'] is not False or obj['persisted'] is not False:raise ValueError('ML_ARTIFACT_AUTHORITY')
        if obj['declaration']['roster_status']!='NOT_ATTESTED' or not isinstance(obj['reports'],list) or not 1<=len(obj['reports'])<=16:raise ValueError('ML_ARTIFACT_SCHEMA')
        for r in obj['reports']:
            if any(r[k] is not False for k in ('qualified','execution_authority','trading_authorized')):raise ValueError('ML_ARTIFACT_AUTHORITY')
            sel=r['selection'];model=r['model']
            if any(sel[k]!=model[k] for k in ('feature_names','means','scales','weights','bias','configuration')):raise ValueError('ML_ARTIFACT_MODEL')
            if sel['label_provenance']!='REBUILT_FROM_DECLARED_BARS' or sel['label_basis'] not in ('NEXT_FULL_BAR_OPEN_TO_CLOSE','CLOSE_CLOSE'):raise ValueError('ML_ARTIFACT_BASIS')
            s=forward_gap_membership(tuple(ResearchSplitClock(**x) for x in r['split_clocks']),cutoffs=tuple(r['split_cutoffs']),embargo_ms=sel['embargo_ms'],bar_width_ms=obj['declaration']['cadence_ms'])
            if any(tuple(r[k])!=s[v] for k,v in (('test_indices','test'),('purged_indices','purged'))) or any(tuple(sel[k])!=s[v] for k,v in (('train_indices','train'),('validation_indices','validation'))):raise ValueError('ML_ARTIFACT_MEMBERSHIP')
    except (KeyError,TypeError,UnicodeError,ValueError) as e:raise ValueError('ML_ARTIFACT_INVALID') from e
    return obj
