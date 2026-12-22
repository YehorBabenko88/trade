"""REVIEW evidence only. Candidate adaptations, not an installed SDK, ledger or authority.
Amounts are already normalized; production must use existing T08/T/F ABI and V26 admission.
Fraction is used here for exact review arithmetic; not a new public DTO or financial kernel.
"""
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from random import Random
from itertools import islice
import re

CAP=20000

def bounded(rows):
    # Diagnostic bound only; not protected admission or prepaid V26 sentinel.
    if hasattr(rows,'__len__') and len(rows)>CAP: raise ValueError('cap')
    out=list(islice(iter(rows),CAP+1))
    if len(out)>CAP: raise ValueError('cap')
    return out

def exact(x):
    if type(x) not in (str,int,Decimal): raise ValueError('exact decimal required')
    if type(x) is str and len(x)>64: raise ValueError('decimal length')
    try: d=Decimal(x)
    except InvalidOperation as exc: raise ValueError('decimal') from exc
    if not d.is_finite() or len(d.as_tuple().digits)>38 or not -18<=d.as_tuple().exponent<=18: raise ValueError('domain')
    f=Fraction(d)
    if abs(f)>10**15: raise ValueError('domain')
    return f

def integer(x):
    if type(x) is not int or not 0<=x<=2**53-1: raise ValueError('integer time')
    return x

def identity(x):
    if type(x) is not str or not x or len(x)>128: raise ValueError('identity')
    return x

def components(row,currency):
    if identity(row['currency'])!=identity(currency): raise ValueError('currency')
    gross,fees,funding,slip=(exact(row[k]) for k in ('gross','fees','funding','slippage'))
    if fees<0: raise ValueError('fees')
    # Proposal: reference gross excludes slippage; fill gross already includes it.
    # Names are review-local, not an approved public ABI.
    basis=row['gross_basis']
    if basis=='REFERENCE': reference,fill=gross,gross-slip
    elif basis=='FILL': reference,fill=gross+slip,gross
    else: raise ValueError('gross basis')
    return reference,fill,fees,funding,slip,fill-fees-funding

def net(row,currency): return components(row,currency)[-1]

def reconcile_funding(observed,expected,*,instrument,currency,entry_ms,exit_ms,evaluation_ms,schedule_available_ms):
    """Arithmetic/clock fixture check only. Expected roster must come from Grid authority.
    Matching lists do not authenticate either roster or prove historical completeness.
    Positive amount is debit. Never infer a missing schedule or missing amount as zero.
    """
    if observed is None or expected is None: raise ValueError('schedule unavailable')
    entry,exit,evaluation,schedule=map(integer,(entry_ms,exit_ms,evaluation_ms,schedule_available_ms))
    if not entry<exit<=evaluation or not schedule<evaluation: raise ValueError('clock')
    def snapshot(rows):
        seen=set(); out={}
        for r in bounded(rows):
            key=tuple(identity(r[k]) for k in ('source','event_id'))
            revision=identity(r['revision']); raw=r['raw_sha256']
            if type(raw) is not str or re.fullmatch(r'[0-9a-f]{64}',raw) is None: raise ValueError('raw identity')
            t=integer(r['settlement_ms']); avail=integer(r['available_ms'])
            if key in seen or r['instrument']!=instrument or r['currency']!=currency or r['amount_unit']!=currency or not t<=avail<=schedule: raise ValueError('funding identity/clock')
            seen.add(key); out[key]=(t,avail,exact(r['amount']),revision,raw)
        return out
    a,b=snapshot(observed),snapshot(expected)
    if a!=b: raise ValueError('roster mismatch')
    return {'amount':sum((v[2] for v in a.values() if entry<v[0]<exit),Fraction(0)), 'coverage':'NOT_ATTESTED'}

def check_trade_funding(row,observed,expected,*,evaluation_ms,schedule_available_ms):
    receipt=reconcile_funding(observed,expected,instrument=row['symbol'],currency=row['currency'],entry_ms=row['entry_ms'],exit_ms=row['exit_ms'],evaluation_ms=evaluation_ms,schedule_available_ms=schedule_available_ms)
    if exact(row['funding'])!=receipt['amount']: raise ValueError('trade funding total mismatch')
    return {'net':net(row,row['currency']),'coverage':receipt['coverage']}

def mean(xs): return sum(xs,Fraction(0))/len(xs) if xs else None

def statistics(rows,currency):
    rows=bounded(rows); ns=[]; hold=[]; metrics={k:[] for k in ('mae','mfe','r_multiple')}; equity=peak=dd=Fraction(0); streak=longest=0; totals=[Fraction(0)]*5; last=None
    # Input must be in authenticated realized-event order (tie policy owned upstream).
    for r in rows:
        ref,fill,fee,funding,slip,n=components(r,currency); ns.append(n)
        totals=[a+b for a,b in zip(totals,(ref,fill,fee,funding,slip))]
        e=integer(r['entry_ms']); x=integer(r['exit_ms']); seq=integer(r['exit_sequence']); key=(x,seq)
        if x<e or last is not None and key<=last: raise ValueError('holding/order')
        last=key; hold.append(Fraction(x-e)); equity+=n; peak=max(peak,equity); dd=max(dd,peak-equity)
        streak=streak+1 if n<0 else 0; longest=max(longest,streak)
        for k in metrics:
            if r.get(k) is not None:
                if r.get(k+'_unit')!=('ratio' if k=='r_multiple' else currency): raise ValueError('metric unit')
                metrics[k].append(exact(r[k]))
    wins=[n for n in ns if n>0]; losses=[n for n in ns if n<0]
    return dict(coverage='NOT_ATTESTED',trades=len(ns), wins=len(wins), losses=len(losses), win_rate=Fraction(len(wins),len(ns)) if ns else None, reference_gross=totals[0],gross_pnl=totals[1],fees=totals[2],funding=totals[3],slippage=totals[4],net_pnl=sum(ns,Fraction(0)), expectancy=mean(ns), profit_factor=sum(wins)/-sum(losses) if losses else None, profit_factor_status='FINITE' if losses else ('UNBOUNDED' if wins else 'UNDEFINED'), max_drawdown=dd, max_consecutive_losses=longest, avg_holding_ms=mean(hold), **{'avg_'+k:mean(v) for k,v in metrics.items()}, **{k+'_count':len(v) for k,v in metrics.items()})

