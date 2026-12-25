from __future__ import annotations
from dataclasses import dataclass
import random

@dataclass(frozen=True)
class BootstrapCI:
    lower:float
    mean:float
    upper:float

def _quantile(xs,q):
    if not xs: raise ValueError('empty sample')
    ys=sorted(xs)
    pos=(len(ys)-1)*q
    lo=int(pos); hi=min(lo+1,len(ys)-1); frac=pos-lo
    return ys[lo]*(1-frac)+ys[hi]*frac

def _block_len(n,block):
    """Block length: ``block`` or, by default, n^(1/3) (Hall-Horowitz-Jing rate)."""
    if block is None: return max(1,round(n**(1/3)))
    if int(block)<1: raise ValueError('block must be positive')
    return int(block)

def _block_draw(xs,b,rng):
    """Circular moving-block resample of len(xs) (keeps serial dependence inside blocks)."""
    n=len(xs); out=[]
    while len(out)<n:
        s=rng.randrange(n)
        out.extend(xs[(s+k)%n] for k in range(b))
    return out[:n]

def bootstrap_expectancy(values,*,iterations:int=1000,seed:int=0,confidence:float=.95,block:int|None=None)->BootstrapCI:
    """Percentile CI of the mean of a TIME-ORDERED series (trade PnLs in exit
    order). Trade results are serially dependent (regimes, overlapping
    signals), so the default is a circular block bootstrap with n^(1/3)
    blocks; ``block=1`` is the iid bootstrap."""
    xs=tuple(float(x) for x in values)
    if not xs: raise ValueError('empty sample')
    if iterations<1: raise ValueError('iterations must be positive')
    b=_block_len(len(xs),block)
    rng=random.Random(seed); means=[]
    for _ in range(iterations):
        draw=[xs[rng.randrange(len(xs))] for _ in xs] if b==1 else _block_draw(xs,b,rng)
        means.append(sum(draw)/len(draw))
    alpha=(1-confidence)/2
    return BootstrapCI(_quantile(means,alpha),sum(xs)/len(xs),_quantile(means,1-alpha))

def _max_drawdown(path):
    equity=0.0; peak=0.0; max_dd=0.0
    for x in path:
        equity+=x; peak=max(peak,equity); max_dd=max(max_dd,peak-equity)
    return max_dd

def monte_carlo_max_drawdowns(values,*,iterations:int=1000,seed:int=0,block:int|None=None):
    """Drawdowns of block-resampled paths: a plain shuffle destroys loss
    clustering and understates drawdowns of autocorrelated PnL (``block=1``
    keeps the old permutation-like iid draw)."""
    xs=list(float(x) for x in values)
    if not xs: raise ValueError('empty sample')
    b=_block_len(len(xs),block)
    rng=random.Random(seed); out=[]
    for _ in range(iterations):
        if b==1:
            path=list(xs); rng.shuffle(path)
        else:
            path=_block_draw(xs,b,rng)
        out.append(_max_drawdown(path))
    return tuple(out)
