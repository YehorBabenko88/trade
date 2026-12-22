"""math.backtest.v1 compute jobs: validation, routes, capability, node execution.

Node execution runs a FAKE Math CLI (tests/_compute_job_support.py) as a real
subprocess through the production runner; it proves Grid's side of the
process boundary, not Math's computation.
"""
import asyncio
import hashlib
import json
import os
import pathlib
import subprocess

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import grid.compute_jobs as cj
from grid.compute_history import canonical_json, history_from_rows, sha256_hex
from grid.ml_process_supervisor import ProcessLimitError
from _compute_job_support import (PYTHON, T0, fake_env, install_fake_math, request_body,
                                  sample_rows)


# ------------------------------------------------------------ validation

def test_valid_submission_is_copied_and_job_id_assigned():
    body = request_body(minutes=3)
    req = cj.build_request("abc-1", body)
    assert req["job_id"] == "abc-1" and "job_id" not in body


@pytest.mark.parametrize("change,code", [
    ({"job_id": "x"}, "JOB_ID_ASSIGNED_BY_GRID"),
    ({"schema": "math.backtest.job.v2"}, "UNSUPPORTED_SCHEMA"),
    ({"extra": 1}, "UNKNOWN_FIELD"),
    ({"strategy": {"id": "ok", "version": "1"}}, "INVALID_STRATEGY"),
    ({"strategy": {"id": "a b", "version": "1", "parameters": {}}}, "INVALID_STRATEGY"),
    ({"symbols": []}, "INVALID_SYMBOLS"),
    ({"symbols": ["BTCUSDT", "BTCUSDT"]}, "INVALID_SYMBOLS"),
    ({"symbols": ["../etc"]}, "INVALID_SYMBOLS"),
    ({"start_ms": T0 + 60_000, "end_ms": T0}, "INVALID_WINDOW"),
    ({"start_ms": True}, "INVALID_WINDOW"),
    ({"start_ms": T0 + 1}, "INVALID_WINDOW"),
    ({"end_ms": T0 + 10_000_000 * 60_000}, "INVALID_WINDOW"),
    ({"timeframe": "7m"}, "INVALID_TIMEFRAME"),
    ({"initial_capital": "-5"}, "INVALID_DECIMAL"),
    ({"initial_capital": 100}, "INVALID_DECIMAL"),
    ({"options": []}, "INVALID_OPTIONS"),
])
def test_invalid_submissions_are_refused(change, code):
    body = dict(request_body(), **change)
    with pytest.raises(cj.ComputeJobError) as e:
        cj.validate_submission(body)
    assert e.value.code == code


def test_missing_field_is_refused():
    body = request_body()
    del body["timeframe"]
    with pytest.raises(cj.ComputeJobError) as e:
        cj.validate_submission(body)
    assert e.value.code == "MISSING_FIELD"


# ----------------------------------------------------------------- routes

def _app(pool=None):
    def auth(token):
        if token != "secret":
            raise HTTPException(401, "bad grid token")

    async def node_auth(node_id, credential, token):
        auth(token)

    class NoPool:
        def __getattr__(self, name):
            raise AssertionError("database must not be touched")

    app = FastAPI()
    app.include_router(cj.build_router(lambda: pool or NoPool(), auth, node_auth, lambda: None))
    return TestClient(app)


@pytest.mark.parametrize("method,path", [
    ("get", "/compute/jobs?limit=5"), ("get", "/compute/jobs/0b7c1f0e-8a4c-4d8e-9a55-7a3b8f7d0c11"),
    ("post", "/compute/jobs"), ("post", "/compute/jobs/0b7c1f0e-8a4c-4d8e-9a55-7a3b8f7d0c11/cancel"),
    ("get", "/compute/jobs/0b7c1f0e-8a4c-4d8e-9a55-7a3b8f7d0c11/result"),
    ("get", "/ml/jobs/0b7c1f0e-8a4c-4d8e-9a55-7a3b8f7d0c11/math/history/BTCUSDT?node_id=n&lease_generation=1"),
])
def test_routes_require_token(method, path):
    client = _app()
    kwargs = {"json": request_body()} if method == "post" else {}
    assert getattr(client, method)(path, **kwargs).status_code == 401
    assert getattr(client, method)(path, headers={"x-grid-token": "wrong"}, **kwargs).status_code == 401


