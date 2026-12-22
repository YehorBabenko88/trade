"""Math T #162: extend the existing Grid PG fixture across real HTTP/CLI boundaries.

Opt-in only: set MATH_T_E2E_DISPOSABLE_DSN to an explicitly authorized disposable
PostgreSQL database, and MATH_T_E2E_MATH_PYTHON / MATH_T_E2E_TERMINAN_PYTHON to
the Python executables of the separately installed, exact-cohort wheels.
Never use a production DSN. No foreign-package imports in the Grid process.
This is simulated worker loss, not physical PCs, browser or full coordinator
remote-agent upload acceptance. The Grid compute router is real; its test
authentication is deliberately scoped to loopback. The existing Grid fixture
creates a fake Math directory, but this test never executes or exposes it.
"""
import asyncio
import hashlib
import json
import os
import pathlib
import socket
from contextlib import asynccontextmanager

import pytest

from _compute_job_support import request_body
from _math_t_runtime_provenance import verify_runtime_pair
from test_two_node_loss_compute_jobs_postgres import (
    Grid, NODE, _lease_and_fetch_then_expire,
)

ENV_KEYS = (
    "MATH_T_E2E_DISPOSABLE_DSN",
    "MATH_T_E2E_MATH_PYTHON",
    "MATH_T_E2E_TERMINAN_PYTHON",
)
# Test-only loopback credentials, never production credentials.
GRID_TOKEN = "math-t-loopback-test-grid"
OPERATOR = "math-t-loopback-test-operator"

def _inputs():
    values = [os.environ.get(k) for k in ENV_KEYS]
    if not any(values):
        pytest.skip("explicit Math T disposable cohort not configured")
    assert all(values), "all three Math T cohort inputs are required"
    dsn, math, terminan = values
    for exe in (math, terminan):
        assert pathlib.Path(exe).is_absolute() and pathlib.Path(exe).is_file()
    assert os.path.normcase(math) != os.path.normcase(terminan)
    verify_runtime_pair(math, terminan, _child_env(), pathlib.Path(math).parent)
    return dsn, math, terminan

def _child_env():
    # No inherited Grid/DB credentials or fake-Math PYTHONPATH.
    keep = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR",
            "LANG", "LC_ALL", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
    return {**{k: os.environ[k] for k in keep if k in os.environ},
            "PYTHONNOUSERSITE": "1"}

@asynccontextmanager
async def _grid_http(g):
    import uvicorn
    from fastapi import FastAPI, HTTPException
    from grid.compute_jobs import build_router

    def auth(token):
        if token != GRID_TOKEN:
            raise HTTPException(401, "bad test token")

    async def node_auth(node_id, credential, token):
        # This lane does not qualify remote node authentication.
        raise HTTPException(403, "remote worker not in this test lane")

    app = FastAPI()
    app.include_router(build_router(lambda: g.pool, auth, node_auth, lambda: g.store))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(200):
            if server.started:
                break
            if task.done():
                await task
                raise AssertionError("Grid HTTP exited before startup")
            await asyncio.sleep(.05)
        else:
            raise AssertionError("Grid HTTP did not start")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, 10)
        finally:
            sock.close()

@asynccontextmanager
async def _terminan_http(python, grid_url, root):
    root.mkdir()
    # Invoke the installed Terminan HTTP handler in its own interpreter; use
    # an OS-assigned port instead of the default 8765. No FakeGrid server.
    code = ("from http.server import ThreadingHTTPServer; "
            "from terminan.server import Handler; "
            "s=ThreadingHTTPServer(('127.0.0.1',0),Handler); "
            "print(s.server_port,flush=True); s.serve_forever()")
    env = {**_child_env(), "TERMINAN_GRID_URL": grid_url,
           "TERMINAN_GRID_TOKEN": GRID_TOKEN, "TERMINAN_CONTROL_TOKEN": OPERATOR,
           "TERMINAN_STATE_DIR": str(root)}
    with (root / "stderr.log").open("wb") as err:
        proc = await asyncio.create_subprocess_exec(
            python, "-I", "-c", code, cwd=str(root), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=err)
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), 15)
            assert line.strip().isdigit(), "Terminan startup failed; see stderr.log"
            port = int(line)
            assert 0 < port < 65536
            yield f"http://127.0.0.1:{port}"
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()

