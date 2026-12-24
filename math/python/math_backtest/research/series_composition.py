"""Bounded causal compositions of price-series methods, never trading authority.

Methods form an explicit DAG. Models are selected on validation only; the final
test is disjoint and embargoed. Repeated rolling experiments are exploratory,
not independent replication. Adding a method requires a reviewed catalog entry.

Every catalog method is also a typed, qualified entry ``composition.<key>`` of
``math_research_methods``; a method the qualification gate refuses cannot run.
Optional ``parameters.chains`` add registry chains (typed, causal, qualified)
as further candidate features, and ``parameters.mapping`` selects the
feature -> forecast mapping (``linear`` by default; ``rank_threshold``,
``logistic`` and ``isotonic`` are fitted on the training part only).
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import math
import statistics as stats
from ..market_store import load_market_history
from .scientific_geometry import geometric_invariants
from .scientific_surfaces import fit_polynomial_surface,surface_basis
from history_statistics import block_observation_bootstrap

SCHEMA='math.series.composition.v1'
STEPS={'1m':60000,'3m':180000,'5m':300000,'15m':900000,'1h':3600000}
MAX_BARS=10080

def _digest(value):
    return sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

def _corr(a,b):
    if len(a)<3:return 0.0
    x=stats.fmean(a);y=stats.fmean(b)
    den=math.sqrt(sum((v-x)**2 for v in a)*sum((v-y)**2 for v in b))
    return sum((u-x)*(v-y) for u,v in zip(a,b))/den if den else 0.0

def _surface_residual(returns):
    # Fit the surface only to earlier delay-vectors, then score the current
    # vector. The next price is never part of either fit or current residual.
    points=list(zip(returns,returns[1:],returns[2:]))
    model=fit_polynomial_surface(points[:-1],degree=2)
    if model is None:return None
    x,y,z=points[-1]
    prediction=sum(a*b for a,b in zip(surface_basis(x,y,2),model['coefficients']))
    return (z-prediction-model['residual_mean'])/max(model['residual_sd'],1e-9)

@dataclass(frozen=True)
class Method:
    parents:tuple
    family:str
    evaluate:object

METHODS={
 'momentum':Method(('returns',),'statistics',lambda p:stats.fmean(p['returns'])),
 'volatility':Method(('returns',),'statistics',lambda p:stats.pstdev(p['returns'])),
 'lag1':Method(('returns',),'time_series',lambda p:_corr(p['returns'][:-1],p['returns'][1:])),
 'cycle':Method(('returns',),'time_series',lambda p:_corr(p['returns'][:-4],p['returns'][4:])),
 'shape':Method(('returns',),'geometry',lambda p:geometric_invariants(list(zip(p['returns'],p['returns'][1:],p['returns'][2:])))),
 'turn':Method(('shape',),'geometry',lambda p:p['shape']['mean_turn_cos']),
 'tortuosity':Method(('shape',),'geometry',lambda p:p['shape']['tortuosity']),
 'quadratic_surface_z':Method(('returns',),'algebraic_geometry',lambda p:_surface_residual(p['returns'])),
 'surface_cycle':Method(('quadratic_surface_z','cycle'),'algebraic_geometry_time_series',lambda p:p['quadratic_surface_z']*p['cycle']),
 'peer_mean':Method(('peer_returns',),'cross_series',lambda p:stats.fmean(p['peer_returns'])),
 'peer_correlation':Method(('returns','peer_returns'),'cross_series',lambda p:_corr(p['returns'],p['peer_returns'])),
 'trend_shape':Method(('momentum','tortuosity'),'statistics_geometry',lambda p:p['momentum']/(1+p['tortuosity'])),
 'curvature_cycle':Method(('turn','cycle'),'geometry_time_series',lambda p:p['turn']*p['cycle']),
 'volatility_lag':Method(('volatility','lag1'),'statistics_time_series',lambda p:p['volatility']*p['lag1']),
 'coupled_trend':Method(('momentum','peer_mean','peer_correlation'),'cross_series_statistics',
                         lambda p:(p['momentum']+p['peer_mean'])*p['peer_correlation']),
 'geometry_cross':Method(('turn','peer_correlation'),'cross_series_geometry',lambda p:p['turn']*p['peer_correlation']),
}
DEFAULT_METHODS=('momentum','lag1','cycle','turn','trend_shape','curvature_cycle','volatility_lag','coupled_trend','geometry_cross','quadratic_surface_z','surface_cycle')

def _order(methods):
    out=[];visiting=set();done={'returns','peer_returns'}
    def visit(key):
        if key in done:return
        if key in visiting or key not in METHODS:raise ValueError('INVALID_METHOD_GRAPH')
        visiting.add(key)
        for parent in METHODS[key].parents:visit(parent)
        visiting.remove(key);done.add(key);out.append(key)
    for key in methods:visit(key)
    return out

def _features(returns,peer,order):
    values={'returns':returns,'peer_returns':peer}
    for key in order:
        method=METHODS[key]
        values[key]=None if any(values[p] is None for p in method.parents) else method.evaluate(values)
        if isinstance(values[key],float) and not math.isfinite(values[key]):raise ValueError('NONFINITE_COMPOSITION')
    return values

# The registry's composition.* entries evaluate through this alias, so that
# instrumentation of _features only counts composition example rows.
_feature_values=_features

def _graph(order,source,context,plans=()):
    nodes=[];ids={};depth={}
    for key in ('returns','peer_returns',*order):
        parents=METHODS[key].parents if key in METHODS else ()
        family=METHODS[key].family if key in METHODS else 'source'
        node={'method':key,'inputs':[ids[p] for p in parents],'family':family,
              'depth':1+max((depth[p] for p in parents),default=-1),'source_sha256':source,'context':context}
        ids[key]=_digest(node);depth[key]=node['depth'];nodes.append({'id':ids[key],**node})
    by_id={ids[k]:depth[k] for k in ids}
    for key,plan,digests in plans:
        previous=None
        for k,step in enumerate(plan.steps):
            inputs=[previous if s is None else ids['peer_returns' if s=='MultiSeries' else 'returns'] for s in step.sources]
            node={'method':step.method,'inputs':inputs,'family':_registry().get(step.method).family,
                  'depth':1+max(by_id[i] for i in inputs),'params':step.params,
                  'qualification_digest':digests[step.method],'chain':key,'source_sha256':source,'context':context}
            previous=_digest(node);by_id[previous]=node['depth'];nodes.append({'id':previous,**node})
    return nodes

def _registry():
    from math_research_methods import default_registry
    return default_registry()

def _chain_sources(bars,peer,step):
    """Typed registry sources on a regular grid over ``bars`` (gaps are None)."""
    times=list(range(bars[0].open_time,bars[-1].open_time+1,step))
    by={b.open_time:b for b in bars}
    close=[by[t].close if t in by else None for t in times]
    sources={'PriceSeries':('price',close),
             'ReturnSeries':('bps',[None]+[None if a is None or b is None else (math.log(b)-math.log(a))*10000
                                          for a,b in zip(close,close[1:])]),
             'OHLCSeries':('price',[(by[t].open,by[t].high,by[t].low,by[t].close) if t in by else None for t in times]),
             'VolumeSeries':('volume',[by[t].volume if t in by else None for t in times])}
    if peer is not None:
        sources['MultiSeries']=('price',[None if c is None or t not in peer else (c,peer[t]) for c,t in zip(close,times)])
    return times,sources

def _chain_values(bars,peer,step,chains):
    """{key: {open_time: value}} for every requested chain, each value known
    at the close of its bar (lag-shifted by the engine)."""
    if not chains or not bars:return {}
    times,sources=_chain_sources(bars,peer,step)
    out={}
    for key,plan,_ in chains:
        values=_evaluate_plan(plan,sources)
        out[key]={t:v for t,v in zip(times,values)}
    return out

def _evaluate_plan(plan,sources):
    from math_research_methods.engine import evaluate_plan
    reg=_registry()
    return evaluate_plan(reg.get,plan,{t:s for t,(_,s) in sources.items()})

def _fit(rows,key,mapping='linear'):
    x=[r['features'][key] for r in rows];y=[r['target'] for r in rows]
    if any(v is None or not isinstance(v,(int,float)) for v in x):return None
    if mapping!='linear':
        from math_research_methods import mappings
        return mappings.get(mapping).fit(x,y)
    center=stats.fmean(x);scale=stats.pstdev(x)
    if scale<1e-12:return None
    model=stats.linear_regression([(v-center)/scale for v in x],y)
    return {'center':center,'scale':scale,'slope':model.slope,'intercept':model.intercept,
            'baseline_mean':stats.fmean(y)}

def _predict(model,value):
    if 'mapping' in model:
        from math_research_methods import mappings
        return mappings.predict(model,value)
    return model['intercept']+model['slope']*(value-model['center'])/model['scale']

def _signed(p,y,cost):
    # A zero forecast (abstention, e.g. between rank thresholds) is no trade.
    return (1 if p>0 else -1)*y-cost if p!=0 else 0.0

def _metrics(model,rows,key,cost):
    predicted=[_predict(model,r['features'][key]) for r in rows]
    mse=stats.fmean((p-r['target'])**2 for p,r in zip(predicted,rows))
    baseline=stats.fmean((model['baseline_mean']-r['target'])**2 for r in rows)
    persistence=stats.fmean((r['last_return']-r['target'])**2 for r in rows)
    directional=[(p,r['target']) for p,r in zip(predicted,rows) if p!=0 and r['target']!=0]
    wins=sum(p*y>0 for p,y in directional);n=len(directional)
    p_value=min(1.0,math.fsum(math.comb(n,k) for k in range(wins,n+1))/(2**n)) if n else 1.0
    return {'samples':len(rows),'mse':mse,'mean_baseline_mse':baseline,'persistence_mse':persistence,
            'directional_samples':n,'directional_hits':wins,'p_value':p_value,
            'mean_signed_return_after_cost_bps':stats.fmean(_signed(p,r['target'],cost) for p,r in zip(predicted,rows))}

def _run(symbol,tf,bars,peer,methods,order,window,cost,source,trials,as_of,chains=(),mapping='linear'):
    available_bars=len(bars)
    step=STEPS[tf]
    # Registry chains get their own bounded warm-up before the example rows.
    warm=min(1536,sum(_registry().get(b.method).warmup_bars(b.params)+b.lag_bars for _,plan,_ in chains for b in plan.steps))
    chain_values=_chain_values(bars[-(512+window+1+warm):],peer,step,chains)
    # Bound expensive geometry before feature extraction, independently of
    # the source horizon needed to form closed hourly candles.
    bars=bars[-(512+window+1):]
    rows=[];gaps=0
    for i in range(window,len(bars)-1):
        segment=bars[i-window:i+2]
        if any(b.open_time-a.open_time!=step for a,b in zip(segment,segment[1:])):
            gaps+=1;continue
        returns=[(math.log(b.close)-math.log(a.close))*10000 for a,b in zip(segment[:window+1],segment[1:window+1])]
        peer_returns=None
        if peer is not None and all(c.open_time in peer for c in segment[:window+1]):
            prices=[peer[c.open_time] for c in segment[:window+1]]
            peer_returns=[(math.log(b)-math.log(a))*10000 for a,b in zip(prices,prices[1:])]
        values=_features(returns,peer_returns,order)
        for key,_,_ in chains:values[key]=chain_values[key].get(bars[i].open_time)
        rows.append({'t':bars[i].open_time+step,'label_t':bars[i+1].open_time+step,
                     'features':values,'last_return':returns[-1],
                     'target':(math.log(bars[i+1].close)-math.log(bars[i].close))*10000})
    rows=rows[-512:]
    out={'symbol':symbol,'timeframe':tf,'graph':_graph(order,source,{'symbol':symbol,'timeframe':tf,'window':window},chains),'excluded_gap_windows':gaps,
         'available_bars':available_bars,'feature_bars_processed':len(bars),'evaluation_scope':'LAST_512_EXAMPLES',
         'samples':len(rows),'planned_hypotheses':len(methods)+len(chains),'fitted_hypotheses':0,'tested_hypotheses':0,'selection_basis':'VALIDATION_ONLY',
         'status':'INSUFFICIENT_DATA','p_value':1.0,'corrected_p_value':1.0,'forecast':None}
    if len(rows)<80:return out
    n=int(len(rows)*.6);v=int(len(rows)*.2)
    train=rows[:n];validation=rows[n+1:n+1+v];test=rows[n+v+2:]
    for name,part in (('training',train),('validation',validation),('test',test)):
        out[name]={'samples':len(part),'start_ms':part[0]['t'],'end_ms':part[-1]['label_t']}
    candidates=[]
    for key in [*methods,*(k for k,_,_ in chains)]:
        if any(r['features'].get(key) is None for r in rows):continue
        model=_fit(train,key,mapping)
        if model is None:continue
        valid=_metrics(model,validation,key,cost)
        candidates.append((valid['mse'],key,model,valid))
    out['status']='NO_PREDICTIVE_EVIDENCE'
    out['fitted_hypotheses']=len(candidates)
    if not candidates:return out
    out['tested_hypotheses']=1
    _,key,model,valid=min(candidates,key=lambda x:(x[0],x[1]))
    metrics=_metrics(model,test,key,cost)
    corrected=min(1.0,metrics['p_value']*trials)
    predictions=[_predict(model,r['features'][key]) for r in test]
    signed=[_signed(p,r['target'],cost) for p,r in zip(predictions,test)]
    gain=[(model['baseline_mean']-r['target'])**2-(p-r['target'])**2 for p,r in zip(predictions,test)]
    block=max(4,int(math.sqrt(len(test))))
    dependence={'method':'CONTIGUOUS_BLOCK_BOOTSTRAP','runs':256,
                'signed_return':block_observation_bootstrap(signed,block_size=block,runs=256),
                'mean_baseline_error_gain':block_observation_bootstrap(gain,block_size=block,runs=256)}
    supported=all(screen.get('blocks',0)>=4 and screen.get('ci95') and screen['ci95'][0]>0
                  for screen in (dependence['signed_return'],dependence['mean_baseline_error_gain']))
    passed=(len(test)>=24 and valid['mse']<min(valid['mean_baseline_mse'],valid['persistence_mse'])
            and metrics['mse']<min(metrics['mean_baseline_mse'],metrics['persistence_mse'])
            and corrected<=.05 and metrics['mean_signed_return_after_cost_bps']>0 and supported)
    out.update(selected_method=key,model=model,validation_metrics=valid,test_metrics=metrics,
               dependence_screen=dependence,p_value_assumption='IID_DIRECTIONAL_SCREEN_ONLY',
               p_value=metrics['p_value'],corrected_p_value=corrected,
               status='OOS_RESEARCH_CANDIDATE' if passed else 'NO_PREDICTIVE_EVIDENCE')
    if len(bars)>window:
        recent=bars[-window-1:]
        if all(b.open_time-a.open_time==step for a,b in zip(recent,recent[1:])):
            rs=[(math.log(b.close)-math.log(a.close))*10000 for a,b in zip(recent,recent[1:])]
            prs=None
            if peer is not None and all(c.open_time in peer for c in recent):
                ps=[peer[c.open_time] for c in recent];prs=[(math.log(b)-math.log(a))*10000 for a,b in zip(ps,ps[1:])]
            feature=(chain_values[key].get(recent[-1].open_time) if key in chain_values
                     else _features(rs,prs,order).get(key))
            if feature is not None:
                out['forecast']={'known_at_ms':recent[-1].open_time+step,'target_end_ms':recent[-1].open_time+2*step,
                                 'return_bps':_predict(model,feature),'label':'UNVALIDATED_RESEARCH_FORECAST',
                                 'historical':recent[-1].open_time+2*step<=as_of}
    return out

def compose(request):
    if (type(request) is not dict or request.get('schema')!=SCHEMA
        or not set(request)<= {'schema','histories','parameters','as_of_ms'}):raise ValueError('COMPOSITION_SCHEMA')
    histories=request.get('histories');params=request.get('parameters',{})
    if type(histories) is not list or not 1<=len(histories)<=4:raise ValueError('COMPOSITION_HISTORIES')
    if type(params) is not dict or not set(params)<={'timeframes','window','methods','cost_bps','chains','mapping'}:raise ValueError('COMPOSITION_PARAMETERS')
    tfs=params.get('timeframes',['1m','5m']);window=params.get('window',32);methods=params.get('methods',list(DEFAULT_METHODS))
    if type(tfs) is not list or not 1<=len(tfs)<=4 or any(type(t) is not str or t not in STEPS for t in tfs) or len(set(tfs))!=len(tfs):raise ValueError('COMPOSITION_TIMEFRAMES')
    if type(window) is not int or not 8<=window<=64:raise ValueError('COMPOSITION_WINDOW')
    chain_specs=params.get('chains',[]);mapping=params.get('mapping','linear')
    if type(chain_specs) is not list or len(chain_specs)>8:raise ValueError('COMPOSITION_CHAINS')
    if type(methods) is not list or not (0 if chain_specs else 1)<=len(methods)<=12 or any(type(k) is not str or k not in METHODS or k=='shape' for k in methods) or len(set(methods))!=len(methods):raise ValueError('COMPOSITION_METHODS')
    if type(mapping) is not str or mapping not in ('linear','rank_threshold','logistic','isotonic'):raise ValueError('COMPOSITION_MAPPING')
    registry=_registry()
    for key in methods:
        # The catalog entry must pass the registry's qualification gate.
        try:registry.get('composition.'+key)
        except ValueError:raise ValueError('COMPOSITION_METHOD_NOT_QUALIFIED')
    chains=[]
    for spec in chain_specs:
        try:plan=registry.plan(spec,{'PriceSeries':'price','ReturnSeries':'bps','OHLCSeries':'price','VolumeSeries':'volume','MultiSeries':'price'})
        except ValueError as exc:raise ValueError('COMPOSITION_CHAIN:'+str(exc)[:80])
        if plan.output_type!='ScalarFeature' or plan.output_unit=='label':raise ValueError('COMPOSITION_CHAIN_OUTPUT')
        key='chain:'+plan.chain_id[:16]
        if any(key==k for k,_,_ in chains):raise ValueError('COMPOSITION_CHAIN_DUPLICATE')
        chains.append((key,plan,{b.method:registry.qualification(b.method).digest for b in plan.steps}))
    cost=params.get('cost_bps',1.0)
    if type(cost) not in (int,float) or not math.isfinite(cost) or not 0<=cost<=100:raise ValueError('COMPOSITION_COST')
    for h in histories:
        if type(h) is not dict or type(h.get('candles_1m')) is not list or len(h['candles_1m'])>MAX_BARS:raise ValueError('COMPOSITION_BARS')
        if any(type(h.get(k)) is not list or len(h[k])>4*MAX_BARS for k in ('derivatives','trade_aggregates_1m')):raise ValueError('COMPOSITION_ROWS')
    stores=[load_market_history(h) for h in histories]
    symbols=[h['symbol'] for h in histories]
    if len(set(symbols))!=len(symbols):raise ValueError('COMPOSITION_DUPLICATE_SYMBOL')
    as_of=request.get('as_of_ms',min(h['end_ms']+60000 for h in histories))
    if type(as_of) is not int or not 0<=as_of<2**53:raise ValueError('COMPOSITION_AS_OF')
    used=[{'symbol':s,'candles':[(c.open_time,c.close) for c in store.iter_candles(s,'1m') if c.open_time+60000<=as_of]} for s,store in zip(symbols,stores)]
    source=_digest(used);order=_order(methods);runs=[]
    trials=len(symbols)*len(tfs)*(len(methods)+len(chains))
    for tf in tfs:
        series=[[c for c in store.iter_candles(s,tf) if c.open_time+STEPS[tf]<=as_of] for s,store in zip(symbols,stores)]
        for i,symbol in enumerate(symbols):
            peer={c.open_time:c.close for c in series[(i+1)%len(series)]} if len(series)>1 else None
            used_chains=[c for c in chains if peer is not None or all('MultiSeries' not in b.sources for b in c[1].steps)]
            run=_run(symbol,tf,series[i],peer,methods,order,window,float(cost),source,trials,as_of,used_chains,mapping)
            run['peer_symbol']=symbols[(i+1)%len(symbols)] if len(symbols)>1 else None
            runs.append(run)
    parameters={'timeframes':tfs,'window':window,'methods':methods,'cost_bps':cost}
    # Optional keys only when given: earlier requests keep their run_id.
    if chains:parameters['chains']=[plan.describe() for _,plan,_ in chains]
    if 'mapping' in params:parameters['mapping']=mapping
    identity={'source_sha256':source,'as_of_ms':as_of,'parameters':parameters}
    return {'schema':'math.series.composition.result.v1','run_id':_digest(identity),**identity,'runs':runs,
            'trial_count':trials,'trial_count_basis':'PLANNED_METHODS_X_SERIES_X_TIMEFRAMES',
            'correction':'BONFERRONI_OVER_PLANNED_EXPERIMENTS','qualified':False,
            'execution_authority':False,'trading_authorized':False,'replication':'NOT_ESTABLISHED',
            'warning':'Exploratory rolling windows are dependent; repeat OOS results are not independent replications.'}
