"""The deployed entrypoint must honour the inventory's coordinator port."""
import os
from pathlib import Path
import runpy
from unittest import mock
import pytest


def test_coordinator_port_from_environment():
    with mock.patch.dict(os.environ, {"COORDINATOR_PORT": "19001"}), mock.patch("uvicorn.run") as run:
        runpy.run_path(str(Path(__file__).resolve().parents[1] / "run_coordinator.py"), run_name="__main__")
    run.assert_called_once_with("grid.coordinator:app", host="0.0.0.0", port=19001)


def test_coordinator_default_port():
    with mock.patch.dict(os.environ), mock.patch("uvicorn.run") as run:
        os.environ.pop("COORDINATOR_PORT", None)
        runpy.run_path(str(Path(__file__).resolve().parents[1] / "run_coordinator.py"), run_name="__main__")
    run.assert_called_once_with("grid.coordinator:app", host="0.0.0.0", port=8765)


@pytest.mark.parametrize("port", ["0", "65536", "-1", "abc", "1.5", "", "１９００１"])
def test_invalid_port_never_starts_listener(port):
    with mock.patch.dict(os.environ, {"COORDINATOR_PORT": port}), mock.patch("uvicorn.run") as run:
        with pytest.raises(SystemExit, match="COORDINATOR_PORT"):
            runpy.run_path(str(Path(__file__).resolve().parents[1] / "run_coordinator.py"), run_name="__main__")
    run.assert_not_called()
