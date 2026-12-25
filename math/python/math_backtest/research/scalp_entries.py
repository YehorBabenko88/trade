"""Causal scalp-entry generators.

Every decision is made from observations whose known_at <= decision_time.
No L2/OI is fabricated when historical coverage does not provide it.
"""
from __future__ import annotations
from dataclasses import dataclass
from .execution import Signal
from .exit_policy import DEFAULT_EXIT_POLICY, ExitCosts, plan_exit

# Planning costs (Bybit linear taker both ways + 3 bp spread/slippage per fill).
# The simulator re-checks the TP against its own costs at the actual fill.
DEFAULT_SCALP_COSTS = ExitCosts(.00055, .00055, 3.0, 3.0)
SWING_LOOKBACKS = (20, 50, 100, 200)

@dataclass(frozen=True)
class ScalpEntry:
    pattern:str
    decision_time:int
    direction:str
    reference:float
    signal:Signal
    metadata:dict

def _known_bar(b,bar_ms): return int(b["t"])+int(bar_ms)
def _vol_at(snaps,t):
    xs=[x for x in snaps if x.known_at<=t]
    return xs[-1] if xs else None
def _profile_at(profiles,t):
    xs=[x for x in profiles if x.known_at<=t]
    return xs[-1] if xs else None
def _flow_at(rows,t):
    xs=[x for x in rows if int(x.get("known_at",x["t"]))<=t]
    return xs[-1] if xs else None
def _risk(side,entry,atr_pct,rr=1.5,stop_atr=.75):
    d=max(float(entry)*max(float(atr_pct),.0005)*float(stop_atr),float(entry)*.0005)
    if side=="long": return entry-d,entry+d*rr
    return entry+d,entry-d*rr

def _swing_levels(rows,i,side,lookbacks=SWING_LOOKBACKS):
    """Causal profit levels: extremes of the last N closed bars up to ``i``."""
    out=[]
    for n in lookbacks:
        part=rows[max(0,i-n+1):i+1]
        if part:
            out.append(max(float(b["high"]) for b in part) if side=="long" else min(float(b["low"]) for b in part))
    return out

def _exit(pattern,side,entry,atr,*,rows,i,bar_ms,exit_policy,costs,skips,decision,stop_level=None,extra_levels=()):
    """(stop, tp, plan document) or None when the policy skips the signal."""
    if exit_policy is None:
        sl,tp=_risk(side,entry,atr); return sl,tp,{"exit_policy":"LEGACY_RR"}
    plan=plan_exit(side,entry,costs,exit_policy,levels=(*_swing_levels(rows,i,side),*extra_levels),
                   stop_level=stop_level,atr_pct=max(float(atr),.0005),bar_ms=bar_ms)
    if plan.skipped:
        if skips is not None: skips.append({"pattern":pattern,"decision_time":int(decision),"reason":plan.skip_reason})
        return None
    return plan.stop_loss,plan.take_profit,{"exit_policy":"MIN_NET","exit_plan":plan.document()}

def sweep_reclaim_entries(bars,smc_events,volatility=(),*,bar_ms=60_000,exit_policy=DEFAULT_EXIT_POLICY,
                          costs=DEFAULT_SCALP_COSTS,skips=None):
    rows=list(bars);out=[]
    by_t={int(b["t"]):b for b in rows};idx={int(b["t"]):i for i,b in enumerate(rows)}
    for e in smc_events:
        if e.kind not in ("bullish_liquidity_sweep","bearish_liquidity_sweep"):continue
        b=by_t.get(int(e.event_time))
        if b is None:continue
        decision=max(int(e.known_at),_known_bar(b,bar_ms))
        side="long" if e.kind.startswith("bullish") else "short"
        entry=float(b["close"]);v=_vol_at(volatility,decision);atr=v.atr_pct if v else .002
        x=_exit("SCALP_SWEEP_RECLAIM",side,entry,atr,rows=rows,i=idx[int(e.event_time)],bar_ms=bar_ms,
                exit_policy=exit_policy,costs=costs,skips=skips,decision=decision,
                stop_level=float(b["low"]) if side=="long" else float(b["high"]))
        if x is None:continue
        sl,tp,plan=x
        out.append(ScalpEntry("SCALP_SWEEP_RECLAIM",decision,side,float(e.value["level"]),
          Signal(decision,side,"market",None,sl,tp),
          {"level":float(e.value["level"]),"sweep_event_time":int(e.event_time),
           "volatility_regime":getattr(getattr(v,"regime",None),"value","UNKNOWN"),**plan}))
    return tuple(out)

