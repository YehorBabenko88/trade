"""Descriptive rolling distributions, with no Gaussian or independence assumption.

Moments are population moments of the observed window, not claims about the
existence of population moments of the market. Missing observations abstain.
"""
import math

from .. import typesys as T
from .._num import finite, mean, tail
from ..spec import MethodSpec, Output, Param, port

RETURNS=port('returns',T.RETURN_SERIES,units={'bps'})
WINDOW=Param(64,16,256)
PROV={'module':'math_research_methods.nodes.distribution',
      'reference':'Empirical central moments and lower-tail order statistics',
      'formal_status':'NOT_FORMALLY_VERIFIED'}


def _window(inputs,p):
    xs=tail(inputs[0],p['window'])
    if xs is None or any(type(x) not in (int,float) or not math.isfinite(x) for x in xs):
        return None
    return xs


def _moment(inputs,p,power):
    xs=_window(inputs,p)
    if xs is None:
        return None
    # Scaling before centring avoids overflow in powers, including large but
    # finite source observations. A constant window has undefined shape.
    scale=max(abs(x) for x in xs)
    if not scale:
        return None
    ys=[x/scale for x in xs]
    m=mean(ys)
    centered=[x-m for x in ys]
    m2=mean([x*x for x in centered])
    if not m2>1e-30:
        return None
    value=mean([x**power for x in centered])/m2**(power/2)
    return finite(value-(3 if power==4 else 0))


def _skewness(inputs,p):
    return _moment(inputs,p,3)


def _kurtosis(inputs,p):
    return _moment(inputs,p,4)


def _quantile(inputs,p):
    xs=_window(inputs,p)
    if xs is None:
        return None
    xs=sorted(xs)
    at=(len(xs)-1)*p['q']
    lo=int(at)
    weight=at-lo
    return finite((1-weight)*xs[lo]+weight*xs[min(lo+1,len(xs)-1)])


def _downside_es(inputs,p):
    xs=_window(inputs,p)
    if xs is None:
        return None
    k=max(1,math.ceil(len(xs)*p['alpha']))
    # Average before summation, keeping a finite mean for large observations.
    return finite(max(0.0,-math.fsum(x/k for x in sorted(xs)[:k])))


METHODS=(
    MethodSpec('dist.skewness','1.0.0','distribution',(RETURNS,),Output(T.SCALAR_FEATURE,'dimensionless'),
               _skewness,{'window':WINDOW},lookback=lambda p:p['window'],provenance=PROV,
               description='Window population skewness; undefined for a constant window.'),
    MethodSpec('dist.excess_kurtosis','1.0.0','distribution',(RETURNS,),Output(T.SCALAR_FEATURE,'dimensionless',lo=-2),
               _kurtosis,{'window':WINDOW},lookback=lambda p:p['window'],provenance=PROV,
               description='Window population excess kurtosis, m4/m2^2 - 3.'),
    MethodSpec('dist.quantile','1.0.0','distribution',(RETURNS,),Output(T.SCALAR_FEATURE,'bps'),
               _quantile,{'window':WINDOW,'q':Param(0.1,0.01,0.99)},lookback=lambda p:p['window'],provenance=PROV,
               description='Linearly interpolated empirical return quantile in bps.'),
    MethodSpec('dist.downside_es','1.0.0','distribution',(RETURNS,),Output(T.SCALAR_FEATURE,'bps',lo=0),
               _downside_es,{'window':WINDOW,'alpha':Param(0.1,0.01,0.5)},lookback=lambda p:p['window'],provenance=PROV,
               description='Nonnegative loss: negative mean of the worst ceil(alpha*window) returns.'),
)
