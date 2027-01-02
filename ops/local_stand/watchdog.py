"""Watchdog of the local stand: one bounded pass, started by Windows every 5 minutes.

A pass checks PostgreSQL and the seven services and repairs what is broken:

* not running (reboot, crash, aborted shutdown)     -> started at once;
* running but not answering in two passes in a row  -> stopped and started;
* a port held by a leftover of this stand           -> the leftover is stopped;
* a port held by any other program                  -> never touched, logged.

Only processes proven to be this stand's are ever stopped: the virtual
environment's python with the service's own command line and folder, or a
``postgres.exe`` that belongs to this stand's ``postmaster.pid``.

``local-state/maintenance`` (any content) pauses the watchdog; a file older than
an hour is ignored, so a forgotten one does not switch the protection off.

    python watchdog.py --root <stand folder> [--check]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import psutil

PG_BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")
PG_PORT = 55467
STARTUP_GRACE = 15 * 60         # a starting service may still be migrating the database
MAINTENANCE_MAX = 3600
FAILURES_TO_RESTART = 2         # passes in a row a live process may stay silent
MAX_RESTARTS_PER_HOUR = 3
PROBES, PROBE_TIMEOUT, PROBE_PAUSE = 3, 10, 5
WORKER_SILENT = 300             # seconds without a heartbeat reaching the coordinator
KEEP_LOGS = 10


@dataclass(frozen=True)
class Service:
    name: str
    folder: str
    args: tuple                 # what follows the interpreter on the command line
    port: int = 0
    url: str = ""


SERVICES = (
    Service("grid", "grid", ("-m", "uvicorn", "grid.coordinator:app"), 18787, "/health"),
    Service("math", "math", ("-m", "math_service"), 18781, "/health"),
    Service("worker", "grid", ("run_worker.py",)),
    Service("archive", "grid", ("-m", "grid.archive_service")),
    Service("terminan", "terminan", ("-m", "terminan"), 18785, "/api/status"),
    Service("hypotheses", "math", ("-m", "strategy_audit.run_hypotheses", "work", "../../local-state/research")),
    Service("news", "math", ("-m", "strategy_audit.news_live", "live", "../../local-state/research")),
)


def same_path(a, b):
    return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))


def decide(alive, healthy, age, failures, recent_restarts):
    """(action, failures) for one service; the whole restart policy is here.

    ``healthy`` is None when the service has no way to be asked."""
    if alive and healthy is not False:
        return "ok", 0
    if alive and age < STARTUP_GRACE:
        return "starting", 0
    failures += 1
    if alive and failures < FAILURES_TO_RESTART:
        return "wait", failures
    if recent_restarts >= MAX_RESTARTS_PER_HOUR:
        return "limit", failures
    return ("restart" if alive else "start"), failures


def http_answers(url, timeout=None):
    """True when the server answers at all: an HTTP error is an answer, a hang is not."""
    try:
        with urllib.request.urlopen(url, timeout=timeout or PROBE_TIMEOUT) as r:
            r.read(1)
        return True
    except urllib.error.HTTPError as e:
        return e.code < 500
    except (OSError, ValueError):
        return False


def listeners(port):
    """PIDs Windows names as owners of the listening port (possibly dead ones)."""
    return {c.pid for c in psutil.net_connections("tcp")
            if c.status == psutil.CONN_LISTEN and c.laddr.port == port and c.pid}


def stop_tree(roots):
    """Stop the processes and their children; psutil refuses a PID Windows gave away."""
    procs = {}
    for p in roots:
        try:
            for x in (*p.children(recursive=True), p):
                procs[x.pid] = x
        except psutil.NoSuchProcess:
            pass
    for p in procs.values():
        try:
            p.kill()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(list(procs.values()), timeout=20)
    if alive:
        raise RuntimeError(f"processes did not stop: {sorted(p.pid for p in alive)}")


class Stand:
    def __init__(self, root, services=SERVICES, pg_port=PG_PORT):
        self.root = Path(root).resolve()
        self.state = self.root / "local-state"
        self.python = self.root / ".venv" / "Scripts" / "python.exe"
        self.services, self.pg_port = services, pg_port
        self.memory_file = self.state / "watchdog.json"
        try:
            self.memory = json.loads(self.memory_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.memory = {}

    def log(self, text):
        path = self.state / "autostart.log"
        if path.exists() and path.stat().st_size > 5_000_000:
            os.replace(path, path.with_suffix(".old.log"))
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {text}\n")
        print(text)

    def save(self):
        tmp = self.memory_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.memory), encoding="utf-8")
        os.replace(tmp, self.memory_file)

    def note(self, name):
        n = self.memory.setdefault(name, {})
        n.setdefault("failures", 0)
        n["restarts"] = [t for t in n.get("restarts", ()) if 0 <= time.time() - t < 3600]
        return n

    # -- processes of this stand -------------------------------------------------

    def is_ours(self, process, service):
        try:
            line = process.cmdline()
            return (bool(line) and same_path(line[0], self.python)
                    and tuple(line[1:1 + len(service.args)]) == service.args
                    and same_path(process.cwd(), self.root / "trade" / service.folder))
        except (psutil.Error, OSError):
            return False

    def processes(self, service):
        out = []
        for p in psutil.process_iter(["name"]):
            if (p.info["name"] or "").lower().startswith("python") and self.is_ours(p, service):
                out.append(p)
        return out

    def orphans(self):
        """Pool workers of this stand whose service is gone: Windows does not end them with it."""
        out = []
        for p in psutil.process_iter(["name"]):
            if not (p.info["name"] or "").lower().startswith("python"):
                continue
            try:
                parent = re.search(r"multiprocessing\.spawn .*parent_pid=(\d+)", " ".join(p.cmdline()))
                if not parent or Path(self.root / "trade") not in Path(p.cwd()).parents:
                    continue
                try:            # a younger process with that PID is not the parent
                    if psutil.Process(int(parent[1])).create_time() <= p.create_time():
                        continue
                except psutil.NoSuchProcess:
                    pass
                out.append(p)
            except (psutil.Error, OSError):
                pass
        return out

    def healthy(self, service):
        if service.url:
            for i in range(PROBES):
                if http_answers(f"http://127.0.0.1:{service.port}{service.url}"):
                    return True
                if i + 1 < PROBES:
                    time.sleep(PROBE_PAUSE)
            return False
        if service.name == "worker":
            return self.worker_heartbeat()
        return None

    def worker_heartbeat(self):
        """None when the coordinator cannot tell: its trouble is not the worker's."""
        try:
            token = json.loads((self.state / "tokens.json").read_text(encoding="utf-8-sig"))["read"]
            port = next(s.port for s in self.services if s.name == "grid")
            req = urllib.request.Request(f"http://127.0.0.1:{port}/cluster/summary", headers={"X-Grid-Token": token})
            with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as r:
                nodes = json.load(r)["nodes"]
            return any(n["node_id"] == "local-worker" and n["age_seconds"] < WORKER_SILENT for n in nodes)
        except (OSError, ValueError, KeyError, TypeError, StopIteration):
            return None

    def keep_logs(self, name):
        """The start script empties the logs; what explains the failure is kept."""
        folder = self.state / "logs"
        folder.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for ext in ("out", "err"):
            src = self.state / f"{name}.{ext}"
            if src.exists() and src.stat().st_size:
                shutil.copyfile(src, folder / f"{name}-{stamp}.{ext}")
            for old in sorted(folder.glob(f"{name}-*.{ext}"))[:-KEEP_LOGS]:
                old.unlink()

    def start(self, service):
        # No pipes: the service would inherit them and this call would never return.
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                        str(self.root / "start-local.ps1"), service.name], cwd=self.root, check=True, timeout=120,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def wait_started(self, service):
        end = time.time() + 90
        while time.time() < end:
            if service.port:
                if http_answers(f"http://127.0.0.1:{service.port}{service.url}", 5):
                    return "answers"
            elif time.time() > end - 85 and self.processes(service):
                return "runs"
            time.sleep(1)
        if self.processes(service):
            return "is still starting"
        raise RuntimeError(f"stopped right after the start, see {service.name}.err")

    def check_service(self, service, check_only=False):
        note = self.note(service.name)
        found = self.processes(service)
        age = min((time.time() - p.create_time() for p in found if p.is_running()), default=0.0)
        if not found and service.port:
            held = listeners(service.port)
            if held:
                self.log(f"ERROR {service.name}: port {service.port} is held by another program, "
                         f"PID {sorted(held)}; it is not stopped automatically")
                return "foreign"
        healthy = self.healthy(service) if found else False
        action, note["failures"] = decide(bool(found), healthy, age, note["failures"], len(note["restarts"]))
        if check_only or action in ("ok", "starting"):
            return action
        if action == "wait":
            self.log(f"{service.name} does not answer; restart if the next check fails too")
            return action
        if action == "limit":
            self.log(f"ERROR {service.name}: {MAX_RESTARTS_PER_HOUR} restarts within an hour did not help, waiting")
            return action
        note["restarts"].append(time.time())
        self.save()
        self.keep_logs(service.name)
        if found:
            self.log(f"{service.name} hangs, stopping PID {sorted(p.pid for p in found)}")
            stop_tree(found)
        self.start(service)
        result = self.wait_started(service)
        note["failures"] = 0
        self.log(f"{service.name} {'restarted' if found else 'started'}, {result}")
        return action

    # -- PostgreSQL ----------------------------------------------------------------

    def pg_ready(self):
        """0 answers, 1 is starting or recovering, 2 silent."""
        return subprocess.run([str(PG_BIN / "pg_isready.exe"), "-q", "-t", "10", "-h", "127.0.0.1", "-p", str(self.pg_port)],
                              timeout=30, stdin=subprocess.DEVNULL).returncode

    def postmaster(self):
        """(pid of postmaster.pid, its start time, the live process or None)."""
        try:
            lines = (self.state / "pgdata" / "postmaster.pid").read_text(encoding="utf-8", errors="replace").splitlines()
            pid, started = int(lines[0]), int(lines[2])
        except (OSError, ValueError, IndexError):
            return None, 0, None
        try:
            p = psutil.Process(pid)
            # A reused PID is another program: the server's own start is in the file.
            if p.name().lower() == "postgres.exe" and abs(p.create_time() - started) < 120:
                return pid, started, p
        except psutil.Error:
            pass
        return pid, started, None

    def pg_leftovers(self, pid, started):
        """Children of the dead server in ``postmaster.pid``: they keep its port and memory."""
        out = []
        for p in psutil.process_iter(["name"]):
            if (p.info["name"] or "").lower() != "postgres.exe":
                continue
            try:
                if p.ppid() == pid and p.create_time() >= started - 120:
                    out.append(p)
            except psutil.Error:
                pass
        return out

    def pg_ctl(self, *args):
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.run([str(PG_BIN / "pg_ctl.exe"), *args, "-D", str(self.state / "pgdata")], timeout=180,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=flags).returncode

    def check_database(self, check_only=False):
        note = self.note("postgres")
        status = self.pg_ready()
        pid, started, server = self.postmaster()
        waited = time.time() + 300
        while status == 1 and not check_only and time.time() < waited:
            time.sleep(2)               # crash recovery: only waiting helps
            status = self.pg_ready()
        if status == 0:
            note["failures"] = 0
            return "ok"
        if status == 1:
            self.log("postgres is still recovering")
            return "starting"
        if server is None:
            left = self.pg_leftovers(pid, started) if pid else []
            held = listeners(self.pg_port) - {pid} - {p.pid for p in left}
            if held:
                self.log(f"ERROR postgres: port {self.pg_port} is held by another program, PID {sorted(held)}; "
                         "it is not stopped automatically")
                return "foreign"
        age = time.time() - server.create_time() if server else 0.0
        action, note["failures"] = decide(server is not None, False, age, note["failures"], len(note["restarts"]))
        if check_only or action == "starting":
            return action
        if action == "wait":
            self.log("postgres does not answer; restart if the next check fails too")
            return action
        if action == "limit":
            self.log(f"ERROR postgres: {MAX_RESTARTS_PER_HOUR} restarts within an hour did not help, waiting")
            return action
        note["restarts"].append(time.time())
        self.save()
        if server:
            self.log(f"postgres hangs, stopping PID {pid}")
            if self.pg_ctl("stop", "-m", "fast", "-t", "60") and self.pg_ctl("stop", "-m", "immediate", "-t", "60"):
                stop_tree([server])     # the write-ahead log makes even this safe
        elif left:
            self.log(f"postgres: stopping leftovers of the dead server {pid}: {sorted(p.pid for p in left)}")
            stop_tree(left)
        # Not pg_ctl -w: the bounded wait below also covers a long crash recovery.
        self.pg_ctl("start", "-W", "-l", str(self.state / "postgres.log"), "-o", f"-h 127.0.0.1 -p {self.pg_port}")
        end = time.time() + 300
        while time.time() < end:
            time.sleep(1)
            if self.pg_ready() == 0:
                note["failures"] = 0
                self.log("postgres started")
                return action
        raise RuntimeError("postgres did not become ready in 5 minutes, see postgres.log")

    # -- one pass --------------------------------------------------------------------

    def paused(self):
        try:
            return time.time() - (self.state / "maintenance").stat().st_mtime < MAINTENANCE_MAX
        except OSError:
            return False

    def run(self, check_only=False):
        results = {}
        if self.paused() and not check_only:
            return {"maintenance": "paused"}
        try:
            left = [] if check_only else self.orphans()
            if left:
                self.log(f"stopping workers of services that are gone: {sorted(p.pid for p in left)}")
                stop_tree(left)
        except Exception as e:
            self.log(f"ERROR leftovers: {type(e).__name__}: {e}")
        try:
            results["postgres"] = self.check_database(check_only)
        except Exception as e:
            self.log(f"ERROR postgres: {type(e).__name__}: {e}")
            results["postgres"] = "error"
        if results["postgres"] in ("ok", "start", "restart"):
            for s in self.services:     # without the database every other failure is its echo
                try:
                    results[s.name] = self.check_service(s, check_only)
                except Exception as e:
                    self.log(f"ERROR {s.name}: {type(e).__name__}: {e}")
                    results[s.name] = "error"
        if not check_only:
            self.memory["last_pass"] = {"at": time.time(), "results": results}
            self.save()
        return results


def single_instance(path):
    """The open lock file, or None when another pass runs. Windows frees it with the process."""
    import msvcrt
    f = open(path, "a+b")
    try:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        return f
    except OSError:
        f.close()
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True)
    parser.add_argument("--check", action="store_true", help="report only, change nothing")
    args = parser.parse_args(argv)
    stand = Stand(args.root)
    if args.check:
        print(json.dumps(stand.run(True)))
        return 0
    lock = single_instance(stand.state / "watchdog.lock")
    if lock is None:
        return 0
    try:
        results = stand.run()
    finally:
        lock.close()
    return int(any(r in ("error", "foreign", "limit") for r in results.values()))


if __name__ == "__main__":
    sys.exit(main())