def portfolio(rows,currency,initial):
    """Review-only shared-capital evaluation, not a second PaperEngine ledger.
    Order is provided by explicit global event sequence, never symbol/time alone.
    """
    capital=exact(initial)
    if capital<0: raise ValueError('capital')
    events=[]; seen=set(); event_keys=set(); accepted=set(); rejected=set(); active={}; reserved=Fraction(0); equity=[]
    for r in bounded(rows):
        i=identity(r['id']); e=integer(r['entry_ms']); x=integer(r['exit_ms']); cost=exact(r['reserve']); n=net(r,currency)
        ek=(e,integer(r['entry_sequence'])); xk=(x,integer(r['exit_sequence']))
        if i in seen or ek>=xk or cost<=0 or ek in event_keys or xk in event_keys: raise ValueError('trade identity/time/reserve')
        seen.add(i); event_keys.update((ek,xk)); key=(identity(r['symbol']),identity(r['strategy_id'])); events.extend([(ek,1,i,key,cost,n),(xk,0,i,key,cost,n)])
    for t,kind,i,key,cost,n in sorted(events):
        if kind==0:
            if i in accepted: capital+=n; reserved-=cost; del active[key]; equity.append((t,capital))
        elif key in active or cost>capital-reserved: rejected.add(i)
        else: accepted.add(i); active[key]=i; reserved+=cost
    return {'capital':capital,'accepted':tuple(sorted(accepted)),'rejected':tuple(sorted(rejected)),'equity':tuple(equity),'coverage':'NOT_ATTESTED'}

def bootstrap(values,iterations=1000,seed=0,confidence='0.95'):
    xs=[exact(x) for x in bounded(values)]; c=exact(confidence)
    if not xs or not 0<c<1 or type(iterations) is not int or not 1<=iterations<=10000 or len(xs)*iterations>1000000 or type(seed) is not int or not 0<=seed<=2**53-1: raise ValueError('bootstrap bounds')
    rng=Random(seed); means=sorted(mean([rng.choice(xs) for _ in xs]) for _ in range(iterations))
    def q(p):
        pos=(len(means)-1)*p; lo=pos.numerator//pos.denominator; f=pos-lo
        return means[lo]*(1-f)+means[min(lo+1,len(means)-1)]*f
    a=(1-c)/2
    return q(a),mean(xs),q(1-a)

def walk_forward_windows(start,end,folds,embargo_ms):
    """Window planner only; existing J fitter owns selection and execution."""
    start,end,folds,embargo_ms=map(integer,(start,end,folds,embargo_ms))
    if not 1<=folds<=CAP or end<=start or (end-start)//(folds+1)<=embargo_ms: raise ValueError('window')
    width=(end-start)//(folds+1)
    return tuple((start,start+(i+1)*width,start+(i+1)*width+embargo_ms,end if i==folds-1 else start+(i+2)*width) for i in range(folds))

def split_fold(rows,window):
    """Accept only labels available strictly before train cutoff; purge overlap.
    Test data must be evaluated by the existing fitter, never used for selection.
    """
    start,cut,test_start,end=window
    if not 0<=start<cut<=test_start<end: raise ValueError('window')
    train=[]; test=[]
    for r in bounded(rows):
        decision,label,avail=map(integer,(r['decision_ms'],r['label_end_ms'],r['label_available_ms']))
        if not decision<=label<=avail: raise ValueError('label clock')
        if start<=decision<cut and avail<cut: train.append(r)
        elif test_start<=decision<end and avail<end: test.append(r)
    return tuple(train),tuple(test)


def evaluate_entry_windows(rows,windows,*,fit,evaluate):
    """Handoff seam to existing J fit and T/F evaluation functions; no own engine.
    Callbacks must be owner-approved, pure, isolated; this fixture does not attest that.
    Missing windows remain explicit and cannot support promotion.
    """
    rows=bounded(rows); out=[]
    for w in bounded(windows):
        train,test=split_fold(rows,w)
        if not train or not test:
            out.append({'window':w,'status':'UNAVAILABLE','result':None}); continue
        model=fit(train)
        out.append({'window':w,'status':'REVIEW_ONLY','result':evaluate(model,test)})
    return tuple(out)

def bootstrap_screen(verdict,values):
    """Preserve donor downgrade only; never grant a new KEEP or trading authority."""
    xs=bounded(values)
    if not xs: return 'NEEDS_MORE_DATA' if verdict=='KEEP' else verdict
    lower,_,_=bootstrap(xs,iterations=500,seed=17)
    return 'NEEDS_MORE_DATA' if verdict=='KEEP' and lower<=0 else verdict