async def _read_json(client, path):
    r = await client.get(path)
    assert r.status_code == 200, (path, r.status_code, r.text)
    return r.json()

async def _scenario(tmp_path, math, terminan):
    import httpx
    import grid.compute_jobs as cj
    from grid.ml_worker_protocol import accept_assigned_job

    body = request_body("legacy_grid")
    body["strategy"]["version"] = "1.0"
    projection_gaps = []
    baseline = None
    async with Grid(tmp_path) as g, _grid_http(g) as grid_url:
        async with _terminan_http(terminan, grid_url, tmp_path / "terminal") as term_url:
            headers = {"Origin": term_url, "X-Terminan-Control": "1",
                       "X-Terminan-Operator-Token": OPERATOR, "Sec-Fetch-Site": "same-origin"}
            async with httpx.AsyncClient(base_url=term_url, timeout=20, trust_env=False) as t, \
                       httpx.AsyncClient(base_url=grid_url, timeout=20, trust_env=False,
                                         headers={"x-grid-token": GRID_TOKEN}) as grid:
                for losses in (0, 1, 2):
                    nodes = ("pc-a", "pc-b", "pc-c")
                    g.alive = {n: dict(NODE, cpu_pct=1.0 + 20*i)
                               for i, n in enumerate(nodes)}
                    r = await t.post("/api/control/jobs", json=body, headers=headers)
                    assert r.status_code == 200, r.text
                    job_id = r.json()["job_id"]
                    path = f"/compute/jobs/{job_id}"
                    pending = await _read_json(grid, path)
                    assert pending["status"] == "queued" and not pending["result_available"]
                    assert (await grid.get(path + "/result")).status_code == 409
                    pending_t = await _read_json(t, "/api" + path)
                    assert pending_t["state"] == "OK"
                    if pending_t["data"].get("result_available") is not False:
                        projection_gaps.append((losses, "pending availability"))
                    assert [d["node_id"] for d in await g.control_tick()] == [nodes[0]]
                    stale, pinned = [], None
                    for i in range(losses):
                        old, sha = await _lease_and_fetch_then_expire(g, nodes[i])
                        stale.append((nodes[i], old["lease_generation"]))
                        assert pinned is None or sha == pinned
                        pinned = sha
                        assert [d["node_id"] for d in await g.dispatch_until_assigned()] == [nodes[i+1]]
                    survivor = nodes[losses]
                    job = await accept_assigned_job(g.pool, survivor, lease_seconds=120,
                                                    job_types=cj.COMPUTE_JOB_TYPES)
                    assert job is not None
                    final = await cj.execute_local_math_job(
                        g.pool, job, survivor, g.store, python=math,
                        workspace_root=tmp_path / "real-math", env=_child_env())
                    assert final["status"] == "done" and final["result_status"] == "COMPLETED"
                    for node, generation in stale:
                        assert await cj.history_for_lease(g.pool, job_id, node, generation, "BTCUSDT") is None
                    actual = await _read_json(grid, path)
                    assert (actual["status"], actual["node_id"], actual["attempts"],
                            actual["result_available"]) == ("done", survivor, losses+1, True)
                    raw = await grid.get(path + "/result")
                    assert raw.status_code == 200
                    assert hashlib.sha256(raw.content).hexdigest() == raw.headers["x-content-sha256"]
                    assert (await grid.get(path + "/result")).content == raw.content
                    doc = raw.json()
                    assert doc["schema"] == "math.backtest.result.v1"
                    assert doc["job_id"] == job_id and doc["status"] == "COMPLETED"
                    assert doc["execution_authority"] is False and doc["trading_authorized"] is False
                    assert doc["request_sha256"] == hashlib.sha256(cj.canonical_json(actual["request"])).hexdigest()
                    assert set(doc["history_sha256"]) == {"BTCUSDT"}
                    if pinned is not None:
                        assert doc["history_sha256"]["BTCUSDT"] == pinned
                    assert "BTCUSDT" in doc["metrics"]["per_symbol"]
                    semantic = (doc["metrics"], doc["trades"], doc["history_sha256"])
                    if baseline is None:
                        baseline = semantic
                    else:
                        assert semantic == baseline
                    count = await g.pool.fetchval(
                        "SELECT count(*) FROM ml_artifacts WHERE owner_job=$1 "
                        "AND status='ACTIVE' AND artifact_type=$2",
                        job["id"], cj.RESULT_ARTIFACT_TYPE)
                    assert count == 1
                    detail = await _read_json(t, "/api" + path)
                    listing = await _read_json(t, "/api/compute/jobs")
                    result = await _read_json(t, "/api" + path + "/result")
                    assert detail["state"] == listing["state"] == result["state"] == "OK"
                    listed = next(j for j in listing["data"] if j["job_id"] == job_id)
                    for view in (detail["data"], listed):
                        assert (view["job_id"], view["status"], view["node_id"], view["attempts"]) == (
                            job_id, "done", survivor, losses+1)
                        if view.get("result_available") is not True:
                            projection_gaps.append((losses, "completed availability"))
                    shown = result["data"]
                    for key in ("schema", "job_id", "status", "request_sha256",
                                "history_sha256", "trades", "execution_authority", "trading_authorized"):
                        assert shown[key] == doc[key], key
                    if shown["metrics"] != doc["metrics"]:
                        projection_gaps.append((losses, "producer metrics"))
    assert not projection_gaps, projection_gaps

