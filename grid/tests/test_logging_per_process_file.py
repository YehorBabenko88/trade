"""Each grid process logs to its own file so Windows rollover never contends."""
import logging
import logging.handlers
from pathlib import Path

import pytest

from grid import logging_setup
from grid.logging_setup import log_file_name, process_role


@pytest.mark.parametrize("argv,role", [
    (["C:/BybitClusterGrid/grid/run_coordinator.py"], "control"),
    (["run_worker.py"], "worker"),
    (["/repo/grid/grid/archive_service.py"], "archive"),
    (["/repo/grid/grid/pilot_runner.py", "--x"], "pilot"),
    ([""], "grid"),
    ([], "grid"),
])
def test_role_comes_from_entrypoint(argv, role):
    assert process_role(argv, {}) == role
    assert log_file_name(argv, {}) == f"grid-{role}.jsonl"


def test_env_override_is_sanitized():
    assert process_role(["run_worker.py"], {"GRID_LOG_ROLE": "Worker 2/../x"}) == "worker-2----x"
    assert process_role(["run_worker.py"], {"GRID_LOG_ROLE": "  "}) == "worker"


def test_roles_on_one_pc_get_distinct_files():
    names = {log_file_name([a], {}) for a in ("run_coordinator.py", "run_worker.py", "archive_service.py")}
    assert len(names) == 3 and "grid.jsonl" not in names


def test_setup_logging_opens_role_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ProgramData", str(tmp_path))
    monkeypatch.setenv("GRID_LOG_ROLE", "worker")
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        logging_setup.setup_logging()
        logging_setup.setup_logging()  # idempotent: no second handler on the same file
        mine = [h for h in root.handlers if h not in before
                and isinstance(h, logging.handlers.RotatingFileHandler)]
        assert len(mine) == 1
        assert Path(mine[0].baseFilename) == tmp_path / "BybitClusterGrid" / "logs" / "grid-worker.jsonl"
    finally:
        for h in list(root.handlers):
            if h not in before:
                root.removeHandler(h)
                h.close()


def test_agent_log_tail_reads_newest_per_role_file(tmp_path, monkeypatch):
    import os
    from grid import agent_commands
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "grid-control.jsonl").write_text('{"msg":"old"}\n')
    (logs / "grid-worker.jsonl").write_text('{"msg":"new"}\n')
    os.utime(logs / "grid-control.jsonl", (1, 1))
    monkeypatch.setattr(agent_commands, "_roots", lambda: (tmp_path, tmp_path))
    assert agent_commands._grid_log_tail()["lines"] == ['{"msg":"new"}']
