import math
import pytest
from math_research.mwi_offline.evaluation import fit, probabilities, paired_block_interval, run_evaluation
from math_research.mwi_offline.synthetic import generate
from math_research.mwi_offline.synthetic_evaluation import evaluate_synthetic


def test_invalid_temperature_rejected():
    rows = [{"label": "BREAKOUT", "baseline": [1.]}]
    model = fit(rows, "baseline")
    for temperature in (float("inf"), float("nan"), True, 0, -1):
        with pytest.raises(ValueError):
            probabilities(model, [1.], temperature)


def test_nonfinite_or_excessive_bootstrap_rejected():
    for values in ([float("nan")], [float("inf")], [True], [1e200], [1.]*257):
        with pytest.raises(ValueError):
            paired_block_interval(values, block=1)
    with pytest.raises(ValueError):
        paired_block_interval([1.], block=True)


def test_resource_and_identity_guards():
    with pytest.raises(ValueError):
        generate(n=10001)
    with pytest.raises(ValueError):
        run_evaluation([], 0)
    row = {"id":"a", "cutoff":0}
    with pytest.raises(ValueError, match="DUPLICATE_ID"):
        run_evaluation([row, dict(row)], 0)


def test_complete_synthetic_compute():
    result = evaluate_synthetic()
    assert result["scope"] == "SYNTHETIC_ONLY_NO_MARKET_EDGE_OR_RUNTIME_ADMISSION"
    assert result["execution_authority"] is False
    assert result["real_trading"] is False
    report = result["evaluation"]
    assert len(report["folds"]) == 3
    assert all(n > 0 for n in report["final"]["metrics"]["baseline"]["class_counts"].values())
    assert all(math.isfinite(report["final"]["metrics"][name]["log_loss"]) for name in ("baseline", "graph", "prior"))
    assert "synthetic metrics do not establish market edge" in report["limitations"]


def test_extreme_fit_and_prediction_refuse_fake_uniform():
    for value in (1e308, 1e200, -1e200, True):
        with pytest.raises(ValueError):
            fit([{"label":"BREAKOUT", "baseline":[value]}], "baseline")
    model = fit([{"label":"BREAKOUT", "baseline":[1.]}], "baseline")
    with pytest.raises(ValueError):
        probabilities(model, [1e308], 1e-308)
    model["weights"][0][0] = float("inf")
    with pytest.raises(ValueError):
        probabilities(model, [1.])


def test_invalid_temporal_intervals_and_cutoffs_refused():
    from math_research.mwi_offline.evaluation import split_at
    base = {"cutoff":15, "label_end":20, "label_available":20, "label":"BREAKOUT", "group_id":"a"}
    for changes in ({"label_end":1,"label_available":1}, {"cutoff":True}, {"label_available":19}, {"cutoff":-1}):
        with pytest.raises(ValueError):
            split_at([dict(base, **changes)], 10,30,40,0)
    for cuts in ((True,30,40,0),(10.,30,40,0),(10,30,40,True)):
        with pytest.raises(ValueError):
            split_at([base],*cuts)