def test_math_t_real_cli_http_zero_one_two_worker_losses(tmp_path, monkeypatch):
    dsn, math, terminan = _inputs()
    monkeypatch.setenv("POSTGRES_DSN", dsn)
    asyncio.run(_scenario(tmp_path, math, terminan))


async def _terminal_outcomes(tmp_path, math, terminan):
    """Distinguish rejected control, pending, cancelled, and real Math refusal."""
    import httpx
    import grid.compute_jobs as cj
    from grid.ml_worker_protocol import accept_assigned_job

    body = request_body("legacy_grid")
    body["strategy"]["version"] = "1.0"
    async with Grid(tmp_path) as g, _grid_http(g) as grid_url:
        async with _terminan_http(terminan, grid_url, tmp_path / "terminal") as term_url:
            headers = {"Origin": term_url, "X-Terminan-Control": "1",
                       "X-Terminan-Operator-Token": OPERATOR, "Sec-Fetch-Site": "same-origin"}
            async with httpx.AsyncClient(base_url=term_url, timeout=20, trust_env=False) as t, \
                       httpx.AsyncClient(base_url=grid_url, timeout=20, trust_env=False,
                                         headers={"x-grid-token": GRID_TOKEN}) as grid:
                # The operator boundary must refuse before creating a Grid job.
                before = await _read_json(grid, "/compute/jobs")
                wrong = {**headers, "X-Terminan-Operator-Token": "invalid-operator-token"}
                denied = await t.post("/api/control/jobs", json=body, headers=wrong)
                assert denied.status_code == 401
                assert denied.json()["error"] == "OPERATOR_TOKEN_INVALID"
                assert await _read_json(grid, "/compute/jobs") == before

                # Pending has no result yet; cancellation must not fabricate one.
                r = await t.post("/api/control/jobs", json=body, headers=headers)
                assert r.status_code == 200, r.text
                cancelled_id = r.json()["job_id"]
                cp = f"/compute/jobs/{cancelled_id}"
                pending = await _read_json(t, "/api" + cp)
                assert pending["state"] == "OK"
                assert pending["data"]["status"] == "queued"
                assert pending["data"]["result_available"] is False
                waiting = await _read_json(t, "/api" + cp + "/result")
                assert waiting["state"] == "UNAVAILABLE" and waiting["data"] is None
                r = await t.post("/api/control/jobs/" + cancelled_id + "/cancel",
                                 json={}, headers=headers)
                assert r.status_code == 200, r.text
                cancelled = await _read_json(grid, cp)
                assert cancelled["status"] == "failed" and cancelled["cancelled"] is True
                assert cancelled["result_available"] is False
                view = await _read_json(t, "/api" + cp)
                assert view["state"] == "OK" and view["data"]["status"] == "failed"
                assert view["data"]["result_available"] is False
                assert view["data"]["error"].startswith("CANCELLED")
                assert (await grid.get(cp + "/result")).status_code == 404
                assert (await t.get("/api" + cp + "/result")).status_code == 404

                # A valid request with an unregistered strategy is rejected by
                # the actual Math CLI, not a fake worker. It has a real FAILED
                # result artifact; queue failure alone does not mean no result.
                bad_body = request_body("math_t_nonexistent_strategy")
                bad_body["strategy"]["version"] = "1.0"
                r = await t.post("/api/control/jobs", json=bad_body, headers=headers)
                assert r.status_code == 200, r.text
                refused_id = r.json()["job_id"]
                rp = f"/compute/jobs/{refused_id}"
                g.alive = {"pc-a": dict(NODE)}
                assert [d["node_id"] for d in await g.control_tick()] == ["pc-a"]
                job = await accept_assigned_job(g.pool, "pc-a", lease_seconds=120,
                                                job_types=cj.COMPUTE_JOB_TYPES)
                assert job is not None and str(job["id"]) == refused_id
                final = await cj.execute_local_math_job(
                    g.pool, job, "pc-a", g.store, python=math,
                    workspace_root=tmp_path / "real-math", env=_child_env())
                assert final["status"] == "failed" and final["result_status"] == "FAILED"
                refused = await _read_json(grid, rp)
                assert refused["status"] == "failed" and refused["cancelled"] is False
                assert refused["result_available"] is True and refused["attempts"] == 1
                raw = await grid.get(rp + "/result")
                assert raw.status_code == 200
                assert hashlib.sha256(raw.content).hexdigest() == raw.headers["x-content-sha256"]
                doc = raw.json()
                assert doc["job_id"] == refused_id and doc["schema"] == "math.backtest.result.v1"
                assert doc["status"] == "FAILED" and doc["error"] == "UNKNOWN_STRATEGY"
                assert doc["history_sha256"] == {} and doc["metrics"] == {} and doc["trades"] == 0
                assert doc["execution_authority"] is False and doc["trading_authorized"] is False
                assert doc["request_sha256"] == hashlib.sha256(
                    cj.canonical_json(refused["request"])).hexdigest()
                shown = await _read_json(t, "/api" + rp + "/result")
                assert shown["state"] == "OK"
                for key in ("schema", "job_id", "status", "error", "request_sha256",
                            "history_sha256", "metrics", "trades",
                            "execution_authority", "trading_authorized"):
                    assert shown["data"][key] == doc[key], key
                listed = await _read_json(t, "/api/compute/jobs")
                assert listed["state"] == "OK"
                by_id = {j["job_id"]: j for j in listed["data"]}
                assert by_id[cancelled_id]["result_available"] is False
                assert by_id[refused_id]["result_available"] is True
                assert all(by_id[j]["status"] == "failed"
                           for j in (cancelled_id, refused_id))


def test_math_t_real_cli_http_cancelled_vs_failed_result(tmp_path, monkeypatch):
    dsn, math, terminan = _inputs()
    monkeypatch.setenv("POSTGRES_DSN", dsn)
    asyncio.run(_terminal_outcomes(tmp_path, math, terminan))
