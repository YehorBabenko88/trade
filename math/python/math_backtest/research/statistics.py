from __future__ import annotations
from dataclasses import dataclass
from fractions import Fraction
from math import inf, isfinite

@dataclass(frozen=True)
class TradeMetrics:
    trades:int=0
    wins:int=0
    losses:int=0
    win_rate:float=0.0
    gross_pnl:float=0.0
    net_pnl:float=0.0
    fees:float=0.0
    expectancy:float=0.0
    profit_factor:float=0.0
    max_drawdown:float=0.0
    avg_mae:float=0.0
    avg_mfe:float=0.0
    avg_r_multiple:float=0.0
    avg_holding_ms:float=0.0
    max_consecutive_losses:int=0

def _finite_fraction(value):
    n=float(value)
    if not isfinite(n):
        raise ValueError('NONFINITE_TRADE_METRIC')
    return Fraction(n)


def _mean(values):
    return float(sum(values, Fraction(0))/len(values)) if values else 0.0


def evaluate_trades(trades)->TradeMetrics:
    xs=list(trades)
    if not xs:return TradeMetrics()
    nets=[_finite_fraction(x.net_pnl) for x in xs]
    wins=[x for x in nets if x>0]; losses=[x for x in nets if x<0]
    gross_profit=sum(wins,Fraction(0)); gross_loss=-sum(losses,Fraction(0))
    # The historical no-loss sentinel is internal only; finite-denominator
    # overflow raises OverflowError instead of returning the same sentinel.
    pf=float(gross_profit/gross_loss) if gross_loss>0 else (inf if gross_profit>0 else 0.0)
    # Accumulate binary64 inputs exactly and round each output once. Fraction
    # conversion raises on an unrepresentable output, never publishes infinity.
    equity=Fraction(0); peak=equity; max_dd=equity; streak=0; max_streak=0
    for n in nets:
        equity+=n; peak=max(peak,equity); max_dd=max(max_dd,peak-equity)
        if n<0: streak+=1; max_streak=max(max_streak,streak)
        else: streak=0
    md=[getattr(x,'metadata',{}) or {} for x in xs]
    def avg(key):
        return _mean([_finite_fraction(m[key]) for m in md if m.get(key) is not None])
    holdings=[_finite_fraction(x.exit_time-x.entry_time) for x in xs if getattr(x,'exit_time',None) is not None and getattr(x,'entry_time',None) is not None]
    return TradeMetrics(
        trades=len(xs),wins=len(wins),losses=len(losses),win_rate=len(wins)/len(xs),
        gross_pnl=float(sum((_finite_fraction(x.gross_pnl) for x in xs),Fraction(0))),
        net_pnl=float(equity),fees=float(sum((_finite_fraction(x.fees) for x in xs),Fraction(0))),
        expectancy=float(equity/len(xs)),profit_factor=pf,max_drawdown=float(max_dd),
        avg_mae=avg('mae'),avg_mfe=avg('mfe'),avg_r_multiple=avg('r_multiple'),
        avg_holding_ms=_mean(holdings),max_consecutive_losses=max_streak)
