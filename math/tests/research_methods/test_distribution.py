"""Known distribution values, availability and prefix-only behaviour."""
import math
import random

import pytest

from math_research_methods import default_registry
from math_research_methods import typesys as T
from math_research_methods.engine import evaluate_plan


@pytest.mark.parametrize('name,extra,expected',[
    ('dist.skewness',{},0.0),
    ('dist.excess_kurtosis',{},-6*257/(5*255)),
    ('dist.quantile',{'q':0.25},-4.25),
    ('dist.downside_es',{'alpha':0.25},6.5),
])
def test_distribution_known_uniform_window(name,extra,expected):
    reg=default_registry()
    method=reg.get(name)
    assert method.at([list(range(-8,8))],method.resolve({'window':16,**extra}))==pytest.approx(expected)
    assert method.at([[None]+list(range(-7,8))],method.resolve({'window':16,**extra})) is None
    assert method.at([[1.0]*3],method.resolve({'window':16,**extra})) is None


def test_moment_scale_invariance_and_degenerate_window():
    reg=default_registry()
    xs=[0.0]*15+[16.0]
    for name in ('dist.skewness','dist.excess_kurtosis'):
        method=reg.get(name)
        p=method.resolve({'window':16})
        value=method.at([xs],p)
        assert value>3
        assert method.at([[x*1e100 for x in xs]],p)==pytest.approx(value)
        assert method.at([[2.0]*16],p) is None


@pytest.mark.parametrize('name',['spec.entropy','dist.skewness','dist.excess_kurtosis','dist.quantile','dist.downside_es'])
def test_adapter_features_are_prefix_causal_and_qualified(name):
    reg=default_registry()
    rng=random.Random(741)
    xs=[rng.gauss(0,10) for _ in range(240)]
    plan=reg.plan([name],{T.RETURN_SERIES:'bps'})
    a=evaluate_plan(reg.get,plan,{T.RETURN_SERIES:xs})
    changed=xs[:180]+[10000+math.sin(i) for i in range(60)]
    b=evaluate_plan(reg.get,plan,{T.RETURN_SERIES:changed})
    assert a[:180]==b[:180]
    assert any(v is not None for v in a)


def test_moments_match_optional_scipy_reference():
    stats=pytest.importorskip('scipy.stats')
    rng=random.Random(384)
    xs=[rng.gauss(0,5)**3 for _ in range(64)]
    reg=default_registry()
    for name,expected in [('dist.skewness',stats.skew(xs,bias=True)),
                          ('dist.excess_kurtosis',stats.kurtosis(xs,fisher=True,bias=True))]:
        method=reg.get(name)
        assert method.at([xs],method.resolve())==pytest.approx(float(expected),abs=1e-10)
