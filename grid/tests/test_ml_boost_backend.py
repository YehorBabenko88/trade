from grid.ml_boost_backend import TabularBoostBackend
import pytest


def rows():
    return [
      {"features":{"a":1.0,"noise":"x"},"instrument_features":{"b":2},
       "target":{"ret":.1},"event_ts":i}
      for i in range(4)
    ]


def test_backend_requires_explicit_target():
    b=TabularBoostBackend("xgboost")
    with pytest.raises(ValueError,match="target_key"):
        b._xy(rows(),{})


def test_features_never_include_target():
    b=TabularBoostBackend("xgboost")
    X,y,names=b._xy(rows(),{"target_key":"ret"})
    assert names==["f.a","i.b"]
    assert y==[.1]*4
    assert all(len(x)==2 for x in X)


def test_non_numeric_target_fails_closed():
    r=rows();r[0]["target"]["ret"]="future"
    b=TabularBoostBackend("lightgbm")
    with pytest.raises(ValueError,match="non-numeric"):
        b._xy(r,{"target_key":"ret"})


def test_prediction_accepts_live_rows_without_future_labels():
    class Model:
        def predict(self, X):
            assert X == [[3.0, 4.0]]
            class Values(list):
                def tolist(self):
                    return list(self)
            return Values([.25])

    b = TabularBoostBackend("xgboost")
    bundle = {"model": Model(), "params": {"target_key": "ret"}, "feature_names": ["f.a", "i.b"]}
    assert b.predict(bundle, [{"features": {"a": 3.0}, "instrument_features": {"b": 4.0}}]) == [.25]


@pytest.mark.parametrize("pred", [[], [.1], [.1] * 5, [float("nan")] * 4, [float("inf")] * 4])
def test_evaluation_rejects_missing_extra_and_nonfinite_predictions(pred):
    b = TabularBoostBackend("xgboost")
    with pytest.raises(ValueError, match="prediction"):
        b.evaluate(rows(), pred, "ret")