def breakout_retest_volume_entries(bars,smc_events,volatility=(),*,bar_ms=60_000,
                                   retest_tolerance=.0015,min_volume_expansion=1.20,max_wait_bars=20,
                                   exit_policy=DEFAULT_EXIT_POLICY,costs=DEFAULT_SCALP_COSTS,skips=None):
    rows=list(bars);out=[]
    for e in smc_events:
        if e.kind not in ("bullish_bos","bearish_bos"):continue
        side="long" if e.kind.startswith("bullish") else "short";level=float(e.value["level"])
        for i,b in enumerate(rows):
            decision=_known_bar(b,bar_ms)
            if decision<=int(e.known_at):continue
            if int(b["t"])-int(e.event_time)>max_wait_bars*bar_ms:break
            touched=(float(b["low"])<=level*(1+retest_tolerance) and float(b["close"])>level) if side=="long" else (
                     float(b["high"])>=level*(1-retest_tolerance) and float(b["close"])<level)
            if not touched:continue
            v=_vol_at(volatility,decision)
            if v is None or float(v.volume_expansion)<min_volume_expansion:continue
            entry=float(b["close"])
            x=_exit("SCALP_BREAKOUT_RETEST_VOLUME",side,entry,v.atr_pct,rows=rows,i=i,bar_ms=bar_ms,
                    exit_policy=exit_policy,costs=costs,skips=skips,decision=decision,stop_level=level)
            if x is None:break
            sl,tp,plan=x
            out.append(ScalpEntry("SCALP_BREAKOUT_RETEST_VOLUME",decision,side,level,
              Signal(decision,side,"market",None,sl,tp),
              {"level":level,"bos_known_at":int(e.known_at),"volume_expansion":float(v.volume_expansion),
               "volatility_regime":v.regime.value,**plan}))
            break
    return tuple(out)

def volatility_expansion_entries(bars,volatility,*,bar_ms=60_000,min_volume_expansion=1.35,
                                 min_percentile=.60,min_body_atr=.50,exit_policy=DEFAULT_EXIT_POLICY,
                                 costs=DEFAULT_SCALP_COSTS,skips=None):
    rows=list(bars);out=[]
    snaps={int(x.event_time):x for x in volatility}
    for i,b in enumerate(rows):
        v=snaps.get(int(b["t"]))
        if v is None:continue
        decision=max(int(v.known_at),_known_bar(b,bar_ms))
        if float(v.percentile)<min_percentile or float(v.volume_expansion)<min_volume_expansion:continue
        body=float(b["close"])-float(b["open"])
        if abs(body)<float(b["close"])*float(v.atr_pct)*min_body_atr:continue
        side="long" if body>0 else "short";entry=float(b["close"])
        x=_exit("SCALP_VOL_EXPANSION_CONTINUATION",side,entry,v.atr_pct,rows=rows,i=i,bar_ms=bar_ms,
                exit_policy=exit_policy,costs=costs,skips=skips,decision=decision,
                stop_level=float(b["low"]) if side=="long" else float(b["high"]))
        if x is None:continue
        sl,tp,plan=x
        out.append(ScalpEntry("SCALP_VOL_EXPANSION_CONTINUATION",decision,side,entry,
          Signal(decision,side,"market",None,sl,tp),
          {"volume_expansion":float(v.volume_expansion),"volatility_percentile":float(v.percentile),
           "volatility_regime":v.regime.value,**plan}))
    return tuple(out)

def poc_reclaim_entries(bars,profiles,flow=(),volatility=(),*,bar_ms=60_000,exit_policy=DEFAULT_EXIT_POLICY,
                        costs=DEFAULT_SCALP_COSTS,skips=None):
    rows=list(bars);out=[]
    prev=None
    for i,b in enumerate(rows):
        decision=_known_bar(b,bar_ms);p=_profile_at(profiles,decision)
        if p is None or prev is None:prev=b;continue
        poc=float(p.poc);side=None
        if float(prev["close"])<poc<=float(b["close"]):side="long"
        elif float(prev["close"])>poc>=float(b["close"]):side="short"
        if side:
            f=_flow_at(flow,decision)
            delta=float(f.get("delta",0)) if f else 0.0
            if f is not None and ((side=="long" and delta<=0) or (side=="short" and delta>=0)):
                prev=b;continue
            v=_vol_at(volatility,decision);atr=v.atr_pct if v else .002
            entry=float(b["close"])
            va=[float(getattr(p,k)) for k in ("vah","val","value_area_high","value_area_low")
                if getattr(p,k,None) is not None]
            x=_exit("SCALP_POC_RECLAIM",side,entry,atr,rows=rows,i=i,bar_ms=bar_ms,exit_policy=exit_policy,
                    costs=costs,skips=skips,decision=decision,stop_level=poc,extra_levels=va)
            if x is None:prev=b;continue
            sl,tp,plan=x
            out.append(ScalpEntry("SCALP_POC_RECLAIM",decision,side,poc,
              Signal(decision,side,"market",None,sl,tp),
              {"poc":poc,"poc_mode":p.mode.value,"delta":delta,
               "volatility_regime":getattr(getattr(v,"regime",None),"value","UNKNOWN"),**plan}))
        prev=b
    return tuple(out)