def test_post_validation_errors_are_400_with_code_before_any_db_write():
    client = _app()
    h = {"x-grid-token": "secret"}
    r = client.post("/compute/jobs", headers=h, json=dict(request_body(), symbols=[]))
    assert r.status_code == 400 and r.json()["detail"]["code"] == "INVALID_SYMBOLS"
    r = client.post("/compute/jobs", headers=h, content=b"{not json")
    assert r.status_code == 400 and r.json()["detail"]["code"] == "INVALID_JSON"
    r = client.post("/compute/jobs", headers=h, json=dict(request_body(), job_id="mine"))
    assert r.json()["detail"]["code"] == "JOB_ID_ASSIGNED_BY_GRID"


def test_unknown_job_ids_are_404_without_db_lookup_for_malformed_ids():
    client = _app()
    h = {"x-grid-token": "secret"}
    assert client.get("/compute/jobs/not-a-uuid", headers=h).status_code == 404
    assert client.post("/compute/jobs/not-a-uuid/cancel", headers=h).status_code == 404
    assert client.get("/compute/jobs/not-a-uuid/result", headers=h).status_code == 404


def test_coordinator_mounts_compute_routes_and_branches_finalize():
    src = pathlib.Path("grid/coordinator.py").read_text(encoding="utf-8")
    assert "app.include_router(compute_jobs.build_router(" in src
    assert "compute_jobs.is_compute_job(db.pool,job_id)" in src
    # Candidate lineage records the bundle's own producer (Math or legacy Strattester).
    assert '"handoff_source":str(payload.get("source") or "strattester")' in src
    assert '"handoff_source":"strattester"' not in src


# ------------------------------------------------------------- capability

