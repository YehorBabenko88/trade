"""Bounded market hypotheses using the existing Math registry and orchestrator.

No arbitrary source-code import, new scheduler or automatic holdout disclosure.
The operator-authenticated launch authorizes only this budgeted research batch.
"""
VERSION='market-hypothesis-adapter.v1'
FAMILIES=(('spectral_entropy','spec.entropy'),('downside_tail','dist.downside_es'),
          ('skewness','dist.skewness'),('excess_kurtosis','dist.excess_kurtosis'))


def make_plan(raw):
    from . import research_orchestrator as ro
    allowed={'name','symbols','timeframes','folds','start_ms','end_ms','budget','protocol','cost_model',
             'chains_per_node','auto_submit','screen','cores'}
    if type(raw) is not dict or set(raw)-allowed:
        raise ro.OrchestratorRefused('BAD_ADAPTER_PLAN','unknown fields or non-object')
    budget={'max_hypotheses':8,'cpu_seconds':3600,'max_llm_calls':0,'max_lean_checks':0}
    if type(raw.get('budget',{})) is not dict:
        raise ro.OrchestratorRefused('BAD_BUDGET')
    budget.update(raw.get('budget',{}))
    return ro.normalize_plan(dict(raw,name=raw.get('name',VERSION),nodes=['market_adapter'],llm=False,
        max_depth=1,chains_per_node=raw.get('chains_per_node',8),budget=budget,
        auto_submit=raw.get('auto_submit',True),adapter_version=VERSION))


async def prepare_plan(pool,raw):
    """Resolve an immutable, complete-bar cohort before hashing the plan.

    Repeated launches use the same cohort; newly stored complete bars permit a
    new batch. Incomplete higher-timeframe bars do not create duplicate batches.
    Without an end the cohort ends where learning ends (later results may teach
    nothing); without a start it is the longest one a campaign may have and
    CONTROL can still read for every fold (years of minutes exceed its timeout).
    """
    from .research_campaigns import MAX_BARS,MAX_FOLD_BARS,history_bounds
    from .research_experiments import MAX_WINDOW_MINUTES
    from .research_orchestrator import OrchestratorRefused,TIMEFRAME_MS
    plan=make_plan(raw)
    if plan['start_ms'] is None or plan['end_ms'] is None:
        bounds=await history_bounds(pool,plan['symbols'])
        if bounds is None:
            raise OrchestratorRefused('NO_HISTORY','no common stored 1m history')
        if plan['end_ms'] is None:
            before=await pool.fetchval("SELECT train_before FROM simulation_learning_policy WHERE name='default'")
            limit=int(before.timestamp()*1000)-60000 if before else bounds[1]
            plan['end_ms']=min(bounds[1],limit) if limit>max(bounds[0],plan['start_ms'] or 0) else bounds[1]
        if plan['start_ms'] is None:
            sealed=float(plan['protocol'].get('holdout_fraction',0.2))
            bars=min(MAX_BARS,int(MAX_FOLD_BARS*(plan['folds']+1)/(1-sealed)))-1
            span=min(bars*min(TIMEFRAME_MS[t] for t in plan['timeframes']),(MAX_WINDOW_MINUTES-1)*60000)
            plan['start_ms']=max(bounds[0],plan['end_ms']-span)
    step=max(TIMEFRAME_MS[t] for t in plan['timeframes'])
    plan['start_ms']=-(-plan['start_ms']//step)*step
    plan['end_ms']=(plan['end_ms']+60000)//step*step-60000
    if plan['end_ms']<=plan['start_ms']:
        raise OrchestratorRefused('BAD_WINDOW','no complete cohort')
    return plan


async def learning_policy(pool):
    row=await pool.fetchrow("""SELECT enabled,train_before,min_new_samples,max_training_samples,
        min_training_interval_seconds FROM simulation_learning_policy WHERE name='default'""")
    if row is None:
        return {'state':'UNAVAILABLE'}
    return dict(row,train_before=row['train_before'].isoformat(),research_only=True)


def proposals(plan,seed):
    from .research_orchestrator import sha,spec_template
    groups=[]
    for family,method in FAMILIES:
        variants=[]
        for window in (32,64):
            for side in ('long','short'):
                chain=[{'method':method,'params':{'window':window}}]
                feature_id=method.split('.')[-1]
                features=[{'id':feature_id,'chain':chain},
                          {'id':'momentum','chain':[{'method':'ts.forecast_mean','params':{'window':16}}]}]
                entry={'mode':'threshold','side':side,'conditions':[
                    {'feature':'momentum','op':'>' if side=='long' else '<','threshold':0,'threshold_kind':'value'},
                    {'feature':feature_id,'op':'>' if family=='skewness' and side=='long' else '<',
                     'threshold':0.5,'threshold_kind':'train_quantile'}]}
                name=f'adapter.{family}.{side}.w{window}'
                raw=spec_template(seed,'market_adapter',chain,plan,entry=entry,extra_features=features,
                                  name=name,max_holding_bars=48)
                raw['source']['ref']=f'{VERSION}:{family}:{side}:w{window}'
                # The shared policy requires >= 1% NET at a TP. Give that
                # target the policy's normal 48-bar horizon; a four-bar pilot
                # would correctly abstain on ordinary low-volatility data.
                raw['exit'].update(stop_loss_bps=25,take_profit_bps=125)
                raw['search']=[{'path':'entry.conditions.1.threshold','values':[0.25,0.5,0.75]}]
                variants.append({'family':family,'chain':chain,'spec':raw,
                    'rationale':f'{family} conditions a directional momentum entry; quantile fitted on training only.'})
        groups.append(sorted(variants,key=lambda v:sha([seed,VERSION,v['spec']])))
    # Round-robin guarantees breadth before a second side/window of a family.
    out=[group[i] for i in range(4) for group in groups]
    return out[:plan['chains_per_node']]


async def propose(ctx,state):
    from .research_orchestrator import _insert_proposal,math_spec,sha,stable_id
    ids=[]
    for item in proposals(ctx.plan,ctx.seed):
        spec,refusal=math_spec(ctx,item['spec'])
        pid=stable_id(ctx.oid,'market_adapter','propose',sha([VERSION,item['spec']]))
        chain=spec['spec']['features'][0]['chain'] if spec is not None else item['chain']
        await _insert_proposal(ctx,pid,'market_adapter','node',chain,spec,refusal,
                               rationale=item['rationale'])
        ids.append(pid)
    ctx.crash('propose:market_adapter')
    return {'node':'market_adapter','proposed':ids,'chains_available':16,'adapter_version':VERSION}
