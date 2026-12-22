"""Research-only stochastic diagnostics for market microstructure streams.

The module estimates properties of observed event streams; it has no order path.
"""
from __future__ import annotations
from math import cos,pi,sin,sqrt
from statistics import mean

def lag1_autocorrelation(values):
    """Canonical full-support lag-one ACF; retain None for short support."""
    from history_timeseries import acf
    result=acf(values,1)
    return result[1] if result else None

def poisson_event_diagnostics(event_ts_ms):
    """For order/cancel/trade arrivals: rate plus dispersion of interval counts."""
    ts=sorted(int(t) for t in event_ts_ms)
    if len(ts)<3:return {"count":len(ts),"rate_per_s":0.0,"cv_interarrival":None}
    gaps=[max((b-a)/1000.0,1e-9) for a,b in zip(ts,ts[1:])]
    mg=mean(gaps); var=sum((g-mg)**2 for g in gaps)/len(gaps)
    return {"count":len(ts),"rate_per_s":1.0/mg,"cv_interarrival":sqrt(var)/mg,
            "lag1_gap_acf":lag1_autocorrelation(gaps)}

def markov_transition_matrix(states):
    labels=sorted(set(states)); counts={a:{b:0 for b in labels} for a in labels}
    for a,b in zip(states,states[1:]):counts[a][b]+=1
    return {a:{b:(counts[a][b]/max(sum(counts[a].values()),1)) for b in labels} for a in labels}

def spectral_band_power(values,bands=((0.0,.1),(.1,.3),(.3,.5))):
    """Small dependency-free periodogram on normalized Nyquist frequency [0,.5]."""
    from math import frexp, isfinite, ldexp
    try:
        x=[float(v) for v in values]
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('SPECTRAL_FINITE_BINARY64_REQUIRED') from exc
    if any(not isfinite(v) for v in x):
        raise ValueError('SPECTRAL_FINITE_BINARY64_REQUIRED')
    n=len(x)
    if n<8:return []
    # Shares are homogeneous of degree zero. Scale by a power of two
    # before centering and squaring to avoid overflow and false zero power
    # for uniformly extreme finite binary64 amplitudes.
    scale=max(abs(v) for v in x)
    if scale:
        exponent=frexp(scale)[1]
        x=[ldexp(v,-exponent) for v in x]
    m=mean(x); x=[v-m for v in x]; out=[]
    powers=[]
    for k in range(1,n//2+1):
        re=sum(v*cos(2*pi*k*j/n) for j,v in enumerate(x))
        im=-sum(v*sin(2*pi*k*j/n) for j,v in enumerate(x))
        powers.append((k/n,(re*re+im*im)/n))
    total=sum(p for _,p in powers) or 1.0
    for lo,hi in bands:
        p=sum(p for f,p in powers if lo<=f<hi or (hi==0.5 and f==0.5))
        out.append({"lo":lo,"hi":hi,"power_share":p/total})
    return out

def quadratic_variation(prices):
    """Realized path variation on finite positive contiguous prices (C20 REVIEW).

    Near unity, subtract prices before division: Sterbenz exact subtraction
    avoids rounding away or distorting small log returns. At extreme ratios,
    use log differences only far from unity, avoiding catastrophic cancellation
    and quotient overflow/underflow. Invalid observations refuse, not gap-bridge.
    The external SDK profile and resource admission remain caller-owned.
    """
    import math
    p=[float(v) for v in prices]
    if any(not math.isfinite(v) or v<=0.0 for v in p):
        raise ValueError('QV_FINITE_POSITIVE_PRICES_REQUIRED')
    if len(p)<2:return 0.0
    r=[]
    for a,b in zip(p,p[1:]):
        # QV squares the log return, so use the absolute return and an
        # identical arithmetic path in either direction. For close positive
        # binary64 prices the difference is exact (Sterbenz). A rounded
        # quotient near one, or subtraction of two rounded logs, loses bits.
        lo,hi=(a,b) if a<=b else (b,a)
        delta=hi-lo
        if delta<=lo:
            change=math.log1p(delta/lo)
        else:
            ratio=hi/lo
            change=math.log(ratio) if math.isfinite(ratio) else math.log(hi)-math.log(lo)
        if a != b and change == 0.0:
            raise ValueError('QV_LOG_RETURN_UNDERFLOW')
        r.append(change)
    result=math.fsum(v*v for v in r)
    if not math.isfinite(result):raise ValueError('QV_NONFINITE_RESULT')
    if result == 0.0 and any(v != 0.0 for v in r):
        raise ValueError('QV_RESULT_UNDERFLOW')
    return result