def test_capability_probe_and_dispatch_filter(tmp_path, monkeypatch):
    # A dedicated interpreter without Math, independent of whether the test
    # environment itself has the real Math wheel installed.
    env_dir = tmp_path / "nomath"
    subprocess.run([PYTHON, "-m", "venv", "--without-pip", str(env_dir)], check=True)
    bare = str(env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    assert cj.probe_math_runtime(bare) is False  # no Math package here
    fake = tmp_path / "fake"
    fake.mkdir()
    install_fake_math(fake)
    monkeypatch.setenv("PYTHONPATH", str(fake))
    assert cj.probe_math_runtime(bare) is True
    monkeypatch.setattr(cj.settings, "math_python", bare)
    status = cj.math_runtime_status()
    assert status == {"ready": True, "entry": "math_backtest", "job_types": ["math.backtest.v1"]}
    assert cj.node_has_math_runtime({"math_runtime": status})
    assert not cj.node_has_math_runtime({"math_runtime": {"ready": "yes"}})
    assert not cj.node_has_math_runtime({"ml_runtime_ready": True})


def test_heartbeat_snapshot_advertises_math_runtime():
    from grid import resources
    snap = resources.snapshot()
    assert set(snap["math_runtime"]) == {"ready", "entry", "job_types"}
    src = pathlib.Path("grid/worker.py").read_text(encoding="utf-8")
    assert "ml_runtime_ready() or await asyncio.to_thread(probe_math_runtime)" in src


def test_dispatcher_places_math_jobs_only_on_math_nodes():
    from grid.ml_dispatcher import MLDispatcher, WORKLOAD_DEFAULTS
    assert WORKLOAD_DEFAULTS["math.backtest.v1"] == cj.WORKLOAD
    node = {"cpu_pct": 5, "ram_available": 64 * 1024 ** 3, "disk_free": 500 * 1024 ** 3,
            "cpu_count": 16, "pressure_state": "NORMAL", "disk_pressure_state": "NORMAL"}
    nodes = {"plain": dict(node, ml_runtime_ready=True),
             "mathbox": dict(node, cpu_pct=60, math_runtime={"ready": True})}
    job = {"id": "j1", "job_type": "math.backtest.v1", "payload": json.dumps(dict(cj.WORKLOAD))}
    updates = []

    class Conn:
        async def execute(self, sql, *args):
            if sql.startswith("UPDATE ml_jobs"):
                updates.append(args)
            return "UPDATE 1"

        async def fetchval(self, sql, *args):
            return 0

        async def fetch(self, sql, *args):
            if "FROM ml_resource_reservations" in sql:
                return []
            return [] if updates else [job]

        def transaction(self):
            return Ctx(self)

    class Ctx:
        def __init__(self, v): self.v = v
        async def __aenter__(self): return self.v
        async def __aexit__(self, *a): return False

    class Pool:
        def acquire(self): return Ctx(Conn())

    async def provider():
        return nodes

    out = asyncio.run(MLDispatcher(Pool(), provider)(4))
    assert [d["node_id"] for d in out] == ["mathbox"]
    nodes.pop("mathbox")
    updates.clear()
    assert asyncio.run(MLDispatcher(Pool(), provider)(4)) == []


# --------------------------------------------------------- node execution

def _job(strategy="ok", symbols=("BTCUSDT",), minutes=3, **payload):
    jid = "6f1d2c3b-0000-4000-8000-00000000000" + str(len(symbols))
    req = cj.build_request(jid, request_body(strategy, symbols, minutes))
    return {"id": jid, "job_type": cj.JOB_TYPE, "lease_generation": 1, "lease_owner": "n1",
            "payload": json.dumps(dict(cj.WORKLOAD, request=req, **payload))}


def _history(symbol, minutes=3):
    o, t, d = sample_rows(symbol, minutes)
    return canonical_json(history_from_rows(symbol, T0, T0 + (minutes - 1) * 60_000, o, t, d))


async def _fetch(symbol):
    return _history(symbol)


async def _direct(work):
    return await work()


def _run(tmp_path, job, lease_runner=_direct, fetch=_fetch, marker=None):
    root = install_fake_math(tmp_path / "fake")
    ws = tmp_path / "ws"
    return asyncio.run(cj.run_math_job(job, fetch, lease_runner, python=PYTHON, workspace_root=ws,
                                       env=fake_env(root, marker))), ws


def test_worker_runs_math_cli_with_contract_argv_and_private_dir(tmp_path):
    marker = tmp_path / "calls.jsonl"
    job = _job(symbols=("BTCUSDT", "ETHUSDT"))
    (data, result), ws = _run(tmp_path, job, marker=marker)
    req = cj.job_request(job)
    assert result["status"] == "COMPLETED" and result["job_id"] == req["job_id"]
    assert result["request_sha256"] == sha256_hex(canonical_json(req))
    assert result["history_sha256"] == {s: sha256_hex(_history(s)) for s in ("BTCUSDT", "ETHUSDT")}
    assert data == canonical_json(result)
    call = json.loads(marker.read_text().splitlines()[0])
    wd = pathlib.Path(call["cwd"])
    assert wd.parent == ws and wd.name.startswith("job-math-")
    assert call["argv"] == ["run-job", "--request", str(wd / "request.json"),
                            "--history-dir", str(wd / "history"), "--result", str(wd / "result.json")]
    assert list(ws.iterdir()) == []  # private job dir removed afterwards
    assert cj.math_argv("py", "/w")[:4] == ["py", "-m", "math_backtest", "run-job"]


def test_math_refusal_exit_2_is_a_failed_result_not_a_crash(tmp_path):
    (data, result), _ = _run(tmp_path, _job("refuse"))
    assert result["status"] == "FAILED" and result["error"] == "UNKNOWN_STRATEGY"


@pytest.mark.parametrize("strategy,code", [("authority", "RESULT_INVALID"), ("badsha", "RESULT_INVALID")])
def test_contract_breaking_results_are_rejected(tmp_path, strategy, code):
    with pytest.raises(cj.ComputeJobError) as e:
        _run(tmp_path, _job(strategy))
    assert e.value.code == code


def test_math_crash_raises_for_lease_retry(tmp_path):
    with pytest.raises(RuntimeError, match="exited 3"):
        _run(tmp_path, _job("crash"))
    assert list((tmp_path / "ws").iterdir()) == []


def test_timeout_kills_math_and_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(cj.settings, "math_job_timeout_seconds", 1)
    loop_started = []

    async def timed(work):
        loop_started.append(asyncio.get_running_loop().time())
        return await work()

    with pytest.raises(ProcessLimitError, match="timeout"):
        _run(tmp_path, _job("sleep"), lease_runner=timed)
    assert list((tmp_path / "ws").iterdir()) == []


class FakeClient:
    def __init__(self, lose_after=None):
        self.renewals = 0
        self.lose_after = lose_after
        self.uploaded = None
        self.finalized = None

    async def renew(self, job):
        self.renewals += 1
        if self.lose_after is not None and self.renewals > self.lose_after:
            return None
        return {"ok": True}

    async def math_history(self, job, symbol):
        return _history(symbol)

    async def artifact(self, job, data, sha):
        assert hashlib.sha256(data).hexdigest() == sha
        self.uploaded = data
        return {"artifact_id": "a1", "sha256": sha}

    async def finalize(self, job, artifact_id, metrics):
        self.finalized = (artifact_id, metrics)
        return {"status": "done"}


def test_lease_is_renewed_while_math_runs_and_result_uploaded(tmp_path, monkeypatch):
    root = install_fake_math(tmp_path / "fake")
    client = FakeClient()
    job = _job("slow")
    out = asyncio.run(cj.execute_remote_math_job(client, job, python=PYTHON,
                                                 workspace_root=tmp_path / "ws", renew_every=0.05,
                                                 env=fake_env(root)))
    assert out == {"status": "done"}
    assert client.renewals >= 3  # several while Math runs, one before upload
    assert json.loads(client.uploaded)["status"] == "COMPLETED"
    assert client.finalized == ("a1", {"result_sha256": sha256_hex(client.uploaded)})


def test_lost_lease_terminates_running_math(tmp_path):
    root = install_fake_math(tmp_path / "fake")
    client = FakeClient(lose_after=1)
    job = _job("sleep")
    with pytest.raises(RuntimeError, match="lease lost"):
        asyncio.run(cj.execute_remote_math_job(client, job, python=PYTHON,
                                               workspace_root=tmp_path / "ws", renew_every=0.1,
                                               env=fake_env(root)))
    assert client.uploaded is None and client.finalized is None


def test_agent_dispatches_math_job_type(monkeypatch):
    import grid.ml_agent_worker as agent
    seen = []

    async def fake(client, job):
        seen.append(job["job_type"])
        return {"ok": True}

    monkeypatch.setattr(agent, "execute_remote_math_job", fake)
    assert asyncio.run(agent.execute_remote_job(object(), {"job_type": cj.JOB_TYPE})) == {"ok": True}
    with pytest.raises(ValueError):
        asyncio.run(agent.execute_remote_job(object(), {"job_type": "dataset"}))
    assert seen == [cj.JOB_TYPE]


def test_history_is_checked_before_math_runs(tmp_path):
    async def wrong(symbol):
        return _history("ETHUSDT")

    with pytest.raises(cj.ComputeJobError) as e:
        _run(tmp_path, _job(), fetch=wrong)
    assert e.value.code == "HISTORY_INVALID"

    async def lost(symbol):
        return None

    with pytest.raises(RuntimeError, match="lease lost"):
        _run(tmp_path, _job(), fetch=lost)


class _InertThread:
    started = 0

    def __init__(self, *a, **k):
        pass

    def start(self):
        _InertThread.started += 1


class _FailingThread(_InertThread):
    def start(self):
        raise RuntimeError("can't start new thread")


@pytest.mark.parametrize("running,thread", [(False, _InertThread), (True, _InertThread),
                                            (False, _FailingThread)],
                         ids=["expired_refresh_pending", "expired_already_refreshing",
                              "expired_thread_start_error"])
def test_expired_readiness_is_fail_closed(monkeypatch, running, thread):
    clock = [1000.0]
    monkeypatch.setattr(cj.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cj.threading, "Thread", thread)
    monkeypatch.setattr(cj.settings, "math_python", "/opt/math/python")
    monkeypatch.setitem(cj._PROBE, "at", 1000.0)
    monkeypatch.setitem(cj._PROBE, "ready", True)
    monkeypatch.setitem(cj._PROBE, "running", running)
    monkeypatch.setitem(cj._PROBE, "python", "/opt/math/python")
    assert cj.math_runtime_status()["ready"] is True              # fresh
    clock[0] += cj.PROBE_TTL_SECONDS + 1                          # refresh due, inside grace
    assert cj.math_runtime_status()["ready"] is True
    clock[0] += cj.PROBE_GRACE_SECONDS                            # past TTL + grace
    status = cj.math_runtime_status()
    assert status["ready"] is False
    assert not cj.node_has_math_runtime({"math_runtime": status})


def test_finalizer_requires_pinned_history_manifest():
    good = {"BTCUSDT": "a" * 64}
    assert cj.history_manifest({"payload": {"request": {}, "history_manifest": good}}) == good
    assert cj.history_manifest({"payload": {"request": {}}}) == {}
    for bad in ({"BTCUSDT": "zz"}, ["x"], {"BTCUSDT": None}):
        with pytest.raises(cj.ComputeJobError):
            cj.history_manifest({"payload": {"request": {}, "history_manifest": bad}})


def test_generic_workers_lease_math_compute_jobs():
    from grid import ml_worker_protocol as proto
    assert set(cj.COMPUTE_JOB_TYPES) <= set(proto.ACCEPTABLE_JOB_TYPES)
    assert set(cj.COMPUTE_JOB_TYPES) <= set(proto.GENERIC_WORKER_JOB_TYPES)
    for path in ("grid/ml_compute_worker.py", "grid/ml_transport.py"):
        src = pathlib.Path(path).read_text(encoding="utf-8")
        assert "accept_assigned_job(pool,node_id,job_types=GENERIC_WORKER_JOB_TYPES)" in src, path


def test_history_transfer_runs_under_lease_supervision(tmp_path):
    """Every history fetch happens inside lease_runner (renewed and cancellable)."""
    supervised = []
    fetched = []

    async def runner(work):
        supervised.append(True)
        try:
            return await work()
        finally:
            supervised.pop()

    async def fetch(symbol):
        fetched.append((symbol, bool(supervised)))
        return _history(symbol)

    (data, result), _ = _run(tmp_path, _job(symbols=("BTCUSDT", "ETHUSDT")), lease_runner=runner, fetch=fetch)
    assert result["status"] == "COMPLETED"
    assert fetched == [("BTCUSDT", True), ("ETHUSDT", True)]


def test_lease_lost_during_history_transfer_never_starts_math(tmp_path):
    marker = tmp_path / "calls.jsonl"

    async def fetch(symbol):
        return None if symbol == "ETHUSDT" else _history(symbol)

    with pytest.raises(RuntimeError, match="history transfer"):
        _run(tmp_path, _job(symbols=("BTCUSDT", "ETHUSDT")), fetch=fetch, marker=marker)
    assert not marker.exists()
    assert list((tmp_path / "ws").iterdir()) == []


def test_oversized_result_is_refused_without_an_unbounded_read(tmp_path, monkeypatch):
    monkeypatch.setattr(cj, "MAX_RESULT_BYTES", 64, raising=False)
    with pytest.raises(cj.ComputeJobError) as e:
        _run(tmp_path, _job())
    assert e.value.code == "RESULT_INVALID"
