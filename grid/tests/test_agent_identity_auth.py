from pathlib import Path


def test_ingest_does_not_require_fleet_shared_token():
    src = Path("grid/coordinator.py").read_text(encoding="utf-8")
    minute = src[src.index('@app.post("/ingest/minute")'):src.index('async def require_micro_ingest')]
    guard = src[src.index('async def require_micro_ingest'):src.index('def micro_event_fields')]
    single = src[src.index('@app.post("/ingest/event")'):src.index('@app.post("/ingest/events")')]
    batch = src[src.index('@app.post("/ingest/events")'):src.index('@app.post("/data-first/requests")')]
    assert "authenticate_agent(db.pool,x_node_id,x_node_credential)" in minute
    assert "authenticate_agent(db.pool,node_id,credential)" in guard
    for block in (single, batch):
        assert "await require_micro_ingest(x_node_id,x_node_credential)" in block
    for block in (minute, guard, single, batch):
        assert "constant_time_equal(x_grid_token,settings.grid_shared_token)" not in block


def test_enrollment_persists_node_id():
    src = Path("installer/enroll.ps1").read_text(encoding="utf-8")
    assert '"node.id"' in src
    assert "Set-Content -Path $NodeIdFile -Value $r.node_id" in src


def test_runtime_prefers_persisted_node_id():
    src = Path("grid/resources.py").read_text(encoding="utf-8")
    assert '"secrets","node.id"' in src
    assert "persisted=f.read().strip()" in src
    assert "return persisted" in src
