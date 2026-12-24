"""math.experiment.v1 compute jobs: validation, capability advertisement,
result contract and the run-experiment argv (no database)."""
import hashlib
import json

import pytest

import grid.compute_jobs as cj


def body(**kw):
    out = {"schema": "math.experiment.job.v1", "spec": {"data": {"timeframe": "5m"}}, "symbols": ["BTCUSDT"],
           "evaluate": ["BTCUSDT"], "start_ms": 1_767_225_600_000, "end_ms": 1_767_225_600_000 + 59 * 60_000,
           "timeframe": "5m", "protocol": {"folds": 4, "fold_index": 1}, "prior_attempts": 0}
    out.update(kw)
    return out


def test_experiment_submission_validation():
    assert cj.validate_any_submission(body())[0] == cj.EXPERIMENT_JOB_TYPE
    for bad, code in ((body(job_id="x"), "JOB_ID_ASSIGNED_BY_GRID"),
                      (body(extra=1), "UNKNOWN_FIELD"),
                      (body(evaluate=["ETHUSDT"]), "INVALID_SYMBOLS"),
                      (body(protocol={"reveal_holdout": True}), "HOLDOUT_SEALED"),
                      (body(protocol={"reveal_holdout": False}), "HOLDOUT_SEALED"),
                      (body(timeframe="2m"), "INVALID_TIMEFRAME"),
                      (body(end_ms=1_767_225_600_000), "INVALID_WINDOW"),
                      (body(start_ms=1_767_225_600_001), "INVALID_WINDOW"),
                      (body(regimes={"ETHUSDT": []}), "INVALID_REQUEST"),
                      (body(prior_attempts=-1), "INVALID_REQUEST")):
        with pytest.raises(cj.ComputeJobError) as exc:
            cj.validate_experiment_submission(bad)
        assert exc.value.code == code, bad
    assert cj.validate_any_submission(dict(body(), regimes={"BTCUSDT": [{"t": 0, "label": "x"}]}))
    # A backtest body still goes through the unchanged backtest validator.
    with pytest.raises(cj.ComputeJobError):
        cj.validate_any_submission({"schema": "math.backtest.job.v1"})


def test_job_request_matches_job_type():
    request = dict(body(), job_id="00000000-0000-0000-0000-000000000001")
    job = {"id": request["job_id"], "job_type": cj.EXPERIMENT_JOB_TYPE, "payload": json.dumps({"request": request})}
    assert cj.job_request(job) == request
    with pytest.raises(cj.ComputeJobError, match="job type"):
        cj.job_request(dict(job, job_type=cj.JOB_TYPE))


def test_runtime_advertises_experiment_type_only_when_probed(monkeypatch):
    monkeypatch.setattr(cj.settings, "math_python", "py-test")
    with cj._PROBE_LOCK:
        cj._PROBE.update(at=cj.time.monotonic(), ready=True, running=False, python="py-test", experiment=False)
    assert cj.math_runtime_status()["job_types"] == ["math.backtest.v1"]
    with cj._PROBE_LOCK:
        cj._PROBE.update(experiment=True)
    status = cj.math_runtime_status()
    assert status["job_types"] == ["math.backtest.v1", "math.experiment.v1"]
    assert cj.node_has_math_runtime({"math_runtime": status}, cj.EXPERIMENT_JOB_TYPE)
    old = {"math_runtime": {"ready": True, "job_types": ["math.backtest.v1"]}}
    assert cj.node_has_math_runtime(old) and not cj.node_has_math_runtime(old, cj.EXPERIMENT_JOB_TYPE)
    with cj._PROBE_LOCK:
        cj._PROBE.update(at=0.0, ready=False, python=None, experiment=False)


def test_experiment_argv_and_result_contract(tmp_path):
    assert cj.math_argv("py", tmp_path, cj.EXPERIMENT_JOB_TYPE)[3] == "run-experiment"
    assert cj.math_argv("py", tmp_path)[3] == "run-job"
    request = dict(body(), job_id="j-1")
    digest = hashlib.sha256(cj.canonical_json(request)).hexdigest()
    result = {"schema": "math.experiment.job.result.v1", "job_id": "j-1", "status": "COMPLETED", "error": None,
              "request_sha256": digest, "history_sha256": {"BTCUSDT": "a" * 64}, "metrics": {"partial": True},
              "trades": 3, "math_version": "0.1.2", "execution_authority": False, "trading_authorized": False}
    assert cj.validate_result(json.dumps(result), request)["trades"] == 3
    with pytest.raises(cj.ComputeJobError, match="schema"):
        cj.validate_result(json.dumps(dict(result, schema="math.backtest.result.v1")), request)
    with pytest.raises(cj.ComputeJobError, match="authority"):
        cj.validate_result(json.dumps(dict(result, trading_authorized=True)), request)


def test_unknown_job_type_is_refused():
    import asyncio
    with pytest.raises(cj.ComputeJobError, match="UNSUPPORTED_JOB"):
        asyncio.run(cj.run_math_job({"job_type": "math.other.v1"}, None, None))
