"""Dependency-light time-series research primitives.

These are diagnostics/candidate generators, never trading decisions.
"""
from __future__ import annotations
from math import sqrt
from statistics import mean

def acf(values,max_lag=20):
    """Normalized, full-support centered ACF of represented binary64 samples.

    Preserve the legacy empty/constant conventions and lag denominator. Refuse
    nonfinite input, nonzero projection underflow, or distinct inputs that
    collapse onto the same binary64 value. Exact dyadic centering avoids an
    absolute variance cutoff and intermediate floating overflow/underflow.
    """
    from decimal import Decimal, InvalidOperation
    from math import isfinite
    from numbers import Real

    x=[]
    originals={}
    for value in values:
        try:
            number=float(value)
            if isinstance(value, (str, bytes, bytearray)):
                text=value if isinstance(value, str) else value.decode('ascii')
                original=Decimal(text)
            elif isinstance(value, (Real, Decimal)):
                original=value
            else:
                raise ValueError('ACF_REAL_INPUT_REQUIRED')
        except (TypeError, ValueError, OverflowError, InvalidOperation) as exc:
            raise ValueError('ACF_FINITE_BINARY64_REQUIRED') from exc
        if not isfinite(number):
            raise ValueError('ACF_FINITE_BINARY64_REQUIRED')
        if number==0.0 and original!=0:
            raise ValueError('ACF_PROJECTION_UNDERFLOW')
        if number in originals and original!=originals[number]:
            raise ValueError('ACF_PROJECTION_COLLISION')
        originals[number]=original
        x.append(number)
    n=len(x)
    if n<3:return []
    try:
        lag_count=max(0,min(int(max_lag),n-1))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('ACF_INVALID_LAG') from exc
    if len(originals)==1:return [1.0]+[0.0]*lag_count

    # Every finite binary64 is an exact dyadic rational. Use the largest
    # denominator to put all samples on one integer grid; n*z-sum(z) is
    # exactly proportional to the centered sample, with no rounded mean.
    ratios=[v.as_integer_ratio() for v in x]
    common=max(d for _,d in ratios)
    scaled=[p*(common//d) for p,d in ratios]
    total=sum(scaled)
    centered=[n*v-total for v in scaled]
    denominator=sum(v*v for v in centered)
    result=[1.0]
    for lag in range(1,lag_count+1):
        numerator=sum(centered[i]*centered[i-lag] for i in range(lag,n))
        coefficient=numerator/denominator
        if numerator and coefficient==0.0:
            raise ValueError('ACF_RESULT_UNDERFLOW')
        result.append(coefficient)
    return result

def difference(values,order=1):
    x=[float(v) for v in values]
    for _ in range(max(0,int(order))):x=[b-a for a,b in zip(x,x[1:])]
    return x

def rolling_volatility(returns,window=30):
    x=[float(v) for v in returns];w=max(2,int(window));out=[]
    for i in range(len(x)):
        z=x[max(0,i-w+1):i+1];m=mean(z)
        out.append(sqrt(sum((v-m)**2 for v in z)/max(len(z),1)))
    return out

def distributed_lag_correlations(cause,effect,max_lag=20):
    """Exploratory lead/lag map using canonical exact Pearson (C19 REVIEW).

    Undefined or unrepresentable coefficients refuse the entire map; never
    publish a false zero. The caller owns equal-support/causal admission and
    must prepay the canonical Pearson work for every lag before invocation.
    """
    if type(max_lag) is not int or max_lag < 0:
        raise ValueError('DISTRIBUTED_LAG_INVALID_MAX_LAG')
    from hashlib import sha256
    from history_pearson import pearson_aligned_v1
    policy_ref=sha256(b'math.universe.distributed_lag.binary64.pearson.C19.review.v1').hexdigest()
    x=list(cause);y=list(effect);n=len(x);out=[]
    if n!=len(y):raise ValueError('DISTRIBUTED_LAG_EQUAL_SUPPORT_REQUIRED')
    if n < 3:raise ValueError('DISTRIBUTED_LAG_INSUFFICIENT_OVERLAP')
    for lag in range(0,min(max_lag,n-3)+1):
        a=x[:n-lag] if lag else x[:n];b=y[lag:n]
        result=pearson_aligned_v1(a,b,min_overlap=3,numeric_policy_ref=policy_ref)
        if result.status!='OK':
            raise ValueError('DISTRIBUTED_LAG_'+result.reason_code)
        corr=result.rho
        out.append({"lag":lag,"corr":corr})
    return out

def volatility_regime(returns,short=20,long=200):
    x=[float(v) for v in returns]
    if len(x)<max(short,3):return {"state":"WARMUP","ratio":None}
    def sd(z):
        m=mean(z);return sqrt(sum((v-m)**2 for v in z)/len(z))
    sv=sd(x[-short:]);lv=sd(x[-min(long,len(x)):])
    ratio=sv/max(lv,1e-12)
    return {"state":"HIGH" if ratio>=1.5 else "LOW" if ratio<=.67 else "NORMAL","ratio":ratio,
            "short_vol":sv,"long_vol":lv}

def pair_error_correction(x,y,window=500):
    """Simple research proxy for cointegration/error correction; not a formal test."""
    a=[float(v) for v in x][-window:];b=[float(v) for v in y][-window:];n=min(len(a),len(b))
    if n<30:return None
    a,b=a[-n:],b[-n:];mx,my=mean(a),mean(b);den=sum((v-mx)**2 for v in a)
    if den<=1e-18:return None
    beta=sum((u-mx)*(v-my) for u,v in zip(a,b))/den
    alpha=my-beta*mx;res=[v-alpha-beta*u for u,v in zip(a,b)]
    mr=mean(res);sd=sqrt(sum((r-mr)**2 for r in res)/n)
    return {"alpha":alpha,"beta":beta,"spread":res[-1],"z":(res[-1]-mr)/max(sd,1e-12),
            "residual_lag1_acf":acf(res,1)[1]}
