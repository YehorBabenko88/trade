from datetime import datetime,timedelta,timezone
from grid.ml_splits import walk_forward

def test_walk_forward_is_chronological_and_embargoed():
    a=datetime(2026,1,1,tzinfo=timezone.utc)
    rows=[{"event_ts":a+timedelta(hours=i)} for i in range(60)]
    folds=walk_forward(rows,folds=5,embargo_minutes=120)
    assert folds
    for train,valid in folds:
        assert max(x["event_ts"] for x in train) < min(x["event_ts"] for x in valid)-timedelta(minutes=120)

def test_walk_forward_never_randomly_mixes_future_into_train():
    a=datetime(2026,1,1,tzinfo=timezone.utc)
    rows=[{"event_ts":a+timedelta(minutes=i)} for i in range(100)]
    for train,valid in walk_forward(rows,folds=4,embargo_minutes=5):
        assert all(t["event_ts"]<valid[0]["event_ts"] for t in train)


def test_walk_forward_validates_the_latest_remainder_samples():
    a = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [{"event_ts": a + timedelta(hours=i)} for i in range(65)]
    folds = walk_forward(rows, folds=5, embargo_minutes=0)
    assert folds[-1][1][-1] == rows[-1]
    validated = [r for _, valid in folds for r in valid]
    assert validated == rows[65 // 6:]


def test_walk_forward_keeps_equal_timestamps_in_one_validation_period():
    a = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [{"event_ts": a + timedelta(hours=i // 3)} for i in range(65)]
    folds = walk_forward(rows, folds=5, embargo_minutes=0)
    for (_, earlier), (_, later) in zip(folds, folds[1:]):
        assert earlier[-1]["event_ts"] < later[0]["event_ts"]


def test_remote_bundle_training_uses_walk_forward_not_in_sample_evaluation():
    from pathlib import Path
    text=Path("grid/ml_compute_entry.py").read_text(encoding="utf-8")
    section=text[text.index("async def train_bundle"):]
    assert "folds=walk_forward(rows)" in section
    assert "backend.predict(fold_model,valid)" in section
    assert "backend.evaluate(valid,pred" in section
    assert "backend.predict(model,rows)" not in section
    assert '"validation":"walk_forward"' in section


def test_training_success_is_not_itself_a_passed_model_gate():
    from pathlib import Path
    text=Path("grid/ml_transport.py").read_text(encoding="utf-8")
    section=text[text.index("async def finalize_model"):]
    assert "VALUES($1,$2,'TRAIN',$3,$4::jsonb,false,$5)" in section


def test_final_production_promotion_requires_oos_and_robustness():
    from pathlib import Path
    text=Path("grid/ml_evaluation_pipeline.py").read_text(encoding="utf-8")
    section=text[text.index("async def promote_production"):]
    assert 'model["status"]!="ROBUSTNESS_PASSED"' in section
    assert 'for stage in ("OOS","ROBUSTNESS")' in section
    assert 'ev["passed"] is not True' in section
    assert 'ev["dataset_id"]!=model["dataset_id"]' in section
    assert "model feature version mismatch" in section
    assert "status='PRODUCTION'" in section


def test_robustness_gate_requires_all_execution_stress_scenarios():
    from pathlib import Path
    text=Path("grid/ml_evaluation_pipeline.py").read_text(encoding="utf-8")
    section=text[text.index("async def apply_evaluation_gate"):text.index("async def promote_production")]
    for name in ("fees_x1_5","slippage_x2","execution_delay","drop_10pct","combined"):
        assert name in section
    assert "min_stress_expectancy" in section
    assert "passed=all(" in section
