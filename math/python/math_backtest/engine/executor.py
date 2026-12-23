from dataclasses import dataclass
from math_backtest.strategies.base import strategy_fingerprint
# One result type in Math: identical dataclass already ported from Strattester.
from math_paper.research_execution import (
    StrategyResult, require_execution_permission, step_ms as _step_ms,
)

@dataclass(frozen=True)
class StrategyContext:
    store:object
    symbol:str
    start_ms:int|None=None
    end_ms:int|None=None
    def candles(self,timeframe='1m'):
        return self.store.iter_candles(self.symbol,timeframe,start_ms=self.start_ms,end_ms=self.end_ms)
    def public_trade_aggregates(self,timeframe='1m'):
        return self.store.iter_public_trade_aggregates(
            self.symbol,timeframe,start_ms=self.start_ms,end_ms=self.end_ms)
    def coverage(self,dataset,timeframe='1m'):
        return self.store.coverage(
            self.symbol,getattr(dataset,'value',dataset),timeframe,
            start_ms=self.start_ms,end_ms=self.end_ms)

MISSING_TIMES_LIMIT=50

def _missing_ranges(cov,start_ms,end_ms,step):
    """Inclusive [first, last] runs of absent bars, in time order."""
    if cov.count==0:
        return [] if start_ms is None or end_ms is None else [(int(start_ms),int(end_ms))]
    runs=[]
    if start_ms is not None and int(start_ms)<cov.earliest:
        runs.append((int(start_ms),cov.earliest-step))
    runs.extend((gap.start,gap.end) for gap in cov.gaps)
    if end_ms is not None and int(end_ms)>cov.latest:
        runs.append((cov.latest+step,int(end_ms)))
    return [(a,b) for a,b in runs if b>=a]

def _coverage_detail(store,symbol,dataset,timeframe,start_ms,end_ms):
    """Readiness verdict plus diagnostics: expected and present bar counts and
    the absent bar open times (first MISSING_TIMES_LIMIT). Diagnostics never
    change the verdict."""
    detail={'expected':None,'count':None,'missing_count':None,'missing':[],'missing_truncated':False}
    # Event arrival density cannot attest a continuous capture interval.
    if dataset in ('public_trades', 'orderbook_l2', 'liquidations'):
        return False,{**detail,'detail':'EVENT_DATASET_NOT_ATTESTABLE'}
    try:
        step=_step_ms(timeframe)
    except ValueError:
        return False,{**detail,'detail':'INVALID_TIMEFRAME'}
    cov=store.coverage(symbol,dataset,timeframe,step_ms=step,start_ms=start_ms,end_ms=end_ms)
    detail['count']=cov.count
    if start_ms is not None and end_ms is not None:
        if end_ms < start_ms:
            return False,{**detail,'detail':'INVALID_WINDOW'}
        detail['expected']=((int(end_ms)-int(start_ms))//step)+1
    elif cov.count:
        detail['expected']=((cov.latest-cov.earliest)//step)+1
    runs=_missing_ranges(cov,start_ms,end_ms,step)
    missing=[]
    for a,b in runs:
        t=a
        while t<=b and len(missing)<MISSING_TIMES_LIMIT:
            missing.append(t); t+=step
        if len(missing)>=MISSING_TIMES_LIMIT:
            break
    total=sum((b-a)//step+1 for a,b in runs)
    detail.update(missing=missing,missing_count=total,missing_truncated=total>len(missing))
    if cov.count==0 or cov.gaps:
        return False,{**detail,'detail':'NO_DATA' if cov.count==0 else 'GAPS'}
    if start_ms is None or end_ms is None:
        return True,{**detail,'detail':None}
    ready=cov.count>=detail['expected'] and cov.earliest is not None and cov.latest is not None
    return ready,{**detail,'detail':None if ready else 'INCOMPLETE_WINDOW'}

def _coverage_ready(store,symbol,dataset,timeframe,start_ms,end_ms):
    return _coverage_detail(store,symbol,dataset,timeframe,start_ms,end_ms)[0]

def requirements_ready(definition,store,symbol,start_ms=None,end_ms=None):
    return requirements_report(definition,store,symbol,start_ms,end_ms)['ready']

def requirements_report(definition,store,symbol,start_ms=None,end_ms=None):
    rows=[]
    for req in definition.requirements:
        dataset=getattr(req.dataset,'value',req.dataset)
        timeframes=req.timeframes or ('1m',)
        for tf in timeframes:
            ready,detail=_coverage_detail(store,symbol,dataset,tf,start_ms,end_ms)
            rows.append({'dataset':dataset,'timeframe':tf,'required':req.required,'ready':ready,
                         'reason':None if ready else 'MISSING_OR_INCOMPLETE_DATA',**detail})
    return {'strategy_id':definition.id,'symbol':symbol,'requirements':rows,
            'ready':all(r['ready'] for r in rows if r['required'])}

def execute_strategy(definition,store,symbol,checkpoint=None,start_ms=None,end_ms=None,*,research_permission=None):
    require_execution_permission(definition, research_permission)
    report=requirements_report(definition,store,symbol,start_ms=start_ms,end_ms=end_ms)
    if not report['ready']:
        error=RuntimeError('strategy requirements are not ready')
        error.requirements_report=report
        raise error
    impl=definition.implementation()
    context=StrategyContext(store,symbol,start_ms,end_ms)
    if hasattr(impl,'run_context'):
        output=impl.run_context(context,checkpoint=checkpoint)
    else:
        candle_req=next((r for r in definition.requirements if getattr(r.dataset,'value',r.dataset)=='candles'),None)
        if candle_req is None or not candle_req.timeframes:
            raise RuntimeError('legacy strategy interface requires candle history')
        candles=context.candles(candle_req.timeframes[0])
        output=impl.run(candles,checkpoint=checkpoint)
    return StrategyResult(definition.id,definition.version,strategy_fingerprint(definition),output)
