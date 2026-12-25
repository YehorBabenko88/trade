import math,statistics
from collections import defaultdict

def _metrics(trades):
    n=len(trades)
    if not n:return {"trades":0}
    pnl=[float(x.get("pnl",0))-float(x.get("fees",0))-float(x.get("slippage",0)) for x in trades]
    wins=[x for x in pnl if x>0]; losses=[x for x in pnl if x<0]
    equity=0.0;peak=0.0;max_dd=0.0
    for x in pnl:
        equity+=x;peak=max(peak,equity);max_dd=max(max_dd,peak-equity)
    gross_win=sum(wins);gross_loss=-sum(losses)
    return {
      "trades":n,"net_pnl":sum(pnl),"expectancy":sum(pnl)/n,
      "gross_pnl":sum(float(x.get("pnl",0)) for x in trades),
      "fees":sum(float(x.get("fees",0)) for x in trades),
      "slippage":sum(float(x.get("slippage",0)) for x in trades),
      "hit_rate":len(wins)/n,"profit_factor":gross_win/gross_loss if gross_loss>0 else None,
      "max_drawdown":max_dd,
      "median_mfe":statistics.median(float(x.get("mfe",0)) for x in trades),
      "median_mae":statistics.median(float(x.get("mae",0)) for x in trades),
      **_exit_shares(trades,pnl),
    }

def exit_class(reason):
    """TP / SL / TIMEOUT / OTHER. A same-bar tie or gap through the stop is SL."""
    r=str(reason or "").upper()
    if r.startswith("BE_") or r=="BREAKEVEN":return "BE_STOP"
    if r.startswith("TP"):return "TP"
    if r.startswith("SL"):return "SL"
    if r in ("HORIZON","TIME","TIMEOUT","EOD","END_OF_DATA"):return "TIMEOUT"
    return "OTHER"

def _exit_shares(trades,pnl):
    """Share of exits per class and the TP invariant (docs/EXIT-POLICY.md):
    a TP closed under a min_net_profit_pct policy nets at least that much."""
    counts={"TP":0,"SL":0,"BE_STOP":0,"TIMEOUT":0,"OTHER":0};below=0;tp_net=[]
    for x,net in zip(trades,pnl):
        c=exit_class(x.get("exit_reason"));counts[c]+=1
        notional=float(x.get("notional") or 0)
        if c=="TP" and notional>0:
            pct=net/notional*100;tp_net.append(pct)
            m=x.get("min_net_profit_pct")
            if m is not None and pct<float(m)-1e-9:below+=1
    n=len(trades)
    return {"exits":counts,"exit_shares":{k:v/n for k,v in counts.items()},
            "tp_min_net_pct":min(tp_net) if tp_net else None,"tp_below_min_net":below}

def evaluate_trades(trades):
    rows=[dict(x) for x in trades]
    segments={"overall":_metrics(rows)}
    for field in ("symbol","regime","setup_type","fold"):
        groups=defaultdict(list)
        for r in rows: groups[str(r.get(field,"UNKNOWN"))].append(r)
        segments[field]={k:_metrics(v) for k,v in sorted(groups.items())}
    return segments

def stability_summary(report,min_trades=20):
    vals=[]
    for field in ("symbol","regime","setup_type","fold"):
        for m in report.get(field,{}).values():
            if m.get("trades",0)>=min_trades: vals.append(m.get("expectancy",0))
    return {"eligible_segments":len(vals),"positive_segments":sum(v>0 for v in vals),
            "positive_fraction":sum(v>0 for v in vals)/len(vals) if vals else None,
            "worst_expectancy":min(vals) if vals else None}
