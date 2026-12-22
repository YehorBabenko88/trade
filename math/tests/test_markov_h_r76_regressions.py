"""Math H: scope cardinality, fold replacement and unsmoothed rows."""
import pytest
from math_research.conditional_markov import ConditionalMarkov
from math_research.event_conditioned_markov import EventConditionedMarkov
from math_research.markov_regime import MarkovRegimeModel


@pytest.mark.parametrize("scope,expected", [({}, 1), ({"symbol": "BTC"}, 2),
    ({"setup_type": "POC"}, 2), ({"symbol": "*", "setup_type": "*"}, 1),
    ({"symbol": "BTC", "setup_type": "POC"}, 4)])
def test_conditional_scope_counts_once_per_row(scope, expected):
    rows = [dict(scope, event_ts=i, market_state=s) for i, s in enumerate(("A", "B"))]
    model = ConditionalMarkov(min_transitions=1).fit(rows)
    assert len(model.models) == expected
    assert set(model.sizes.values()) == {1}
    for key, fitted in model.models.items():
        assert dict(fitted.counts["A"]) == {"B": 1}, key
        assert fitted.probabilities("A") == pytest.approx({"A": 1/3, "B": 2/3})


@pytest.mark.parametrize("scope,expected", [({}, 1), ({"symbol": "BTC"}, 2),
    ({"setup_type": "POC"}, 2), ({"symbol": "*", "setup_type": "*"}, 1),
    ({"symbol": "BTC", "setup_type": "POC"}, 4)])
def test_event_scope_counts_once_per_row(scope, expected):
    model = EventConditionedMarkov(min_transitions=1).fit([
        dict(scope, market_state="A", state_to="B")])
    assert len(model.totals) == expected
    assert set(model.totals.values()) == {1}
    for key, row in model.counts.items():
        assert dict(row) == {"B": 1}, key
    probabilities, meta = model.probabilities("*", "*", "A")
    assert meta["transitions"] == 1
    assert probabilities == pytest.approx({"A": 1/3, "B": 2/3})


def test_conditional_refit_removes_previous_fold_and_empty_refit_clears_all():
    def rows(symbol, states):
        return [dict(symbol=symbol, setup_type="POC", event_ts=i, market_state=s)
                for i, s in enumerate(states)]
    model = ConditionalMarkov(min_transitions=1).fit(rows("BTC", ("A", "B", "A")))
    model.fit(rows("ETH", ("C", "D")))
    assert all("BTC" not in key for key in model.models)
    assert set(model.models) == set(model.sizes)
    probabilities, meta = model.probabilities("BTC", "POC", "A")
    assert meta["scope"] == ("*", "POC")
    assert set(probabilities) == {"C", "D"}
    model.fit([])
    assert model.models == model.sizes == {}
    assert model.probabilities("ETH", "POC", "C")[0] == {}


def test_unsmoothed_missing_row_has_no_estimate():
    model = MarkovRegimeModel(alpha=0).fit(["A", "B"])
    assert model.probabilities("A") == {"A": 0.0, "B": 1.0}
    assert model.probabilities("B") == {}
    assert model.probabilities("UNKNOWN") == {}
    assert model.transition_probability("B", "A") == 0.0


def test_positive_smoothing_missing_row_remains_uniform():
    model = MarkovRegimeModel(alpha=1).fit(["A", "B"])
    assert model.probabilities("B") == {"A": .5, "B": .5}


def test_event_incremental_fit_preserved():
    row = dict(symbol="BTC", setup_type="POC", market_state="A", state_to="B")
    model = EventConditionedMarkov(min_transitions=1).fit([row]).fit([row])
    assert model.probabilities("BTC", "POC", "A")[1]["transitions"] == 2
