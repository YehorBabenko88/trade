"""The watchdog against real processes and ports (Windows only, no database)."""
import os
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

if sys.platform != "win32":
    pytest.skip("the local stand runs on Windows", allow_module_level=True)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watchdog as wd  # noqa: E402

SERVER = """
    import http.server, socketserver, sys, time, socket
    port, mode = int(sys.argv[1]), sys.argv[2]
    if mode == 'hang':
        s = socket.socket(); s.bind(('127.0.0.1', port)); s.listen(50); time.sleep(300)
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self): self.send_response(404); self.end_headers()
        def log_message(self, *a): pass
    socketserver.TCPServer(('127.0.0.1', port), H).serve_forever()    # HTTPServer would ask DNS
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def stand(tmp_path, monkeypatch):
    for d in ("local-state", "trade/svc"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "trade/svc/server.py").write_text(textwrap.dedent(SERVER))
    monkeypatch.setattr(wd, "PROBE_TIMEOUT", 1)
    monkeypatch.setattr(wd, "PROBE_PAUSE", 0)
    monkeypatch.setattr(wd, "STARTUP_GRACE", 0)
    port = free_port()
    s = wd.Stand(tmp_path, (wd.Service("svc", "svc", ("server.py", str(port)), port, "/x"),))
    s.python = Path(sys.executable)
    s.spawned = []

    def spawn(mode, cwd="trade/svc"):
        p = subprocess.Popen([sys.executable, "server.py" if cwd == "trade/svc" else str(tmp_path / "trade/svc/server.py"),
                              str(port), mode], cwd=tmp_path / cwd)
        s.spawned.append(p)
        end = time.time() + 20
        while not wd.listeners(port) and time.time() < end:
            time.sleep(.1)
        return p

    s.spawn = spawn
    s.start = lambda service: spawn("ok")
    yield s
    wd.stop_tree([wd.psutil.Process(p.pid) for p in s.spawned if p.poll() is None])


def test_policy():
    d = wd.decide
    assert d(True, True, 9999, 1, 0) == ("ok", 0)
    assert d(True, None, 9999, 1, 0) == ("ok", 0)                    # nothing to ask, but it runs
    assert d(False, False, 0, 0, 0) == ("start", 1)                  # a dead one starts at once
    assert d(True, False, 60, 0, 0) == ("starting", 0)               # migrations take time
    assert d(True, False, 9999, 0, 0) == ("wait", 1)
    assert d(True, False, 9999, 1, 0) == ("restart", 2)
    assert d(True, False, 9999, 5, wd.MAX_RESTARTS_PER_HOUR)[0] == "limit"
    assert d(False, False, 0, 5, wd.MAX_RESTARTS_PER_HOUR)[0] == "limit"


def test_dead_service_is_started_and_a_healthy_one_left_alone(stand):
    service = stand.services[0]
    assert stand.check_service(service) == "start"
    pids = {p.pid for p in stand.processes(service)}
    assert pids and stand.check_service(service) == "ok"
    assert {p.pid for p in stand.processes(service)} == pids


def test_hung_service_holding_its_port_is_replaced_on_the_second_pass(stand):
    service = stand.services[0]
    hung = stand.spawn("hang")
    assert stand.check_service(service) == "wait" and hung.poll() is None
    assert stand.check_service(service) == "restart"
    assert hung.wait(5) is not None
    assert stand.check_service(service) == "ok"


def test_foreign_program_on_the_port_is_never_stopped(stand):
    service = stand.services[0]
    other = stand.spawn("hang", "local-state")                       # same program, not the stand's folder
    for _ in range(3):
        assert stand.check_service(service) == "foreign"
    assert other.poll() is None
    assert "held by another program" in (stand.state / "autostart.log").read_text()


def test_check_mode_changes_nothing(stand):
    assert stand.check_service(stand.services[0], True) == "start"
    assert not stand.spawned


def test_logs_of_the_failed_run_are_kept_and_bounded(stand):
    folder = stand.state / "logs"
    folder.mkdir()
    for i in range(15):
        (folder / f"svc-20200101-0000{i:02d}.err").write_text("old")
    (stand.state / "svc.err").write_text("reason")
    stand.keep_logs("svc")
    kept = sorted(folder.glob("svc-*.err"))
    assert len(kept) == wd.KEEP_LOGS and kept[-1].read_text() == "reason"


def test_maintenance_pauses_but_not_for_ever(stand):
    flag = stand.state / "maintenance"
    flag.write_text("")
    assert stand.run() == {"maintenance": "paused"}
    os.utime(flag, (time.time() - wd.MAINTENANCE_MAX - 1,) * 2)
    assert not stand.paused()


def test_only_children_of_the_dead_server_are_leftovers(stand, monkeypatch):
    class P:
        def __init__(self, pid, ppid, created, name="postgres.exe"):
            self.pid, self._p, self._c, self.info = pid, ppid, created, {"name": name}
        def ppid(self): return self._p
        def create_time(self): return self._c
    ours, other_cluster = P(11, 100, 5000), P(12, 200, 5000)
    older, not_pg = P(13, 100, 10), P(14, 100, 5000, "excel.exe")     # a reused PID, another program
    monkeypatch.setattr(wd.psutil, "process_iter", lambda *_: [ours, other_cluster, older, not_pg])
    assert stand.pg_leftovers(100, 5000) == [ours]


@pytest.mark.parametrize("leftover", [True, False])
def test_dead_server_with_an_open_port(stand, monkeypatch, leftover):
    calls, answers = [], iter([2, 0])
    child = type("C", (), {"pid": 11})()
    monkeypatch.setattr(stand, "pg_ready", lambda: next(answers))
    monkeypatch.setattr(stand, "postmaster", lambda: (100, 5000, None))
    monkeypatch.setattr(stand, "pg_leftovers", lambda *_: [child] if leftover else [])
    monkeypatch.setattr(wd, "listeners", lambda port: {100} if leftover else {777})
    monkeypatch.setattr(wd, "stop_tree", lambda x: calls.append(("stop", [p.pid for p in x])))
    monkeypatch.setattr(stand, "pg_ctl", lambda *a: calls.append(a[0]) or 0)
    assert stand.check_database() == ("start" if leftover else "foreign")
    assert calls == ([("stop", [11]), "start"] if leftover else [])


def test_recovering_database_is_only_waited_for(stand, monkeypatch):
    answers = iter([1, 1, 0])
    monkeypatch.setattr(stand, "pg_ready", lambda: next(answers))
    monkeypatch.setattr(wd.time, "sleep", lambda _: None)
    monkeypatch.setattr(stand, "pg_ctl", lambda *a: pytest.fail("must not touch a recovering server"))
    assert stand.check_database() == "ok"


def test_workers_of_a_dead_service_are_found_and_living_ones_left(stand):
    """A real pool whose parent is killed; Windows leaves the worker."""
    code = ("import multiprocessing as mp, time\n"
            "if __name__ == '__main__':\n"
            "    p = mp.get_context('spawn').Process(target=time.sleep, args=(120,)); p.start(); print(p.pid, flush=True); time.sleep(120)\n")
    (stand.root / "trade/svc/pool.py").write_text(code)
    parent = subprocess.Popen([sys.executable, "pool.py"], cwd=stand.root / "trade/svc", stdout=subprocess.PIPE, text=True)
    child = wd.psutil.Process(int(parent.stdout.readline()))
    try:
        time.sleep(.5)
        assert child.pid not in [p.pid for p in stand.orphans()]
        for p in wd.psutil.Process(parent.pid).children():      # the launcher's interpreter is the real parent
            if p.pid != child.pid:
                p.kill() if p.name().startswith("python") else None
        parent.kill()
        parent.wait(5)
        time.sleep(.5)
        assert [p.pid for p in stand.orphans()] == [child.pid]
        wd.stop_tree(stand.orphans())
        assert not child.is_running()
    finally:
        if child.is_running():
            child.kill()
        parent.stdout.close()


def test_one_pass_at_a_time(tmp_path):
    a = wd.single_instance(tmp_path / "lock")
    assert a and wd.single_instance(tmp_path / "lock") is None
    a.close()
    b = wd.single_instance(tmp_path / "lock")
    assert b
    b.close()
