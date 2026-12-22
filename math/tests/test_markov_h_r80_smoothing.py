"""Finite normalized Markov probabilities across the existing three kernels."""
import math
import pytest
from math_research.markov_regime import MarkovRegimeModel
from math_research.conditional_markov import ConditionalMarkov
from math_research.event_conditioned_markov import EventConditionedMarkov


MODELS=(MarkovRegimeModel,ConditionalMarkov,EventConditionedMarkov)


@pytest.mark.parametrize('model',MODELS)
@pytest.mark.parametrize('alpha',[-0.25,float('nan'),float('inf'),float('-inf')])
def test_invalid_smoothing_refused(model,alpha):
    with pytest.raises(ValueError,match='finite and non-negative'):
        model(alpha=alpha)


def distribution(model,alpha):
    if model is MarkovRegimeModel:
        return model(alpha=alpha).fit(['A','B']).probabilities('A')
    if model is ConditionalMarkov:
        rows=[dict(event_ts=i,symbol='BTC',setup_type='POC',market_state=s)
              for i,s in enumerate(('A','B'))]
        return model(alpha=alpha,min_transitions=1).fit(rows).probabilities('BTC','POC','A')[0]
    rows=[dict(symbol='BTC',setup_type='POC',market_state='A',state_to='B')]
    return model(alpha=alpha,min_transitions=1).fit(rows).probabilities('BTC','POC','A')[0]


@pytest.mark.parametrize('model',MODELS)
@pytest.mark.parametrize('alpha,expected',[(0,{'A':0,'B':1}),
    (1,{'A':1/3,'B':2/3}),(1e308,{'A':.5,'B':.5})])
def test_normalized_smoothing(model,alpha,expected):
    p=distribution(model,alpha)
    assert all(math.isfinite(x) and 0<=x<=1 for x in p.values())
    assert math.fsum(p.values())==pytest.approx(1.0)
    assert p==pytest.approx(expected)
