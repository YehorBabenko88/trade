#!/usr/bin/env python3
"""Run the trade system on several PCs over SSH: check, deploy, start, stop.

One inventory file (JSON) describes the PCs::

    {
      "repo": "C:/trade",                 # trade checkout on every PC (a host may set its own "repo")
      "coordinator": "pc1",               # the PC that runs the Grid coordinator + PostgreSQL
      "coordinator_port": 8765,
      "terminan_port": 8770,
      "hosts": [
        {"name": "pc1", "ssh": "trader@192.168.1.10", "os": "windows",
         "roles": ["control", "worker", "archive", "terminan"]},
        {"name": "pc2", "ssh": "trader@192.168.1.11", "os": "windows",
         "roles": ["worker", "archive"]}
      ]
    }

A host may set ``"research_extras": true``: deploy then installs Math with its
optional ``research`` extra (numpy, scipy, pandas, statsmodels, arch, ruptures)
for research workers. Other PCs keep the dependency-free Math core.

Roles and what ``start`` runs on the PC (from ``<repo>/grid``, with the PC's own
``grid/.env`` holding ``COORDINATOR_URL``, ``NODE_ROLE``, ``POSTGRES_DSN`` where needed,
and its credential: ``NODE_CREDENTIAL`` (this PC's own, issued by the coordinator) on
worker PCs; the administrative ``GRID_SHARED_TOKEN`` plus Terminan's ``GRID_READ_TOKEN``
and ``GRID_OPERATOR_TOKEN`` only on the coordinator PC):

* ``control``  - Grid coordinator: places live symbols and Math jobs by PC capacity.
* ``worker``   - Grid worker: live collection of its symbols, runs Math jobs it is given.
* ``archive``  - archive downloader; parallel lanes scale with the PC's capacity.
* ``terminan`` - Terminan on all interfaces; needs ``TERMINAN_ACCESS_TOKEN`` in the
  PC's environment or in ``~/.terminan/access-token`` on that PC.

Every PC needs an OpenSSH server and key login (``ssh-copy-id`` or the key in
``authorized_keys``). Commands::

    python uni/scripts/cluster.py --inventory cluster.json install      # all stages, in order
    python uni/scripts/cluster.py --inventory cluster.json install --from db --to config
    python uni/scripts/cluster.py --inventory cluster.json resume|pause|state
    python uni/scripts/cluster.py --inventory cluster.json check
    python uni/scripts/cluster.py --inventory cluster.json deploy [--ref <commit|branch>] [--dry-run]
    python uni/scripts/cluster.py --inventory cluster.json rollback
    python uni/scripts/cluster.py --inventory cluster.json start|stop|restart|status [--hosts pc2,pc3]
    python uni/scripts/cluster.py --inventory cluster.json uninstall [--purge-data]
    python uni/scripts/cluster.py --inventory cluster.json run -- git -C C:/trade log -1

``install`` stages: check, deploy, db, config, control, enroll, network, workers, terminan, verify.
It stops at the first failed stage and says how to continue from it.

* ``db`` creates the system's PostgreSQL role and database on the coordinator PC
  with a generated password (the PostgreSQL superuser password is asked once, or
  taken from ``PGPASSWORD``, and never stored), allows the role in ``pg_hba.conf``
  from Tailscale (100.64.0.0/10) and the LAN, and writes and reads a test row.
* ``config`` writes ``grid/.env`` on every PC (the database address only on the
  PCs that need it: coordinator and archive), ``terminan/.env`` on the Terminan PC,
  opens the coordinator and Terminan ports in the Windows firewall for Tailscale
  and the LAN, and checks the database login from every archive PC.
* ``enroll`` (the coordinator must run) asks the coordinator for each worker PC's own
  credential (the coordinator keeps only its hash, bound to the PC's name), keeps a
  still-valid one, and writes it into that PC's ``grid/.env``. A worker whose
  credential changed must be restarted. Terminan gets a read-only Grid token and an
  operator token for its pause/resume buttons, never the administrative token.

Generated secrets (database password, Grid administrative, read and operator tokens,
Terminan access and operator tokens, the workers' node credentials) are kept next to
the inventory in ``<inventory>.secrets.json`` and reused
on later runs; keep that file private. They travel to the PCs over SSH stdin, never
on a command line.

The system installs paused (INFRA_ONLY): nothing is downloaded or computed until
``resume``. ``pause`` stops all new downloads, live collection and Math jobs on
every PC at once; ``resume`` continues. Terminan has the same two buttons.

On Windows every role is a Scheduled Task (``\\TradeCluster\\<role>-<checkout hash>``,
SYSTEM, at startup, restarted on failure) registered by ``config``; inside it
``uni/scripts/run_service.py`` restarts a crashed service. ``start``/``stop``/``status``
use the tasks; ``stop`` asks each service to finish (Ctrl+C), waits, then forces it,
and disables the tasks until the next ``start``.

``deploy`` resolves ``--ref`` (default: HEAD of this checkout) to one exact commit
here; every PC fetches and checks out exactly that commit. The running roles are
stopped before ``pip install`` and started again afterwards; the commit before is
kept in ``.git/trade-deploy-previous`` for ``rollback``. A failed PC is named with
its step. ``check`` fails when the PCs run different commits.

``uninstall`` stops and unregisters the role tasks, removes the journalled firewall
rules and the generated ``.env`` files; logs and the archive cache stay unless
``--purge-data``. PostgreSQL databases are never touched.

``check`` reports per PC: reachability, cores, RAM, free disk, Python, the trade
commit, whether the PC reaches the coordinator port, and the PC's share of the
cluster capacity (the same formula the coordinator uses to place work).
"""
import argparse
import base64
import concurrent.futures
import getpass
import hashlib
import ipaddress
import json
import os
import pathlib
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import time

ROLES = ("control", "worker", "archive", "terminan")
# A checkout path: no quotes, $, %, !, backticks or shell operators, so it is safe
# inside double quotes for cmd.exe and sh (spaces and ~ are fine there).
REPO = re.compile(r"[A-Za-z0-9:/\\._~ -]{1,200}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SSH_TARGET = re.compile(r"(?:[A-Za-z0-9._-]{1,64}@)?[A-Za-z0-9.:_\[\]-]{1,255}")
# A private key file for ssh -i: no quotes, no leading dash.
KEY_FILE = re.compile(r"[A-Za-z0-9:/\\._~][A-Za-z0-9:/\\._~ -]{0,199}")
SSH_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
               "-o", "StrictHostKeyChecking=accept-new")
# Same shape as Grid's resources.capacity_score with the default limits.
CPU_LIMIT, RAM_LIMIT, MIN_DISK_GB, RESERVE_CORES = 75.0, 78.0, 25.0, 2

PROBE = r'''
import json, os, platform, shutil, socket, subprocess, sys
repo, host, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
out = {"hostname": socket.gethostname(), "python": platform.python_version(),
       "platform": platform.platform(), "cpu_count": os.cpu_count() or 1}
if sys.platform == "win32":
    import ctypes
    out["windows_admin"] = bool(ctypes.windll.shell32.IsUserAnAdmin())
try:
    import psutil
    vm = psutil.virtual_memory()
    out.update(ram_total=vm.total, ram_available=vm.available, ram_pct=vm.percent,
               cpu_pct=psutil.cpu_percent(interval=0.5))
except Exception:  # no psutil in this Python: read the OS directly
    out["psutil"] = False
    try:
        if sys.platform == "win32":
            import ctypes, time
            class MEM(ctypes.Structure):
                _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                    (n, ctypes.c_ulonglong) for n in ("total", "avail", "pt", "pa", "vt", "va", "ve")]
            m = MEM(); m.len = ctypes.sizeof(MEM)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            out.update(ram_total=m.total, ram_available=m.avail, ram_pct=float(m.load))
            def times():
                i, k, u = (ctypes.c_ulonglong() for _ in range(3))
                ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(i), ctypes.byref(k), ctypes.byref(u))
                return i.value, k.value + u.value
            i0, t0 = times(); time.sleep(0.5); i1, t1 = times()
            out["cpu_pct"] = round(100 * (1 - (i1 - i0) / max(1, t1 - t0)), 1)
        else:
            mem = {}
            for line in open("/proc/meminfo"):
                k, v = line.split(":", 1); mem[k] = int(v.split()[0]) * 1024
            total, avail = mem["MemTotal"], mem.get("MemAvailable", mem["MemFree"])
            out.update(ram_total=total, ram_available=avail, ram_pct=round(100 * (1 - avail / total), 1),
                       cpu_pct=round(min(100.0, 100 * os.getloadavg()[0] / out["cpu_count"]), 1))
    except Exception:
        pass
try:
    du = shutil.disk_usage(repo if os.path.isdir(repo) else os.path.abspath(os.sep))
    out.update(disk_total=du.total, disk_free=du.free)
except OSError:
    pass
try:
    launcher = ["py", "-3.13", "--version"] if sys.platform == "win32" else ["python3.13", "--version"]
    out["python313"] = subprocess.run(launcher, capture_output=True, text=True,
                                      timeout=10).returncode == 0
except (OSError, subprocess.TimeoutExpired):
    out["python313"] = False
try:
    out["commit"] = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True,
                                   text=True, timeout=10).stdout.strip() or None
except (OSError, subprocess.TimeoutExpired):
    out["commit"] = None
try:
    socket.create_connection((host, port), timeout=3).close()
    out["coordinator_reachable"] = True
except OSError:
    out["coordinator_reachable"] = False
print(json.dumps(out))
'''


class InventoryError(ValueError):
    pass


def load_inventory(path):
    try:
        inv = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InventoryError(f"cannot read inventory: {exc}") from None
    if type(inv) is not dict or type(inv.get("hosts")) is not list or not inv["hosts"]:
        raise InventoryError("inventory needs a non-empty hosts list")
    if "manage_windows_firewall" in inv and type(inv["manage_windows_firewall"]) is not bool:
        raise InventoryError("manage_windows_firewall must be a boolean")
    if type(inv.get("repo")) is not str or not REPO.fullmatch(inv["repo"]):
        raise InventoryError("inventory needs repo: the trade checkout path on the PCs")
    names = set()
    for h in inv["hosts"]:
        if type(h) is not dict or type(h.get("name")) is not str or not NAME.fullmatch(h["name"]):
            raise InventoryError(f"bad host name in {h!r}")
        if h["name"] in names:
            raise InventoryError(f"duplicate host {h['name']}")
        names.add(h["name"])
        if type(h.get("ssh")) is not str or not SSH_TARGET.fullmatch(h["ssh"]) or h["ssh"].startswith("-"):
            raise InventoryError(f"{h['name']}: ssh must be user@host")
        if "identity_file" in h and (type(h["identity_file"]) is not str
                                     or not KEY_FILE.fullmatch(h["identity_file"])):
            raise InventoryError(f"{h['name']}: identity_file must be a private key path")
        if "service_address" in h:
            address = h["service_address"]
            if not isinstance(address, str) or not valid_service_address(address):
                raise InventoryError(f"{h['name']}: service_address must be an IP address or DNS name")
        if "python" in h and (type(h["python"]) is not str
                              or not re.fullmatch(r"[A-Za-z0-9:/\\._ -]{1,200}", h["python"])):
            raise InventoryError(f"{h['name']}: bad python command")
        if "research_extras" in h and type(h["research_extras"]) is not bool:
            raise InventoryError(f"{h['name']}: research_extras must be true or false")
        if h.get("os", "windows") not in ("windows", "linux"):
            raise InventoryError(f"{h['name']}: os must be windows or linux")
        roles = h.get("roles", ["worker"])
        if type(roles) is not list or not roles or any(r not in ROLES for r in roles):
            raise InventoryError(f"{h['name']}: roles must be from {', '.join(ROLES)}")
        if "repo" in h and (type(h["repo"]) is not str or not REPO.fullmatch(h["repo"])):
            raise InventoryError(f"{h['name']}: bad repo path")
    if inv.get("coordinator") not in names:
        raise InventoryError("coordinator must name one of the hosts")
    if "market_symbols" in inv:
        symbols = inv["market_symbols"]
        if (type(symbols) is not list or not symbols
                or any(type(symbol) is not str or not re.fullmatch(r"[A-Z0-9]{2,30}", symbol)
                       for symbol in symbols)
                or len(set(symbols)) != len(symbols)):
            raise InventoryError("market_symbols must be a non-empty list of unique uppercase symbols")
    controls = [h["name"] for h in inv["hosts"] if "control" in h.get("roles", [])]
    if controls != [inv["coordinator"]]:
        raise InventoryError("exactly the coordinator host must have the control role")
    for key, default in (("coordinator_port", 8765), ("terminan_port", 8770), ("math_service_port", 18780)):
        value = inv.setdefault(key, default)
        if type(value) is not int or not 1 <= value <= 65535:
            raise InventoryError(f"{key} must be a port number")
    return inv


def repo_of(inv, host):
    """The PC's trade checkout: its own ``repo`` or the inventory default."""
    return host.get("repo") or inv["repo"]


def ssh_host(target):
    """Host part of user@host, for the coordinator address other PCs dial."""
    return target.rsplit("@", 1)[-1].strip("[]")


def valid_service_address(address):
    try:
        ipaddress.ip_address(address)
        return "%" not in address
    except ValueError:
        return len(address) <= 253 and all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in address.rstrip(".").split(".")
        )


def service_address(host):
    return host.get("service_address") or ssh_host(host["ssh"])


def url_host(address):
    return f"[{address}]" if ":" in address else address


def grid_host(inv, host):
    return "127.0.0.1" if host["name"] == inv["coordinator"] else coordinator_address(inv)


def grid_url(inv, host):
    return f"http://{url_host(grid_host(inv, host))}:{inv['coordinator_port']}"


def ps_quote(text):
    return "'" + text.replace("'", "''") + "'"


def python_cmd(host):
    """Any Python, for the probe.

    On Windows the py launcher (needed for the venv anyway): plain ``python`` may be
    missing from PATH or be the Microsoft Store stub.
    """
    return "py" if host.get("os", "windows") == "windows" else "python3"


# Grid and Math support exactly Python 3.13; the venv is built with it whatever
# Python is first in PATH (on Windows through the py launcher).
VENV_PYTHON = {"windows": "py -3.13", "linux": "python3.13"}


def venv_creator(host):
    return host.get("python") or VENV_PYTHON[host.get("os", "windows")]


def venv_python(inv, host):
    if host.get("os", "windows") == "windows":
        return repo_of(inv, host).rstrip("/\\") + "/.venv/Scripts/python.exe"
    return repo_of(inv, host).rstrip("/") + "/.venv/bin/python"


ROLE_COMMANDS = {
    "control": ("grid", ["run_coordinator.py"], "run_coordinator.py"),
    "worker": ("grid", ["run_worker.py"], "run_worker.py"),
    "archive": ("grid", ["-m", "grid.archive_service"], "grid.archive_service"),
    "math": ("math", ["-m", "math_service"], "-m math_service"),
    "terminan": ("terminan", ["-m", "terminan"], "-m terminan"),
}


def remote_script(host, lines):
    """One remote command string for the PC's shell."""
    if host.get("os", "windows") == "windows":
        # -EncodedCommand survives whatever shell OpenSSH starts (cmd.exe by default).
        # Windows PowerShell 5.1 does not turn a nonzero native exit into a
        # terminating error. Check each command before the next stage runs.
        body = "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; " + "; ".join(
            "$global:LASTEXITCODE=0; " + line + "; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }"
            for line in lines)
        encoded = base64.b64encode(body.encode("utf-16-le")).decode("ascii")
        return "powershell -NoProfile -NonInteractive -EncodedCommand " + encoded
    return "set -e; " + "; ".join(lines)


# One Windows Scheduled Task per role and checkout: started at boot, restarted by
# Task Scheduler if the runner itself fails, run whether or not anyone is logged
# on. run_service.py inside it restarts a crashed service and stops it politely.
TASK_PATH = "\\TradeCluster\\"
TASK_ACCOUNT = "SYSTEM"   # as grid/installer/install.ps1; the generated .env files grant SYSTEM read access
STOP_GRACE_SECONDS = 30   # run_service: polite stop before the service is killed
STOP_WAIT_HALF_SECONDS = 90   # stop: how long (x 0.5 s) the tasks get before Stop-ScheduledTask
STOP_TIMEOUT = 180        # ssh timeout for a stop, covering both waits above


def task_name(inv, host, role):
    """The role's task name, unique per checkout so two checkouts never share a task."""
    repo = repo_of(inv, host).rstrip("/\\").replace("\\", "/").lower()
    return f"{role}-{hashlib.sha256(repo.encode()).hexdigest()[:8]}"


def role_log(inv, host, role):
    return repo_of(inv, host).rstrip("/\\") + f"/logs/{role}.log"


def service_argv(inv, host, role):
    """The runner command line of one role and its working directory."""
    folder, args, _ = ROLE_COMMANDS[role]
    repo = repo_of(inv, host).rstrip("/\\")
    py = venv_python(inv, host)
    cwd = repo + "/" + folder
    argv = [py, repo + "/uni/scripts/run_service.py", "--log", role_log(inv, host, role), "--restart",
            "--grace", str(STOP_GRACE_SECONDS)]
    if host.get("os", "windows") == "windows":
        # Written by ``config``; on Linux the shell reads it (values there are shell-quoted).
        argv += ["--env-file", cwd + "/.env"]
        if role == "terminan":
            argv += ["--set", "TERMINAN_HOST=0.0.0.0", "--set", f"TERMINAN_PORT={inv['terminan_port']}",
                     "--set", f"TERMINAN_GRID_URL={grid_url(inv, host)}"]
    return argv + ["--", py, *args], cwd


def ps_task(inv, host, role):
    return f"-TaskPath {ps_quote(TASK_PATH)} -TaskName {ps_quote(task_name(inv, host, role))}"


def register_lines(inv, host, role):
    """Register (or update) the role's Scheduled Task; it is not started here."""
    argv, cwd = service_argv(inv, host, role)
    name = task_name(inv, host, role)
    win = lambda path: path.replace("/", "\\")
    return [
        f"New-Item -ItemType Directory -Force {ps_quote(repo_of(inv, host) + '/logs')} | Out-Null",
        f"$a=New-ScheduledTaskAction -Execute {ps_quote(win(argv[0]))} "
        f"-Argument {ps_quote(subprocess.list2cmdline(argv[1:]))} -WorkingDirectory {ps_quote(win(cwd))}",
        f"$p=New-ScheduledTaskPrincipal -UserId {ps_quote(TASK_ACCOUNT)} -LogonType ServiceAccount -RunLevel Highest",
        "$s=New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) "
        "-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew",
        # Long-running: no 72-hour limit. PT0S is the ISO-8601 "unlimited" Task Scheduler expects.
        "$s.ExecutionTimeLimit='PT0S'",
        f"Register-ScheduledTask {ps_task(inv, host, role)} "
        f"-Description {ps_quote('trade cluster ' + role + ' (uni/scripts/cluster.py) for ' + repo_of(inv, host))} "
        "-Action $a -Trigger (New-ScheduledTaskTrigger -AtStartup) -Principal $p -Settings $s -Force | Out-Null",
        f"$t=Get-ScheduledTask {ps_task(inv, host, role)}; if ($t.Settings.ExecutionTimeLimit -ne 'PT0S' "
        f"-or $t.Principal.UserId -notlike {ps_quote('*' + TASK_ACCOUNT)}) {{ throw {ps_quote('task ' + name + ' verification failed')} }}",
        f"Write-Output {ps_quote(f'{role} task {TASK_PATH}{name} registered ({TASK_ACCOUNT}, at startup, restart on failure)')}",
    ]


def start_lines(inv, host, role):
    if host.get("os", "windows") == "windows":
        task = ps_task(inv, host, role)
        missing = f"{role} task is not registered: run  install --from config --to config"
        ended = f"{role} task is not running (see logs/{role}.log.err), last result "
        return [f"$t=Get-ScheduledTask {task} -ErrorAction SilentlyContinue; if (!$t) {{ throw {ps_quote(missing)} }}; "
                "$t | Enable-ScheduledTask | Out-Null; $t | Start-ScheduledTask",
                f"for ($i=0; $i -lt 20 -and (Get-ScheduledTask {task}).State -ne 'Running'; $i++) "
                "{ Start-Sleep -Milliseconds 500 }; "
                f"$t=Get-ScheduledTask {task}; if ($t.State -ne 'Running') "
                f"{{ throw ({ps_quote(ended)} + ($t | Get-ScheduledTaskInfo).LastTaskResult) }}; "
                f"Write-Output {ps_quote(role + ' task running')}"]
    argv, cwd = service_argv(inv, host, role)
    env = ""
    if role == "terminan":
        env = (f"TERMINAN_HOST=0.0.0.0 TERMINAN_PORT={inv['terminan_port']} "
               f"TERMINAN_GRID_URL={shlex.quote(grid_url(inv, host))} ")
    return [f"mkdir -p {shlex.quote(repo_of(inv, host) + '/logs')}",
            f"cd {shlex.quote(cwd)}",
            "if [ -f .env ]; then set -a; . ./.env; set +a; fi",
            f"{env}nohup {' '.join(shlex.quote(a) for a in argv)} >/dev/null 2>&1 </dev/null &"]


def process_pattern(repo, role):
    """pgrep/pkill pattern for one role's processes of one checkout."""
    marker = ROLE_COMMANDS[role][2]
    if repo:
        return shlex.quote(re.escape(repo.rstrip('/')) + '/[.]venv/bin/python[^ ]* .*' + re.escape(marker))
    return shlex.quote("[p]ython.* " + marker.replace(".", "[.]"))


def match_lines(host, role, action, repo=None):
    """Find (status) or stop the processes of one role by their command line."""
    marker = ROLE_COMMANDS[role][2]
    if host.get("os", "windows") == "windows":
        find = (f"$p=@(Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like "
                f"{ps_quote('*' + marker + '*')} -and $_.Name -like 'python*' }})")
        if repo is not None:
            scope=repo.rstrip('/\\').replace('\\','/')+'/.venv/'
            find += f"; $p=@($p | Where-Object {{ $_.CommandLine.Replace('\\','/') -like {ps_quote('*'+scope+'*')} }})"
        if action == "stop":
            # A child often exits together with its parent: a missing process is fine
            # here, stop_lines checks at the end that none is left.
            return [find, "$all=@($all)+$p; $p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
                          "-ErrorAction SilentlyContinue }",
                    f"Write-Output ({ps_quote(role + ' stopped: ')} + $p.Count)"]
        return [find, f"Write-Output ({ps_quote(role + ' running: ')} + $p.Count)"]
    pattern = process_pattern(repo, role)
    if action == "stop":
        # TERM first (run_service passes it on and stops restarting); a process that
        # ignores it (e.g. still retrying its startup) gets KILL after 10 s.
        return [f"n=$(pgrep -fc {pattern} || true)", f"pkill -f {pattern} || true",
                f"for i in 1 2 3 4 5 6 7 8 9 10; do pgrep -f {pattern} >/dev/null || break; sleep 1; done",
                f"pkill -9 -f {pattern} || true", f"echo {role} stopped: $n"]
    return [f"echo {role} running: $(pgrep -fc {pattern} || true)"]


def task_table(inv, host):
    """PowerShell: $T maps each role to its task name and stop file; Get-T reads a task."""
    rows = "; ".join(f"{ps_quote(role)}=@({ps_quote(task_name(inv, host, role))},"
                     f"{ps_quote(role_log(inv, host, role) + '.stop')})"
                     for role in roles_in_order(host, True))
    return [f"$T=[ordered]@{{{rows}}}",
            f"function Get-T($r) {{ Get-ScheduledTask -TaskPath {ps_quote(TASK_PATH)} -TaskName $T[$r][0] -EA 0 }}"]


def task_stop_lines(inv, host, disable=False, remember=None):
    """First half of a stop: the role tasks of one PC (Windows) end politely.

    The stop file makes run_service end its service with Ctrl+C and wait for it;
    tasks still running after the wait get Stop-ScheduledTask. ``disable`` keeps
    the tasks from starting at the next boot (an explicit stop). ``remember`` is a
    file that receives the roles that were running, unless it already exists (an
    earlier deploy failed after its stop). On Linux only ``remember`` applies:
    stop_lines sends TERM, which run_service passes on.
    """
    if host.get("os", "windows") != "windows":
        if not remember:
            return []
        q = shlex.quote(remember)
        found = "; ".join(f"if pgrep -f {process_pattern(repo_of(inv, host), r)} >/dev/null; then echo {r}; fi"
                          for r in roles_in_order(host, True))
        return [f"[ -f {q} ] || {{ {found}; }} > {q}"]
    lines = task_table(inv, host)
    if remember:
        lines.append(f"if (!(Test-Path -LiteralPath {ps_quote(remember)})) {{ Set-Content -LiteralPath "
                     f"{ps_quote(remember)} -Encoding ascii -Value @(@($T.Keys) | Where-Object "
                     "{ (Get-T $_).State -eq 'Running' }) }")
    if disable:
        lines.append("foreach ($r in @($T.Keys)) { $x=Get-T $r; if ($x) { $x | Disable-ScheduledTask | Out-Null } }")
    lines += ["foreach ($r in @($T.Keys)) { if ((Get-T $r).State -eq 'Running') { "
              "New-Item -ItemType File -Force -Path $T[$r][1] | Out-Null } }",
              f"for ($i=0; $i -lt {STOP_WAIT_HALF_SECONDS}; $i++) {{ $run=@(@($T.Keys) | Where-Object "
              "{ (Get-T $_).State -eq 'Running' }); if (!$run.Count) { break }; Start-Sleep -m 500 }",
              "foreach ($r in $run) { Get-T $r | Stop-ScheduledTask }",
              "Write-Output ('tasks stopped: ' + @($T.Keys).Count)"]
    return ["; ".join(lines)]


def stop_lines(inv, host):
    """Second half of a stop: no process of this checkout's roles is left; fails when one survives."""
    lines = [line for role in roles_in_order(host, True)
             for line in match_lines(host, role, "stop", repo_of(inv, host))]
    if host.get("os", "windows") == "windows":
        lines += ["for ($i=0; $i -lt 20; $i++) { $left=@($all | Where-Object { $_ -and (Get-Process -Id $_.ProcessId "
                  "-ErrorAction SilentlyContinue) }); if (!$left.Count) { break }; Start-Sleep -Milliseconds 500 }",
                  "if ($left.Count) { throw ('still running: ' + ($left.ProcessId -join ',')) }"]
        # One statement: cmd.exe takes at most 8191 characters, and only cmdlets run here.
        lines = ["; ".join(lines)]
    return lines


def stop_commands(inv, host, disable=False, remember=None):
    """A whole stop of one PC: polite task stop, then the process check."""
    return [task_stop_lines(inv, host, disable, remember), stop_lines(inv, host)]


def status_commands(inv, host):
    """One command per role (task state on Windows, then its processes)."""
    commands = []
    for role in roles_in_order(host):
        lines = []
        if host.get("os", "windows") == "windows":
            lines.append(f"$t=Get-ScheduledTask {ps_task(inv, host, role)} -EA 0; "
                         f"Write-Output ({ps_quote(role + ' task: ')} + $(if ($t) {{ [string]$t.State + ', last result ' "
                         "+ ($t | Get-ScheduledTaskInfo).LastTaskResult } else { 'not registered' }))")
        commands.append(lines + match_lines(host, role, "status", repo_of(inv, host)))
    return commands


CLONE_URL = "https://github.com/YehorBabenko88/trade.git"
COMMIT = re.compile(r"[0-9a-f]{40}")
# A branch, tag or commit name for git: no leading dash, no revision operators.
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
OPERATOR_REPO = pathlib.Path(__file__).resolve().parents[2]


def resolve_ref(ref):
    """One exact commit for ``deploy --ref``, resolved here on the operator machine."""
    if COMMIT.fullmatch(ref):
        return ref
    if not REF.fullmatch(ref) or ".." in ref:
        raise InventoryError("--ref must be a commit, branch or tag name")
    try:
        done = subprocess.run(["git", "-C", str(OPERATOR_REPO), "rev-parse", "--verify", "--quiet",
                               "--end-of-options", ref + "^{commit}"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise InventoryError(f"cannot run git to resolve --ref: {exc}") from None
    commit = done.stdout.strip()
    if done.returncode != 0 or not COMMIT.fullmatch(commit):
        raise InventoryError(f"--ref {ref} is not a commit in {OPERATOR_REPO} (git fetch first, "
                             "or give origin/<branch> or a full commit id)")
    return commit


def deploy_files(inv, host):
    """Deployment records inside .git: never part of the checkout."""
    git = repo_of(inv, host).rstrip("/\\") + "/.git/"
    return git + "trade-deploy-previous", git + "trade-deploy-running"


def deploy_lines(inv, host, commit):
    """The deploy steps of one PC as (step, lines), run in this order.

    ``prepare`` changes nothing that runs (clone if missing, fetch, venv); ``stop``
    records the running roles and stops them; ``install`` records the previous
    commit, checks out exactly ``commit`` and installs the packages into the
    stopped .venv; ``start`` starts the recorded roles again.
    """
    if not COMMIT.fullmatch(commit):
        raise InventoryError("deploy needs an exact commit")
    repo = repo_of(inv, host)
    py = venv_creator(host)
    vpy = venv_python(inv, host)
    previous, running = deploy_files(inv, host)
    # Research workers get Math's optional numerical extra; others the bare core.
    math_pkg = repo + ("/math[research]" if host.get("research_extras") else "/math")
    if host.get("os", "windows") == "windows":
        r, c = ps_quote(repo), ps_quote(commit + "^{commit}")
        missing = f"commit {commit} is not on origin: push it, then deploy again"
        steps = [
            ("prepare", ["$env:GIT_TERMINAL_PROMPT='0'; $env:GCM_INTERACTIVE='Never'; $env:PIP_NO_INPUT='1'",
                         f"if (!(Test-Path {ps_quote(repo + '/.git')})) {{ git clone {CLONE_URL} {r} }}",
                         f"git -C {r} fetch --quiet origin",
                         f"git -C {r} rev-parse --verify --quiet {c} | Out-Null; if ($LASTEXITCODE -ne 0) "
                         f"{{ $global:LASTEXITCODE=0; git -C {r} fetch --quiet origin {ps_quote(commit)} }}",
                         f"git -C {r} rev-parse --verify --quiet {c} | Out-Null; if ($LASTEXITCODE -ne 0) "
                         f"{{ throw {ps_quote(missing)} }}",
                         f"if (!(Test-Path {ps_quote(vpy)})) {{ {py} -m venv {ps_quote(repo + '/.venv')} }}"]),
            ("stop tasks", task_stop_lines(inv, host, remember=running)),
            ("stop", stop_lines(inv, host)),
            ("install", ["$env:GIT_TERMINAL_PROMPT='0'; $env:PIP_NO_INPUT='1'",
                         f"$cur=(git -C {r} rev-parse HEAD); if ($cur -ne {ps_quote(commit)}) "
                         f"{{ Set-Content -LiteralPath {ps_quote(previous)} -Encoding ascii -Value $cur }}",
                         f"git -C {r} checkout --quiet --detach {ps_quote(commit)}",
                         f"& {ps_quote(vpy)} -m pip install -q -r {ps_quote(repo + '/grid/requirements.txt')}",
                         f"& {ps_quote(vpy)} -m pip install -q {ps_quote(math_pkg)} {ps_quote(repo + '/terminan')}"]),
        ]
        for role in roles_in_order(host):
            steps.append(("start " + role, [
                f"if (@(Get-Content -LiteralPath {ps_quote(running)} -ErrorAction SilentlyContinue) -contains "
                f"{ps_quote(role)}) {{ " + "; ".join(start_lines(inv, host, role)) + " }"]))
        steps.append(("start", [f"Remove-Item -LiteralPath {ps_quote(running)} -ErrorAction SilentlyContinue; "
                                f"Write-Output {ps_quote('at ' + commit)}"]))
        return steps
    q = shlex.quote
    steps = [
        ("prepare", ["export GIT_TERMINAL_PROMPT=0 GCM_INTERACTIVE=Never PIP_NO_INPUT=1",
                     f"[ -d {q(repo + '/.git')} ] || git clone {CLONE_URL} {q(repo)}",
                     f"git -C {q(repo)} fetch --quiet origin",
                     f"git -C {q(repo)} rev-parse --verify --quiet {q(commit + '^{commit}')} >/dev/null "
                     f"|| git -C {q(repo)} fetch --quiet origin {commit}",
                     f"git -C {q(repo)} rev-parse --verify --quiet {q(commit + '^{commit}')} >/dev/null "
                     f"|| {{ echo {q(f'commit {commit} is not on origin: push it, then deploy again')} >&2; exit 1; }}",
                     f"[ -x {q(vpy)} ] || {py} -m venv {q(repo + '/.venv')}"]),
        ("stop tasks", task_stop_lines(inv, host, remember=running)),
        ("stop", stop_lines(inv, host)),
        ("install", ["export GIT_TERMINAL_PROMPT=0 PIP_NO_INPUT=1",
                     f"cur=$(git -C {q(repo)} rev-parse HEAD)",
                     f"[ \"$cur\" = {commit} ] || printf '%s\\n' \"$cur\" > {q(previous)}",
                     f"git -C {q(repo)} checkout --quiet --detach {commit}",
                     f"{q(vpy)} -m pip install -q -r {q(repo + '/grid/requirements.txt')}",
                     f"{q(vpy)} -m pip install -q {q(math_pkg)} {q(repo + '/terminan')}"]),
    ]
    for role in roles_in_order(host):
        steps.append(("start " + role, [f"if grep -qx {role} {q(running)} 2>/dev/null; then ( "
                                        + "; ".join(start_lines(inv, host, role)) + " ); fi"]))
    steps.append(("start", [f"rm -f {q(running)}", f"echo at {commit}"]))
    return steps


def run_deploy(inv, args, out, commit):
    """Every selected PC checks out exactly ``commit``; a failed PC is named with its step."""
    hosts = selected(inv, args)
    say(out, f"deploy {commit}")
    plans = {h["name"]: [(step, remote_script(h, lines)) for step, lines in deploy_lines(inv, h, commit) if lines]
             for h in hosts}
    if args.dry_run:
        for host in hosts:
            for step, command in plans[host["name"]]:
                say(out, f"{host['name']} [{step}]: ssh {host['ssh']} {command}")
        return 0
    timeout = max(args.timeout, 1800)

    def go(host):
        for step, command in plans[host["name"]]:
            code, stdout, stderr = ssh(args, host, command, timeout if step in ("prepare", "install")
                                       else max(args.timeout, STOP_TIMEOUT))
            if code != 0:
                return step, (stderr or stdout).strip()[-500:] or f"exit {code}"
        return None, None

    failed = {}
    for name, (step, error) in fan_out(hosts, go).items():
        if step is None:
            say(out, f"{name:12} ok    at {commit[:12]}")
            continue
        failed[name] = step
        stopped = step != "prepare"
        say(out, f"{name:12} FAIL  at step {step}: {error}"
                 + ("\n             its roles stay stopped; fix and run deploy again (they are started"
                    " again then), or rollback" if stopped else "\n             nothing was changed on this PC"))
    if failed:
        say(out, f"deploy of {commit[:12]} failed on {len(failed)}/{len(hosts)} PC(s): "
                 + ", ".join(f"{n} ({s})" for n, s in sorted(failed.items()))
                 + "; the PCs may now run different commits (see  check)")
        return 1
    say(out, f"all {len(hosts)} PC(s) at {commit}")
    return 0


def run_rollback(inv, args, out):
    """Deploy the commit every selected PC recorded before its last deploy."""
    hosts = selected(inv, args)
    if args.dry_run:
        say(out, "plan  read .git/trade-deploy-previous on every PC, then deploy that one commit")
        return 0

    def read(host):
        previous, _ = deploy_files(inv, host)
        lines = ([f"Get-Content -LiteralPath {ps_quote(previous)}"] if host.get("os", "windows") == "windows"
                 else [f"cat {shlex.quote(previous)}"])
        code, stdout, stderr = ssh(args, host, remote_script(host, lines), args.timeout)
        value = stdout.strip().splitlines()[-1].strip() if code == 0 and stdout.strip() else ""
        return value if COMMIT.fullmatch(value) else None

    found = fan_out(hosts, read)
    missing = sorted(n for n, c in found.items() if c is None)
    if missing:
        say(out, "FAIL  no previous deploy recorded on: " + ", ".join(missing) + " (use  deploy --ref <commit>)")
        return 1
    commits = set(found.values())
    if len(commits) != 1:
        say(out, "FAIL  the PCs recorded different previous commits: "
                 + ", ".join(f"{n}={c[:12]}" for n, c in sorted(found.items())) + " (use  deploy --ref <commit>)")
        return 1
    return run_deploy(inv, args, out, commits.pop())


def coordinator(inv):
    return next(h for h in inv["hosts"] if h["name"] == inv["coordinator"])


def ssh(args, host, command, timeout, stdin_text=None):
    options = list(SSH_OPTIONS)
    if getattr(args, "unattended", False):
        options[-1] = "StrictHostKeyChecking=yes"
    if host.get("identity_file"):
        options += ["-i", host["identity_file"], "-o", "IdentitiesOnly=yes"]
    argv = [args.ssh, *options, host["ssh"], command]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout,
                              input=stdin_text if stdin_text is not None else "")
        return done.returncode, done.stdout, done.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except OSError as exc:
        return 127, "", f"cannot run ssh: {exc}"


def capacity(row):
    """Grid's capacity_score with default limits; 0 when the PC must not take work."""
    try:
        if (row["disk_free"] < MIN_DISK_GB * 1024 ** 3 or row["cpu_pct"] >= CPU_LIMIT
                or row["ram_pct"] >= RAM_LIMIT):
            return 0.0
        cores = max(1, row["cpu_count"] - RESERVE_CORES)
        return (cores * max(0.05, 1 - row["cpu_pct"] / 100)
                * max(0.05, row["ram_available"] / row["ram_total"])
                * max(0.25, min(1.0, row["disk_free"] / max(row["disk_total"], 1))))
    except (KeyError, TypeError, ZeroDivisionError):
        return 0.0


def selected(inv, args):
    if not args.hosts:
        return inv["hosts"]
    wanted = args.hosts.split(",")
    unknown = sorted(set(wanted) - {h["name"] for h in inv["hosts"]})
    if unknown:
        raise InventoryError("unknown hosts: " + ", ".join(unknown))
    return [h for h in inv["hosts"] if h["name"] in wanted]


def fan_out(hosts, fn):
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
        return dict(zip([h["name"] for h in hosts], pool.map(fn, hosts)))


def cmd_check(inv, args, out, need_coordinator=True, require_install_permissions=False, require_same_commit=False):
    def probe(host):
        # The probe goes over stdin: no quoting differences between cmd.exe and sh.
        command = f'{python_cmd(host)} - "{repo_of(inv, host)}" "{grid_host(inv, host)}" {inv["coordinator_port"]}'
        code, stdout, stderr = ssh(args, host, command, args.timeout, stdin_text=PROBE)
        if code != 0:
            return {"reachable": False, "error": (stderr or stdout).strip()[-300:] or f"exit {code}"}
        try:
            row = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"reachable": True, "error": "unexpected probe output"}
        row["reachable"] = True
        return row

    rows = fan_out(selected(inv, args), probe)
    scores = {n: capacity(r) for n, r in rows.items() if r.get("reachable")}
    total = sum(scores.values())
    failed = 0
    for name, row in rows.items():
        if not row.get("reachable") or row.get("error"):
            failed += 1
            print(f"{name:12} FAIL  {row.get('error')}", file=out)
            continue
        share = 100 * scores[name] / total if total else 0.0
        ram = row.get("ram_total")
        print(f"{name:12} ok    cores={row.get('cpu_count')} "
              f"cpu={row.get('cpu_pct', '?')}% ram={'?' if ram is None else round(ram / 1024 ** 3, 1)}GiB "
              f"disk_free={round(row.get('disk_free', 0) / 1024 ** 3, 1)}GiB python={row.get('python')} "
              f"py3.13={'yes' if row.get('python313') else 'NO'} "
              f"commit={(row.get('commit') or 'none')[:8]} coordinator={'yes' if row.get('coordinator_reachable') else 'NO'} "
              f"share={share:.1f}%", file=out)
        if (need_coordinator and not row.get("coordinator_reachable")) or not row.get("python313") \
                or (need_coordinator and not row.get("commit")):
            failed += 1
        if require_install_permissions and row.get("windows_admin") is False:
            host = next(h for h in inv["hosts"] if h["name"] == name)
            touches_firewall = bool(firewall_lines(inv, host, db_settings(inv)))
            manages_db = name == inv["coordinator"] and db_settings(inv).get("mode", "managed") == "managed"
            if touches_firewall or manages_db:
                say(out, f"{name:12} FAIL  Windows administrative rights required for database or firewall setup")
                failed += 1
    commits = {name: row.get("commit") for name, row in rows.items()
               if row.get("reachable") and not row.get("error") and row.get("commit")}
    if len(set(commits.values())) > 1:
        say(out, f"{'commits':12} {'FAIL ' if require_same_commit else 'note '} the PCs run different commits: "
                 + ", ".join(f"{n}={c[:8]}" for n, c in sorted(commits.items()))
                 + " (deploy --ref <commit> puts all on one)")
        failed += require_same_commit
    for host in inv["hosts"]:
        if "terminan" in host.get("roles", ()) and host["name"] in rows:
            # Where to open the trading terminal from any PC of the network (LAN or Tailscale).
            say(out, f"{'terminan':12} http://{url_host(service_address(host))}:{inv['terminan_port']}/ "
                     f"({host['name']}; login with terminan_access_token)")
    if args.json:
        print(json.dumps({"hosts": rows, "capacity_share": {n: (s / total if total else 0.0)
                                                            for n, s in scores.items()}}), file=out)
    return 1 if failed else 0


def run_each(inv, args, out, lines_for, timeout):
    hosts = selected(inv, args)
    commands = {h["name"]: [remote_script(h, lines) for lines in lines_for(h) if lines] for h in hosts}
    if args.dry_run:
        for name, cmds in commands.items():
            for c in cmds:
                print(f"{name}: ssh {next(h['ssh'] for h in hosts if h['name'] == name)} {c}", file=out)
        return 0

    def go(host):
        results = []
        for command in commands[host["name"]]:
            code, stdout, stderr = ssh(args, host, command, timeout)
            results.append((code, (stdout + stderr).strip()))
            if code != 0:
                break
        return results

    failed = 0
    for name, results in fan_out(hosts, go).items():
        for code, text in results:
            print(f"{name:12} {'ok  ' if code == 0 else 'FAIL'} {text[-500:]}", file=out)
            failed += code != 0
    return 1 if failed else 0


def roles_in_order(host, reverse=False):
    roles = [r for r in ROLES if r in host.get("roles", ["worker"])]
    if "terminan" in roles:
        roles.insert(roles.index("terminan"), "math")
    return list(reversed(roles)) if reverse else roles


# ---------------------------------------------------------------- install stages

DB_DEFAULTS = {"name": "trade_test", "role": "trade_grid", "port": 5432, "admin": "postgres",
               "allow": ["100.64.0.0/10", "192.168.0.0/16"]}
CIDR = re.compile(r"[0-9a-fA-F:.]{2,39}/[0-9]{1,3}")
IDENT = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def db_settings(inv):
    db = {**DB_DEFAULTS, **(inv.get("database") or {})}
    if not (IDENT.fullmatch(str(db["name"])) and IDENT.fullmatch(str(db["role"]))
            and IDENT.fullmatch(str(db["admin"]))):
        raise InventoryError("database name, role and admin must be lower-case identifiers")
    if db["role"] == db["admin"]:
        raise InventoryError("database role and administrator must be different")
    if db.get("mode", "managed") not in ("managed", "existing"):
        raise InventoryError("database mode must be managed or existing")
    if type(db["port"]) is not int or not 1 <= db["port"] <= 65535:
        raise InventoryError("database port must be a port number")
    if type(db["allow"]) is not list or not all(type(c) is str and CIDR.fullmatch(c) for c in db["allow"]):
        raise InventoryError("database allow must be a list of networks like 100.64.0.0/10")
    # Only for a PostgreSQL that is not a Windows service (automatic mode finds the service).
    if "hba_file" in db and (type(db["hba_file"]) is not str or not REPO.fullmatch(db["hba_file"])):
        raise InventoryError("database hba_file must be a path")
    if "reload_command" in db and (type(db["reload_command"]) is not list or not db["reload_command"]
                                   or not all(type(a) is str for a in db["reload_command"])):
        raise InventoryError("database reload_command must be a list of strings")
    return db


def secrets_path(args):
    path = pathlib.Path(args.inventory)
    return path.with_name(path.stem + ".secrets.json")


SECRET_KEYS = ("db_password", "grid_token", "terminan_access_token", "terminan_operator_token", "math_service_token",
               "grid_read_token", "grid_operator_token")
# Added after the first release: generated into an otherwise valid older secrets file.
LATER_SECRET_KEYS = ("math_service_token", "grid_read_token", "grid_operator_token")
TOKEN_VALUE = re.compile(r"[A-Za-z0-9_-]{32,128}")


def protect_file(path):
    """Restrict secrets before writing them; a failed ACL command is fatal."""
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    try:
        user = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True,
                              text=True, check=True, timeout=15)
        sid = re.search(r'"(S-1-[0-9-]+)"', user.stdout)
        if not sid:
            raise InventoryError("cannot determine the current user's SID")
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", "*" + sid[1] + ":F",
                        "/grant:r", "*S-1-5-18:F", "/grant:r", "*S-1-5-32-544:F"],
                       capture_output=True, check=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        raise InventoryError(f"cannot restrict permissions of {path}") from None


def load_secrets(args, create=False, database_password=None):
    """The generated passwords and tokens, kept next to the inventory and reused."""
    if getattr(args, "dry_run", False):
        return {key: "dry-run-" + "x" * 32 for key in SECRET_KEYS}
    path = secrets_path(args)
    try:
        if path.exists():
            protect_file(path)
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = None
    except (OSError, ValueError) as exc:
        raise InventoryError(f"cannot read {path}: {exc}") from None
    creating = data is None
    if creating:
        if not create:
            raise InventoryError(f"{path} is missing: run the db stage first")
        data = {}
    if type(data) is not dict:
        raise InventoryError(f"{path} must be a JSON object")
    if database_password is not None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", database_password):
            raise InventoryError("TRADE_CLUSTER_DB_PASSWORD must be 32..128 URL-safe characters")
        if not creating and data.get("db_password") != database_password:
            raise InventoryError("TRADE_CLUSTER_DB_PASSWORD differs from the saved database password")
    changed = False
    for key in SECRET_KEYS:
        value = data.get(key)
        if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", value):
            # Add the new service token to an otherwise valid old inventory
            # without changing its database password or existing tokens.
            if not ((creating and create) or (key in LATER_SECRET_KEYS and value is None)):
                raise InventoryError(f"{path}: {key} is missing or invalid")
            data[key] = database_password if key == "db_password" and database_password else secrets.token_urlsafe(32)
            changed = True
    credentials = data.get("node_credentials", {})
    if type(credentials) is not dict or any(
            type(name) is not str or not NAME.fullmatch(name)
            or type(value) is not str or not TOKEN_VALUE.fullmatch(value)
            for name, value in credentials.items()):
        raise InventoryError(f"{path}: node_credentials is invalid")
    if changed:
        write_secrets(path, data)
    return data


def write_secrets(path, data):
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            protect_file(tmp)
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save_node_credential(args, name, credential):
    """Keep a worker's coordinator-issued credential for later config runs."""
    data = load_secrets(args)
    data["node_credentials"] = {**data.get("node_credentials", {}), name: credential}
    write_secrets(secrets_path(args), data)
    return data


def with_params(script, params):
    """Prefix a stdin script with its parameters; secrets stay off command lines."""
    return "import json\nP = json.loads(" + repr(json.dumps(params)) + ")\n" + script


def run_python(args, inv, host, script, params, timeout, venv=True):
    py = venv_python(inv, host) if venv else python_cmd(host)
    command = f'"{py}" -' if host.get("os", "windows") == "windows" else f"{shlex.quote(py)} -"
    if args.dry_run:
        return 0, json.dumps({"ok": True, "dry_run": True})
    code, stdout, stderr = ssh(args, host, command, timeout, stdin_text=with_params(script, params))
    return code, (stdout.strip().splitlines() or [""])[-1] if code == 0 else (stderr or stdout).strip()[-600:]


def parse_result(code, text):
    if code != 0:
        return {"ok": False, "error": text or f"exit {code}"}
    try:
        out = json.loads(text)
        return out if type(out) is dict else {"ok": False, "error": "unexpected output"}
    except ValueError:
        return {"ok": False, "error": "unexpected output: " + text[-300:]}


DB_SCRIPT = r'''
import sys
try:
    import psycopg
    from psycopg import sql
except ImportError:
    print(json.dumps({"ok": False, "error": "psycopg missing: run the deploy stage first"})); sys.exit(0)
out = {"ok": False}
def done():
    print(json.dumps(out, default=str)); sys.exit(0)
try:
    su = psycopg.connect(host="127.0.0.1", port=P["port"], user=P["admin"],
                         password=P["admin_password"], dbname="postgres",
                         autocommit=True, connect_timeout=10)
except Exception as exc:
    out["error"] = "superuser login failed: " + str(exc).strip()[-300:]; done()
with su:
    out["server_version"] = su.execute("SHOW server_version").fetchone()[0]
    existing_owner = su.execute(
        "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=%s", (P["name"],)
    ).fetchone()
    if existing_owner and existing_owner[0] != P["role"]:
        out["error"] = "existing database is owned by a different PostgreSQL role"; done()
    exists = su.execute(
        "SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls FROM pg_roles WHERE rolname=%s",
        (P["role"],),
    ).fetchone()
    if exists and exists[0]:
        out["error"] = "existing application role has administrative PostgreSQL privileges"; done()
    if not exists:
        su.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(P["role"]), sql.Literal(P["password"])))
    out["role"] = "existing role retained" if exists else "created"
    if existing_owner:
        out["database"] = "exists"
    else:
        su.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(
            sql.Identifier(P["name"]), sql.Identifier(P["role"])))
        out["database"] = "created"
    out["listen_addresses"] = su.execute("SHOW listen_addresses").fetchone()[0]
    hba = su.execute("SHOW hba_file").fetchone()[0]
    want = ["host %s %s %s scram-sha-256" % (P["name"], P["role"], c) for c in P["allow"]]
    try:
        with open(hba, encoding="utf-8") as f:
            text = f.read()
        have = {" ".join(line.split()) for line in text.splitlines()}
        missing = [w for w in want if w not in have]
        if missing:
            with open(hba, "a", encoding="utf-8") as f:
                f.write(("" if text.endswith("\n") else "\n")
                        + "# trade cluster: uni/scripts/cluster.py\n" + "\n".join(missing) + "\n")
            su.execute("SELECT pg_reload_conf()")
        out["pg_hba"] = "added %d line(s)" % len(missing) if missing else "already allowed"
    except OSError as exc:
        out["error"] = "cannot update %s: %s (run the db stage as an administrator)" % (hba, exc); done()
try:
    with psycopg.connect(host="127.0.0.1", port=P["port"], user=P["role"], password=P["password"],
                         dbname=P["name"], autocommit=True, connect_timeout=10) as c:
        c.execute("CREATE TABLE IF NOT EXISTS install_check(id bigserial PRIMARY KEY, host text NOT NULL,"
                  " at timestamptz NOT NULL DEFAULT now())")
        c.execute("INSERT INTO install_check(host) VALUES (%s)", (P["host"],))
        out["test_rows"] = c.execute("SELECT count(*) FROM install_check").fetchone()[0]
except Exception as exc:
    out["error"] = "login as %s failed: %s" % (P["role"], str(exc).strip()[-300:]); done()
if out["listen_addresses"].strip() in ("localhost", "127.0.0.1", "::1", ""):
    out["error"] = ("PostgreSQL listens only on %s: set listen_addresses = '*' in postgresql.conf "
                    "and restart the PostgreSQL service" % out["listen_addresses"]); done()
out["ok"] = True
done()
'''

# Automatic mode: no superuser password. An administrator on the coordinator PC
# lets the superuser log in from 127.0.0.1 without a password for the time the db
# stage needs, then removes exactly that line again. Only the marked line is
# added and removed; the rest of pg_hba.conf, including the lines the db stage
# adds for the system's role, stays as it is. A copy is kept as .trade-backup.
TRUST_SCRIPT = r'''
import os, re, shutil, socket, subprocess, sys, time
MARK = b"# trade-cluster-temporary"
out = {"ok": False}
def done():
    print(json.dumps(out)); sys.exit(0)
hba, reload = P.get("hba_file"), P.get("reload_command")
if not hba:
    if os.name != "nt":
        out["error"] = ("automatic mode finds PostgreSQL as a Windows service; elsewhere set "
                        "database.hba_file and database.reload_command"); done()
    ps = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                         "Get-CimInstance Win32_Service | Where-Object Name -like 'postgresql*' | "
                         "ForEach-Object { $_.Name + '|' + $_.PathName }"],
                        capture_output=True, text=True, timeout=120)
    rows = [l.strip() for l in ps.stdout.splitlines() if "|" in l]
    if len(rows) != 1:
        out["error"] = "expected one PostgreSQL service, found %d" % len(rows); done()
    name, path = rows[0].split("|", 1)
    data = re.search(r'-D\s+"([^"]+)"', path) or re.search(r"-D\s+(\S+)", path)
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name) or not data:
        out["error"] = "cannot read the PostgreSQL service: " + rows[0][:200]; done()
    hba = os.path.join(data.group(1), "pg_hba.conf")
    reload = ["powershell", "-NoProfile", "-NonInteractive", "-Command", "Restart-Service -Name " + name]
    out["service"] = name
out["hba_file"] = hba
try:
    with open(hba, "rb") as f:
        lines = f.read().splitlines(keepends=True)
    kept = [l for l in lines if MARK not in l]
    if P["action"] == "open":
        if not os.path.exists(hba + ".trade-backup"):
            shutil.copy2(hba, hba + ".trade-backup")
        eol = b"\r\n" if lines and lines[0].endswith(b"\r\n") else b"\n"
        new = [b"host all " + P["admin"].encode() + b" 127.0.0.1/32 trust " + MARK + eol] + kept
    else:
        new = kept
    # Rewritten in place: owner and permissions (the PostgreSQL service account's
    # access on Windows) stay exactly as they were.
    with open(hba, "r+b") as f:
        f.seek(0)
        f.writelines(new)
        f.truncate()
        f.flush()
        os.fsync(f.fileno())
except OSError as exc:
    out["error"] = "cannot change %s: %s (the SSH user must be an administrator)" % (hba, exc); done()
done_reload = subprocess.run(reload, capture_output=True, text=True, timeout=180)
if done_reload.returncode != 0:
    out["error"] = "reload failed: " + (done_reload.stderr or done_reload.stdout).strip()[-300:]; done()
deadline = time.time() + 60
while time.time() < deadline:
    try:
        socket.create_connection(("127.0.0.1", P["port"]), timeout=2).close(); break
    except OSError:
        time.sleep(1)
time.sleep(2)
out["ok"] = True
done()
'''


CONFIG_SCRIPT = r'''
import os, re, subprocess, sys, tempfile
out = {"ok": True, "files": []}
for path, content in P["files"].items():
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            if os.name == "nt":
                user = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True,
                                      text=True, check=True, timeout=15)
                sid = re.search(r'"(S-1-[0-9-]+)"', user.stdout)
                if not sid:
                    raise RuntimeError("cannot determine current user SID")
                subprocess.run(["icacls", tmp, "/inheritance:r", "/grant:r", "*" + sid[1] + ":F",
                                "/grant:r", "*S-1-5-18:F", "/grant:r", "*S-1-5-32-544:F"],
                               capture_output=True, check=True, timeout=15)
            else:
                os.chmod(tmp, 0o600)
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    out["files"].append(path)
if P.get("dsn"):
    try:
        import psycopg
        with psycopg.connect(P["dsn"], connect_timeout=10, autocommit=True) as c:
            if P.get("verify_write"):
                c.execute("CREATE TEMP TABLE trade_install_probe (ok boolean)")
                c.execute("INSERT INTO trade_install_probe VALUES (true)")
            else:
                c.execute("SELECT 1")
        out["database"] = "login ok"
    except Exception as exc:
        out["ok"] = False
        out["error"] = "database login failed: " + str(exc).strip()[-300:]
print(json.dumps(out))
'''

HTTP_SCRIPT = r'''
import os, urllib.request
token = ""
for line in open(P["envfile"], encoding="utf-8"):
    if line.startswith("GRID_SHARED_TOKEN="):
        token = line.split("=", 1)[1].strip()
body = json.dumps(P.get("body") or {}).encode()
req = urllib.request.Request(P["url"], method=P["method"],
                             data=body if P["method"] == "POST" else None,
                             headers={"x-grid-token": token, "content-type": "application/json"})
try:
    with urllib.request.urlopen(req, timeout=15) as r:
        print(json.dumps({"ok": True, "status": r.status, "body": json.loads(r.read() or b"null")}))
except Exception as exc:
    print(json.dumps({"ok": False, "error": str(exc)[-300:]}))
'''


def coordinator_address(inv):
    return service_address(coordinator(inv))


def env_files(inv, host, sec, db):
    """The files ``config`` writes on one PC."""
    repo = repo_of(inv, host).rstrip("/\\")
    roles = host.get("roles", ["worker"])
    is_control = host["name"] == inv["coordinator"]
    lines = [f"NODE_ID={host['name']}",
             f"NODE_ROLE={'CONTROL' if is_control else 'WORKER'}",
             f"COORDINATOR_PORT={inv['coordinator_port']}",
             f"COORDINATOR_URL={grid_url(inv, host)}"]
    if is_control:
        # Audit H1: the administrative token stays on the coordinator PC. The
        # coordinator also checks Terminan's read-only and operator tokens.
        lines += [f"GRID_SHARED_TOKEN={sec['grid_token']}",
                  f"GRID_READ_TOKEN={sec['grid_read_token']}",
                  f"GRID_OPERATOR_TOKEN={sec['grid_operator_token']}"]
    credential = (sec.get("node_credentials") or {}).get(host["name"])
    if "worker" in roles and credential:
        # This PC's own credential (see stage_enroll); never another PC's.
        lines.append(f"NODE_CREDENTIAL={credential}")
    if "market_symbols" in inv:
        symbols = json.dumps(inv["market_symbols"], separators=(",", ":"))
        if host.get("os") == "linux":
            symbols = shlex.quote(symbols)
        lines.append("MARKET_SYMBOLS=" + symbols)
    dsn = None
    if is_control or "archive" in roles:
        # Workers are database-less by design; only these PCs get the address.
        dsn = (f"postgresql://{db['role']}:{sec['db_password']}@"
               f"{url_host(grid_host(inv, host))}:{db['port']}/{db['name']}")
        lines.append(f"POSTGRES_DSN={dsn}")
    files = {repo + "/grid/.env": "\n".join(lines) + "\n"}
    if "terminan" in roles:
        math_port = inv.get("math_service_port", 18780)
        files[repo + "/math/.env"] = (
            "MATH_SERVICE_HOST=127.0.0.1\n"
            f"MATH_SERVICE_PORT={math_port}\n"
            f"MATH_SERVICE_TOKEN={sec['math_service_token']}\n")
        files[repo + "/terminan/.env"] = (
            f"TERMINAN_GRID_URL={grid_url(inv, host)}\n"
            f"TERMINAN_MATH_URL=http://127.0.0.1:{math_port}\n"
            f"TERMINAN_MATH_TOKEN={sec['math_service_token']}\n"
            f"TERMINAN_GRID_TOKEN={sec['grid_read_token']}\n"
            f"TERMINAN_GRID_OPERATOR_TOKEN={sec['grid_operator_token']}\n"
            f"TERMINAN_ACCESS_TOKEN={sec['terminan_access_token']}\n"
            f"TERMINAN_CONTROL_TOKEN={sec['terminan_operator_token']}\n")
    return files, dsn


def firewall_ports(inv, host, db):
    if host.get("os", "windows") != "windows" or not inv.get("manage_windows_firewall", True):
        return []
    ports = []
    if host["name"] == inv["coordinator"]:
        ports.append(("trade-grid-coordinator", inv["coordinator_port"]))
        if db.get("mode", "managed") == "managed":
            ports.append(("trade-postgresql", db["port"]))
    if "terminan" in host.get("roles", []):
        ports.append(("trade-terminan", inv["terminan_port"]))
    return ports


def firewall_lines(inv, host, db, owner=None):
    remote = ",".join(db["allow"] + ["LocalSubnet"])
    if owner:
        description = ps_quote(f"Trade installer journal {owner}")
        return [
            f"$rule = Get-NetFirewallRule -Name {ps_quote(name + '-' + owner)} -ErrorAction SilentlyContinue; "
            f"if (!$rule) {{ New-NetFirewallRule -Name {ps_quote(name + '-' + owner)} "
            f"-DisplayName {ps_quote(name + '-' + owner)} -Description {description} "
            f"-Direction Inbound -Protocol TCP -LocalPort {port} -RemoteAddress {remote} "
            f"-Action Allow | Out-Null }} elseif ($rule.Description -ne {description}) "
            f"{{ throw 'Firewall rule ownership mismatch' }}"
            for name, port in firewall_ports(inv, host, db)
        ]
    return [f"if (!(Get-NetFirewallRule -DisplayName {ps_quote(name)} -ErrorAction SilentlyContinue)) {{ "
            f"New-NetFirewallRule -DisplayName {ps_quote(name)} -Direction Inbound -Protocol TCP "
            f"-LocalPort {port} -RemoteAddress {remote} -Action Allow | Out-Null }}; "
            f"Write-Output 'firewall allow rule {name} ({port}) configured'"
            for name, port in firewall_ports(inv, host, db)]


def firewall_journal(inv, args, create=False):
    """Persist the rule owner before the first remote creation, including retries."""
    inventory = pathlib.Path(args.inventory)
    path = inventory.with_name(inventory.stem + ".firewall.json")
    if args.dry_run:
        return "0" * 24
    try:
        with path.open(encoding="utf-8") as contents:
            data = json.load(contents)
    except FileNotFoundError:
        if not create:
            raise InventoryError("firewall journal is missing") from None
        data = {"owner": secrets.token_hex(12), "inventory": inv}
        try:
            with path.open("x", encoding="utf-8") as contents:
                protect_file(path)
                json.dump(data, contents, sort_keys=True)
                contents.flush()
                os.fsync(contents.fileno())
        except FileExistsError:
            return firewall_journal(inv, args)
        return data["owner"]
    except (OSError, ValueError):
        raise InventoryError("cannot read firewall journal") from None
    if (not isinstance(data, dict) or data.get("inventory") != inv
            or not isinstance(data.get("owner"), str) or not re.fullmatch(r"[a-f0-9]{24}", data["owner"])):
        raise InventoryError("firewall journal is invalid or belongs to a different inventory")
    return data["owner"]


def cleanup_firewall(inv, args, out):
    owner = firewall_journal(inv, args)
    db = db_settings(inv)
    description = ps_quote(f"Trade installer journal {owner}")

    def commands(host):
        return [[
            f"$rule = Get-NetFirewallRule -Name {ps_quote(name + '-' + owner)} -ErrorAction SilentlyContinue",
            f"if ($rule) {{ if ($rule.Description -ne {description}) "
            "{ throw 'Firewall rule ownership mismatch' }; $rule | Remove-NetFirewallRule }",
        ] for name, _ in firewall_ports(inv, host, db)]

    return run_each(inv, args, out, commands, args.timeout)


def say(out, text):
    print(text, file=out, flush=True)


def stage_db(inv, args, out):
    db = db_settings(inv)
    if args.dry_run:
        say(out, f"{inv['coordinator']:12} plan  database mode {db.get('mode', 'managed')}")
        return 0
    if db.get("mode") == "existing":
        supplied = os.environ.get("TRADE_CLUSTER_DB_PASSWORD")
        sec = load_secrets(args, create=supplied is not None, database_password=supplied)
        host = coordinator(inv)
        _, dsn = env_files(inv, host, sec, db)
        result = parse_result(*run_python(args, inv, host, CONFIG_SCRIPT, {
            "files": {}, "dsn": dsn, "host": host["name"], "verify_write": True,
        }, args.timeout))
        if not result.get("ok"):
            say(out, f"{host['name']:12} FAIL  {result.get('error')}")
            return 1
        say(out, f"{host['name']:12} ok    existing database login and temporary write verified")
        return 0
    admin_password = os.environ.get("PGPASSWORD")
    if getattr(args, "unattended", False) and not admin_password:
        raise InventoryError("unattended managed database setup requires PGPASSWORD")
    sec = load_secrets(args, create=True)
    if admin_password is None:
        admin_password = getpass.getpass(
            f"PostgreSQL password of '{db['admin']}' on {inv['coordinator']} "
            "(Enter = automatic, without it; not stored): ")
    host = coordinator(inv)
    params = {**{k: db[k] for k in ("name", "role", "port", "admin", "allow")},
              "admin_password": admin_password or "", "password": sec["db_password"],
              "host": host["name"]}
    timeout = max(args.timeout, 300)
    if admin_password:
        res = parse_result(*run_python(args, inv, host, DB_SCRIPT, params, timeout))
    else:
        trust = {k: db[k] for k in ("admin", "port", "hba_file", "reload_command") if k in db}
        say(out, f"{host['name']:12} ..    automatic mode: {db['admin']} may log in from 127.0.0.1 "
                 "without a password for this stage only")
        opened = parse_result(*run_python(args, inv, host, TRUST_SCRIPT, {**trust, "action": "open"}, timeout))
        if not opened.get("ok"):
            say(out, f"{host['name']:12} FAIL  {opened.get('error')}")
            if opened.get("hba_file"):
                # It may have been changed before the failure: take the line out again.
                run_python(args, inv, host, TRUST_SCRIPT, {**trust, "action": "close"}, timeout)
            return 1
        try:
            res = parse_result(*run_python(args, inv, host, DB_SCRIPT, params, timeout))
        finally:
            closed = parse_result(*run_python(args, inv, host, TRUST_SCRIPT, {**trust, "action": "close"},
                                              timeout))
        if not closed.get("ok"):
            say(out, f"{host['name']:12} FAIL  could not remove the temporary login line from "
                     f"{closed.get('hba_file') or 'pg_hba.conf'}: {closed.get('error')}. Remove the line "
                     "ending with '# trade-cluster-temporary' by hand and restart PostgreSQL.")
            return 1
        say(out, f"{host['name']:12} ok    temporary login removed again ({closed.get('hba_file')})")
    if not res.get("ok"):
        say(out, f"{host['name']:12} FAIL  {res.get('error')}")
        return 1
    say(out, f"{host['name']:12} ok    PostgreSQL {res.get('server_version', '?')}: role {db['role']} "
             f"{res.get('role', '?')}, database {db['name']} {res.get('database', '?')}, "
             f"pg_hba {res.get('pg_hba', '?')}, test rows {res.get('test_rows', '?')}")
    say(out, f"secrets: {secrets_path(args)} (keep it private)")
    return 0


def stage_config(inv, args, out):
    db = db_settings(inv)
    sec = load_secrets(args)
    owner = firewall_journal(inv, args, create=True) if getattr(args, "journal_firewall", False) else None

    def go(host):
        files, dsn = env_files(inv, host, sec, db)
        res = parse_result(*run_python(args, inv, host, CONFIG_SCRIPT, {
            "files": files, "host": host["name"],
        }, args.timeout))
        if not res.get("ok"):
            return res
        res["notes"] = []
        for line in firewall_lines(inv, host, db, owner):
            if args.dry_run:
                continue
            code, stdout, stderr = ssh(args, host, remote_script(host, [line]), args.timeout)
            if code != 0:
                return {"ok": False, "error": "firewall: " + (stderr or stdout).strip()[-300:]}
            res["notes"].append(stdout.strip())
        if host.get("os", "windows") == "windows":
            for role in roles_in_order(host):
                if args.dry_run:
                    continue
                code, stdout, stderr = ssh(args, host, remote_script(host, register_lines(inv, host, role)),
                                           args.timeout)
                if code != 0:
                    return {"ok": False, "error": f"{role} task: " + (stderr or stdout).strip()[-300:]}
            res["notes"].append(f"{len(roles_in_order(host))} scheduled task(s)")
        return res

    hosts = selected(inv, args)
    configured = fan_out(hosts, go)

    def database_probe(host):
        _, dsn = env_files(inv, host, sec, db)
        if not dsn:
            return {"ok": True}
        return parse_result(*run_python(args, inv, host, CONFIG_SCRIPT, {
            "files": {}, "dsn": dsn, "host": host["name"],
        }, args.timeout))

    # Archive hosts must wait until the coordinator's firewall step finishes.
    if all(result.get("ok") for result in configured.values()):
        for name, result in fan_out(hosts, database_probe).items():
            result.pop("files", None)
            configured[name].update(result)

    failed = 0
    for name, res in configured.items():
        if not res.get("ok"):
            failed += 1
            say(out, f"{name:12} FAIL  {res.get('error')}")
        else:
            say(out, f"{name:12} ok    {len(res.get('files', []))} file(s)"
                     + (f", database {res['database']}" if res.get("database") else "")
                     + "".join(f", {n}" for n in res.get("notes", []) if n))
    return 1 if failed else 0


def coordinator_call(inv, args, method, path, body=None):
    host = coordinator(inv)
    params = {"envfile": repo_of(inv, host).rstrip("/\\") + "/grid/.env", "method": method,
              "url": f"http://127.0.0.1:{inv['coordinator_port']}{path}", "body": body}
    return parse_result(*run_python(args, inv, host, HTTP_SCRIPT, params, args.timeout))


def wait_for(fn, seconds, every=3.0):
    deadline = time.monotonic() + seconds
    while True:
        result = fn()
        if result or time.monotonic() >= deadline:
            return result
        time.sleep(every)


def start_roles(inv, args, out, hosts, roles):
    keep = args.hosts
    try:
        args.hosts = ",".join(h["name"] for h in hosts if any(r in roles_in_order(h) for r in roles))
        if not args.hosts:
            return 0
        return run_each(inv, args, out, lambda h: [start_lines(inv, h, r)
                                                   for r in roles_in_order(h) if r in roles],
                        args.timeout)
    finally:
        args.hosts = keep


def stage_control(inv, args, out):
    if start_roles(inv, args, out, [coordinator(inv)], ("control",)):
        return 1
    if args.dry_run:
        return 0
    def answered():
        res = coordinator_call(inv, args, "GET", "/fleet/state")
        return res if res.get("ok") and res.get("status") == 200 else None
    res = wait_for(answered, args.wait)
    if not res:
        say(out, f"coordinator did not answer within {args.wait}s: see logs/control.log.err on "
                 f"{inv['coordinator']}")
        return 1
    say(out, f"coordinator answers, system state {res['body'].get('state')}")
    return 0


def summary(inv, args):
    res = coordinator_call(inv, args, "GET", "/cluster/summary")
    return res.get("body") if res.get("ok") and res.get("status") == 200 else None


NETWORK_PROBE = r'''
import http.client
import os
import socket

def env_value(path, key):
    try:
        with open(path, encoding="utf-8") as settings:
            return next((line.split("=", 1)[1].strip() for line in settings
                         if line.startswith(key + "=")), "")
    except FileNotFoundError:
        return ""

def fetch(path, headers):
    con = http.client.HTTPConnection(P["address"], P["port"], timeout=4)
    try:
        con.request("GET", path, headers=headers)
        response = con.getresponse()
        if response.status != 200:
            return None, response.status
        raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError("oversized response")
        return json.loads(raw), response.status
    finally:
        con.close()

try:
    health, status = fetch("/health", {})
    if status != 200 or type(health) is not dict or health.get("service") != "Bybit Cluster Grid Coordinator":
        result = {"ok": False, "layer": "service", "reason": "unexpected Grid health response", "status": status}
    else:
        if not os.path.exists(P["envfile"]):
            raise FileNotFoundError(P["envfile"])
        # The coordinator PC checks with the administrative token, a worker PC
        # with its own node credential, a Terminan PC with Terminan's read token.
        admin = env_value(P["envfile"], "GRID_SHARED_TOKEN")
        node_id = env_value(P["envfile"], "NODE_ID")
        credential = env_value(P["envfile"], "NODE_CREDENTIAL")
        reader = env_value(P.get("terminan_envfile") or "", "TERMINAN_GRID_TOKEN")
        if admin or (not credential and reader):
            state, status = fetch("/fleet/state", {"X-Grid-Token": admin or reader})
            if status in (401, 403):
                result = {"ok": False, "layer": "authentication", "reason": "Grid refused the node token", "status": status}
            elif status != 200 or type(state) is not dict or type(state.get("state")) is not str:
                result = {"ok": False, "layer": "service", "reason": "fleet state unavailable", "status": status}
            else:
                result = {"ok": True, "state": state["state"]}
        elif credential and node_id:
            answer, status = fetch("/nodes/" + node_id + "/acceptance", {"X-Node-Credential": credential})
            if status in (401, 403):
                result = {"ok": False, "layer": "authentication", "reason": "Grid refused the node credential", "status": status}
            elif status != 200 or type(answer) is not dict:
                result = {"ok": False, "layer": "service", "reason": "node check unavailable", "status": status}
            else:
                result = {"ok": True, "state": "node credential accepted"}
        elif P.get("needs_credential"):
            result = {"ok": False, "layer": "configuration",
                      "reason": "no node credential: run  install --from enroll --to enroll"}
        else:
            result = {"ok": True, "state": "reachable"}
except socket.gaierror:
    result = {"ok": False, "layer": "dns", "reason": "service address did not resolve"}
except TimeoutError:
    result = {"ok": False, "layer": "network", "reason": "connection or response timed out"}
except ConnectionRefusedError:
    result = {"ok": False, "layer": "network", "reason": "TCP connection refused"}
except FileNotFoundError:
    result = {"ok": False, "layer": "configuration", "reason": "grid/.env is missing"}
except (ValueError, http.client.HTTPException):
    result = {"ok": False, "layer": "service", "reason": "invalid HTTP or JSON response"}
except OSError as exc:
    result = {"ok": False, "layer": "network", "reason": type(exc).__name__}
print(json.dumps(result))
'''


def credential_hosts(inv, hosts):
    """PCs that run a Grid worker and so need their own node credential."""
    return [host for host in hosts if "worker" in host.get("roles", ["worker"])]


def stage_enroll(inv, args, out):
    """Give every worker PC its own coordinator-issued credential (audit H1).

    The coordinator stores only the credential's hash, bound to the PC's name,
    and refuses GRID_SHARED_TOKEN on worker endpoints. A credential that still
    works is kept, so repeated installs do not disturb running workers.
    """
    hosts = credential_hosts(inv, selected(inv, args))
    if args.dry_run:
        for host in hosts:
            say(out, f"plan  enroll {host['name']} with its own node credential")
        return 0
    sec = load_secrets(args)
    db = db_settings(inv)
    failed = 0
    for host in hosts:
        name = host["name"]
        known = (sec.get("node_credentials") or {}).get(name)
        res = coordinator_call(inv, args, "POST", f"/nodes/{name}/credential",
                               {"current": known} if known else {})
        answer = res.get("body") if res.get("ok") and res.get("status") == 200 else None
        if type(answer) is not dict or answer.get("node_id") != name:
            # Never print the answer itself: it may carry a credential.
            failed += 1
            say(out, f"{name:12} FAIL  coordinator refused enrollment"
                     + (f" ({str(res.get('error'))[:200]})" if res.get("error") else ""))
            continue
        rotated = answer.get("rotated") is True
        if rotated:
            credential = answer.get("credential")
            if type(credential) is not str or not TOKEN_VALUE.fullmatch(credential):
                failed += 1
                say(out, f"{name:12} FAIL  coordinator answered without a valid credential")
                continue
            sec = save_node_credential(args, name, credential)
        elif not known:
            failed += 1
            say(out, f"{name:12} FAIL  coordinator kept a credential this inventory does not know")
            continue
        files, _ = env_files(inv, host, sec, db)
        grid_env = repo_of(inv, host).rstrip("/\\") + "/grid/.env"
        written = parse_result(*run_python(args, inv, host, CONFIG_SCRIPT,
                                           {"files": {grid_env: files[grid_env]}, "host": name},
                                           args.timeout))
        if not written.get("ok"):
            failed += 1
            say(out, f"{name:12} FAIL  grid/.env: {written.get('error')}")
            continue
        say(out, f"{name:12} ok    " + ("new node credential written; restart this PC's worker if it runs"
                                        if rotated else "node credential still valid"))
    return 1 if failed else 0


def stage_network(inv, args, out, hosts=None):
    if args.dry_run:
        return 0
    hosts = selected(inv, args) if hosts is None else hosts

    def probe(host):
        repo = repo_of(inv, host).rstrip("/\\")
        params = {
            "address": grid_host(inv, host),
            "port": inv["coordinator_port"],
            "envfile": repo + "/grid/.env",
            "terminan_envfile": repo + "/terminan/.env" if "terminan" in host.get("roles", ()) else "",
            "needs_credential": "worker" in host.get("roles", ["worker"]),
        }
        return parse_result(*run_python(args, inv, host, NETWORK_PROBE, params, args.timeout))

    failed = False
    for name, result in fan_out(hosts, probe).items():
        host = next(host for host in hosts if host["name"] == name)
        target = grid_url(inv, host)
        if result.get("ok"):
            say(out, f"{name:12} ok    {target} ({result['state']})")
            continue
        failed = True
        layer = result.get("layer", "ssh/probe")
        reason = result.get("reason") or result.get("error")
        say(out, f"{name:12} FAIL  {target} [{layer}] {reason}")
    return int(failed)


WINDOWS_NETWORK_POLICY_PROBE = r'''
$ProgressPreference = 'SilentlyContinue'
$me = [Security.Principal.WindowsIdentity]::GetCurrent()
$mine = @($me.User.Value) + @($me.Groups | ForEach-Object { $_.Value })
# A rule limited to other accounts (Codex limits its rules to its own sandbox user)
# does not affect the services, which run as this account. An unreadable limit counts
# as affecting them.
function Test-AppliesToMe($localUser) {
    if (!$localUser -or $localUser -eq 'Any') { return $true }
    try { $acl = (New-Object Security.AccessControl.RawSecurityDescriptor ([string]$localUser)).DiscretionaryAcl }
    catch { return $true }
    if ($null -eq $acl) { return $true }
    return [bool]@($acl | Where-Object {
        $_.AceQualifier -eq 'AccessAllowed' -and $mine -contains $_.SecurityIdentifier.Value }).Count
}
$rules = @(
    Get-NetFirewallRule -PolicyStore ActiveStore -ErrorAction Stop |
    Where-Object {
        $_.Enabled -eq 'True' -and $_.Action -eq 'Block' -and
        $_.DisplayName -in @('codex_sandbox_offline_block_inbound', 'codex_sandbox_offline_block_outbound')
    } |
    ForEach-Object {
        $port = $_ | Get-NetFirewallPortFilter
        $app = $_ | Get-NetFirewallApplicationFilter
        $account = $_ | Get-NetFirewallSecurityFilter
        [pscustomobject]@{
            name = $_.DisplayName
            direction = $_.Direction.ToString()
            broad = ($port.Protocol -eq 'Any' -and $port.LocalPort -eq 'Any' -and
                     $port.RemotePort -eq 'Any' -and $app.Program -eq 'Any' -and
                     (Test-AppliesToMe $account.LocalUser))
        }
    }
)
[pscustomobject]@{rules = $rules} | ConvertTo-Json -Compress -Depth 3
'''


def check_network_policy(inv, args, out):
    """Read known isolation rules before touching any deployment state."""
    hosts = selected(inv, args)
    if args.dry_run:
        say(out, "plan  inspect effective Windows network policy over SSH")
        return 0

    def probe(host):
        if host.get("os", "windows") != "windows":
            return {"state": "not_checked", "rules": []}
        code, stdout, stderr = ssh(
            args, host, remote_script(host, [WINDOWS_NETWORK_POLICY_PROBE]), args.timeout,
        )
        if code:
            return {"state": "error", "error": (stderr or stdout).strip()[-300:]}
        try:
            rules = json.loads(stdout.strip().splitlines()[-1])["rules"]
            if not isinstance(rules, list) or any(
                not isinstance(rule, dict) or type(rule.get("broad")) is not bool
                or rule.get("direction") not in ("Inbound", "Outbound")
                or not isinstance(rule.get("name"), str)
                for rule in rules
            ):
                raise ValueError("invalid policy probe contract")
        except (ValueError, KeyError, TypeError, IndexError):
            return {"state": "error", "error": "unexpected firewall probe output"}
        roles = host.get("roles", ["worker"])
        needed = set()
        if "control" in roles or "terminan" in roles:
            needed.add("Inbound")
        if any(role in roles for role in ("control", "worker", "archive", "terminan")):
            needed.add("Outbound")
        relevant = [rule for rule in rules if rule["broad"] and rule["direction"] in needed]
        return {"state": "blocked" if relevant else "no_known_broad_block", "rules": rules}

    rows = fan_out(hosts, probe)
    failed = False
    for name, result in rows.items():
        state = result["state"]
        if state == "blocked":
            failed = True
            found = ", ".join(f"{r['direction']} {r['name']}" for r in result["rules"])
            say(out, f"{name:12} BLOCKED  {found}")
        elif state == "error":
            failed = True
            say(out, f"{name:12} FAIL     {result['error']}")
        elif state == "not_checked":
            say(out, f"{name:12} SKIPPED  Windows policy check does not apply")
        else:
            say(out, f"{name:12} OK       no known broad isolation block; verify connectivity with network")
    if args.json:
        say(out, json.dumps({"hosts": rows}))
    return int(failed)


def discover_tailscale(args, out):
    """Report known peers from the local authenticated client, without probing them."""
    try:
        status = subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                                text=True, errors="replace", timeout=min(args.timeout, 20), check=True)
        document = json.loads(status.stdout)
        if document.get("BackendState") != "Running":
            raise InventoryError("local Tailscale client is not connected")
        peers = (document.get("Peer") or {}).values()
        local = document.get("Self")
        rows = []
        for node in ([local] if isinstance(local, dict) else []) + list(peers):
            addresses = [address for address in node.get("TailscaleIPs", [])
                         if isinstance(address, str) and valid_service_address(address)]
            if not addresses:
                continue
            rows.append({"hostname": node.get("HostName"), "dns": node.get("DNSName"),
                         "addresses": addresses, "online": node is local or node.get("Online") is True,
                         "local": node is local})
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError) as exc:
        if isinstance(exc, InventoryError):
            raise
        raise InventoryError(f"cannot read local Tailscale peer inventory ({type(exc).__name__})") from None
    for row in sorted(rows, key=lambda node: str(node["hostname"])):
        say(out, f"{row['hostname']}: {', '.join(row['addresses'])} "
                 f"({'local' if row['local'] else 'online' if row['online'] else 'offline'})")
    if args.json:
        say(out, json.dumps({"candidates": rows}))
    return 0


def stage_workers(inv, args, out):
    hosts = selected(inv, args)
    if start_roles(inv, args, out, hosts, ("worker", "archive")):
        return 1
    if args.dry_run:
        return 0
    want = {h["name"] for h in hosts if "worker" in h.get("roles", ["worker"])}

    def online():
        body = summary(inv, args)
        seen = {n.get("node_id") for n in (body or {}).get("nodes", []) if n.get("online")}
        return body if want <= seen else None
    body = wait_for(online, args.wait)
    if not body:
        body = summary(inv, args) or {}
        seen = {n.get("node_id") for n in body.get("nodes", []) if n.get("online")}
        say(out, "no heartbeat from: " + ", ".join(sorted(want - seen))
                 + " (see logs/worker.log.err on those PCs)")
        return 1
    for n in sorted(body["nodes"], key=lambda n: -(n.get("capacity_share") or 0)):
        say(out, f"{n.get('node_id', '?'):12} online  cores={n.get('cpu_count')} "
                 f"ram={round((n.get('ram_total') or 0) / 1024 ** 3, 1)}GiB "
                 f"share={100 * (n.get('capacity_share') or 0):.1f}% math={'yes' if n.get('math_ready') else 'no'}")
    return 0


TERMINAN_PROBE = r'''
import urllib.request
try:
    with urllib.request.urlopen(P["url"], timeout=5) as response:
        body = json.loads(response.read(65537))
    print(json.dumps({"ok": body.get("mode") in ("CONTROL_ENABLED", "READ_ONLY")
                      and body.get("grid_source", {}).get("connection") == "CONNECTED"}))
except Exception:
    print(json.dumps({"ok": False}))
'''

MATH_PROBE = r'''
import urllib.request
try:
    with urllib.request.urlopen(P["url"], timeout=5) as response:
        body = json.loads(response.read(65537))
    print(json.dumps({"ok": body.get("api") == "math.service.v1" and body.get("ready") is True
                      and body.get("execution_authority") is False
                      and body.get("trading_authorized") is False}))
except Exception:
    print(json.dumps({"ok": False}))
'''


def stage_terminan(inv, args, out, hosts=None):
    hosts = [h for h in (inv["hosts"] if hosts is None else hosts)
             if "terminan" in h.get("roles", [])]
    if start_roles(inv, args, out, hosts, ("math",)):
        return 1
    if not args.dry_run:
        for host in hosts:
            url = f"http://127.0.0.1:{inv.get('math_service_port', 18780)}/math/v1/health"
            if not wait_for(lambda: parse_result(*run_python(
                    args, inv, host, MATH_PROBE, {"url": url}, args.timeout)).get("ok"), args.wait):
                say(out, f"{host['name']:12} FAIL  Math does not answer: see logs/math.log.err")
                return 1
    if start_roles(inv, args, out, hosts, ("terminan",)):
        return 1
    if args.dry_run:
        return 0
    failed = 0
    for host in hosts:
        url = f"http://127.0.0.1:{inv['terminan_port']}/api/status"
        ok = wait_for(lambda: parse_result(*run_python(args, inv, host, TERMINAN_PROBE, {"url": url},
                                                       args.timeout)).get("ok"), args.wait)
        address = f"http://{url_host(service_address(host))}:{inv['terminan_port']}/monitor"
        say(out, f"{host['name']:12} {'ok    Terminan at ' + address if ok else 'FAIL  Terminan or its Grid connection is unavailable'}")
        failed += not ok
    if hosts and not failed:
        say(out, f"Terminan access token: in {secrets_path(args)} (terminan_access_token); "
                 "operator token for pause/resume buttons: terminan_operator_token")
    return 1 if failed else 0


def stage_verify(inv, args, out):
    if args.dry_run:
        return 0
    body = summary(inv, args)
    state = coordinator_call(inv, args, "GET", "/fleet/state")
    if not body or not state.get("ok"):
        say(out, "coordinator does not answer")
        return 1
    say(out, f"PCs online {body.get('nodes_online')}/{body.get('nodes_total')}, cores {body.get('cpu_count')}, "
             f"RAM {round((body.get('ram_total_bytes') or 0) / 1024 ** 3, 1)} GiB, "
             f"database {round(((body.get('queues') or {}).get('database_bytes') or 0) / 1024 ** 2, 1)} MiB, "
             f"system state {state['body'].get('state')}")
    if state["body"].get("state") != "ACTIVE":
        say(out, "installed and paused: start the work with  ... resume  (pause any time with  ... pause)")
    expected = {host["name"] for host in selected(inv, args) if "worker" in host.get("roles", ["worker"])}
    online = {node.get("node_id") for node in body.get("nodes", []) if node.get("online")}
    missing = expected - online
    if missing:
        say(out, "verification failed, no current worker heartbeat from: " + ", ".join(sorted(missing)))
        return 1
    return 0


def fleet_command(inv, args, out, verb):
    res = coordinator_call(inv, args, "POST" if verb != "state" else "GET",
                           "/fleet/state" if verb == "state" else f"/fleet/{verb}")
    if not res.get("ok") or res.get("status") != 200:
        say(out, f"FAIL  {res.get('error') or res}")
        return 1
    body = res["body"]
    say(out, f"system state: {body.get('state')}"
             + (f" (last {body['operation']['action']} {body['operation']['status']})"
                if body.get("operation") else ""))
    if verb == "resume" and body.get("state") == "RESUMING":
        say(out, "waiting for every PC to confirm; check with  ... state")
    return 0


def activate_installation(inv, args, out):
    if args.dry_run:
        say(out, "plan  resume fleet after verification")
        return 0
    result = coordinator_call(inv, args, "POST", "/fleet/resume")
    if not result.get("ok") or result.get("status") != 200:
        say(out, f"activation failed: {result.get('error', 'coordinator refused resume')}")
        return 1

    def finished(body):
        operation = body.get("operation") or {}
        return body if body.get("state") == "ACTIVE" or operation.get("status") == "FAILED" else None

    def state():
        response = coordinator_call(inv, args, "GET", "/fleet/state")
        return finished(response["body"]) if response.get("ok") and response.get("status") == 200 else None

    final = finished(result["body"]) or wait_for(state, args.wait)
    if final and final.get("state") == "ACTIVE":
        say(out, "fleet confirmed ACTIVE")
        return 0
    say(out, "activation incomplete; inspect fleet state and worker acknowledgements")
    return 1


def accept_installation(inv, args, out):
    symbols = inv.get("market_symbols", ())
    if not symbols:
        raise InventoryError("acceptance requires explicit market_symbols")
    hosts = selected(inv, args)
    terminals = [host for host in hosts if "terminan" in host.get("roles", ())]
    workers = [host["name"] for host in hosts if "worker" in host.get("roles", ["worker"])]
    if not terminals or not workers:
        raise InventoryError("acceptance requires at least one selected Terminan and worker")
    if args.dry_run:
        say(out, "plan  verify history, charts, fresh books and Math readiness for "
                 f"{len(symbols)} symbols")
        return 0
    if check_network_policy(inv, args, out) or stage_network(inv, args, out):
        return 1
    script = pathlib.Path(__file__).with_name("cluster_acceptance.py").read_text(encoding="utf-8")

    def probe(host):
        params = {
            "repo": repo_of(inv, host), "symbols": symbols, "workers": workers,
            "terminan_port": inv["terminan_port"], "grid_host": grid_host(inv, host),
            "grid_port": inv["coordinator_port"],
            "budget_seconds": max(1, args.timeout - 6),
        }
        return parse_result(*run_python(args, inv, host, script, params, args.timeout))

    rows = {}

    def passed():
        rows.update(fan_out(terminals, probe))
        return all(result.get("ok") for result in rows.values())

    ok = wait_for(passed, args.wait, every=10)
    for name, result in rows.items():
        entries = result.get("instruments", [])
        passed_count = sum(row["ok"] for row in entries)
        say(out, f"{name:12} {passed_count}/{len(symbols)} instruments accepted")
        if result.get("error"):
            say(out, f"{name:12} FAIL  {result['error']}")
        for row in entries:
            if not row["ok"]:
                say(out, f"  {row['symbol']}: " + ", ".join(f"{key}={value}" for key, value in row["errors"].items()))
    if args.json:
        say(out, json.dumps({"ok": bool(ok), "terminals": rows}))
    return 0 if ok else 1


# Data the services write; kept by uninstall unless --purge-data. PostgreSQL
# databases are never touched by any command here.
WINDOWS_ARCHIVE_CACHE = "C:/ProgramData/BybitClusterGrid/archive-cache"   # grid config archive_root default


def env_paths(inv, host):
    """The settings files ``config`` writes on one PC (see env_files)."""
    repo = repo_of(inv, host).rstrip("/\\")
    paths = [repo + "/grid/.env"]
    if "terminan" in host.get("roles", ["worker"]):
        paths += [repo + "/math/.env", repo + "/terminan/.env"]
    return paths


def data_paths(inv, host):
    repo = repo_of(inv, host).rstrip("/\\")
    paths = [repo + "/logs", repo + "/grid/runtime_strategies"]
    if host.get("os", "windows") == "windows":
        paths.append(WINDOWS_ARCHIVE_CACHE)
    return paths


def uninstall_lines(inv, host, purge_data=False):
    """Stop and remove the services of one PC; settings go, data stays unless purged."""
    _, running = deploy_files(inv, host)
    if host.get("os", "windows") == "windows":
        remove = [*env_paths(inv, host), running] + (data_paths(inv, host) if purge_data else [])
        tasks = [f"$x=Get-ScheduledTask {ps_task(inv, host, role)} -ErrorAction SilentlyContinue; "
                 f"if ($x) {{ Unregister-ScheduledTask {ps_task(inv, host, role)} -Confirm:$false }}"
                 for role in roles_in_order(host)]
        files = [f"if (Test-Path -LiteralPath {ps_quote(path)}) {{ Remove-Item -LiteralPath {ps_quote(path)} "
                 f"-Recurse -Force; Write-Output {ps_quote('removed ' + path)} }}" for path in remove]
        # Separate commands: each stays under the cmd.exe command line limit.
        return [*stop_commands(inv, host, disable=True), tasks, *([f] for f in files)]
    q = shlex.quote
    remove = [*env_paths(inv, host), running] + (data_paths(inv, host) if purge_data else [])
    return [*stop_commands(inv, host), [f"if [ -e {q(p)} ]; then rm -rf -- {q(p)}; echo removed {q(p)}; fi"
                                    for p in remove]]


def cmd_uninstall(inv, args, out):
    failed = run_each(inv, args, out, lambda h: uninstall_lines(inv, h, args.purge_data), max(args.timeout, STOP_TIMEOUT))
    journal = pathlib.Path(args.inventory).with_name(pathlib.Path(args.inventory).stem + ".firewall.json")
    if args.dry_run or journal.exists():
        failed = cleanup_firewall(inv, args, out) or failed
    elif any(firewall_ports(inv, h, db_settings(inv)) for h in selected(inv, args)):
        say(out, "firewall: no ownership journal (install --journal-firewall), so the allow rules "
                 "trade-grid-coordinator, trade-postgresql and trade-terminan were left; remove them by hand if unused")
    say(out, "kept: PostgreSQL databases" + ("" if args.purge_data else ", archive cache and logs (--purge-data removes them)")
             + f"; secrets stay in {secrets_path(args)}")
    return failed


STAGES = (
    ("check", "PCs reachable, Python 3.13, disk, capacity"),
    ("deploy", "trade checkout and .venv on every PC"),
    ("db", "PostgreSQL role and database with a generated password"),
    ("config", "settings files, firewall ports, a scheduled task per role, database login from archive PCs"),
    ("control", "start the coordinator and wait for it"),
    ("enroll", "each worker PC's own Grid credential from the coordinator"),
    ("network", "validate authenticated Grid connectivity from each PC"),
    ("workers", "start workers and downloaders, wait for every heartbeat"),
    ("terminan", "start Terminan and wait for it"),
    ("verify", "whole-system summary"),
)


def cmd_install(inv, args, out):
    names = [n for n, _ in STAGES]
    for edge in (args.from_stage, args.to_stage):
        if edge and edge not in names:
            raise InventoryError("stages: " + ", ".join(names))
    first = names.index(args.from_stage) if args.from_stage else 0
    last = names.index(args.to_stage) if args.to_stage else len(names) - 1
    if first > last:
        raise InventoryError("--from stage must not follow --to stage")
    if args.activate and names[last] != "verify":
        raise InventoryError("--activate requires the verify stage")
    if args.accept and not args.activate:
        raise InventoryError("--accept requires --activate")
    if args.accept and (not inv.get("market_symbols") or not any(
        "terminan" in host.get("roles", ()) for host in selected(inv, args)
    )):
        raise InventoryError("--accept requires explicit market_symbols and a selected Terminan")
    db = db_settings(inv)
    plans_to_manage_db = first <= names.index("db") <= last and db.get("mode", "managed") == "managed"
    if (args.unattended and not args.dry_run and plans_to_manage_db
            and not os.environ.get("PGPASSWORD")):
        raise InventoryError("unattended managed database setup requires PGPASSWORD")
    plans_to_check_existing_db = first <= names.index("db") <= last and db.get("mode") == "existing"
    if (args.unattended and not args.dry_run and plans_to_check_existing_db
            and not secrets_path(args).is_file() and not os.environ.get("TRADE_CLUSTER_DB_PASSWORD")):
        raise InventoryError("existing database setup requires a saved or supplied application password")
    commit = resolve_ref(args.ref or "HEAD") if first <= names.index("deploy") <= last else None
    run = {
        "check": lambda: 0 if args.dry_run else (
            (check_network_policy(inv, args, out) if args.unattended else 0)
            or cmd_check(inv, args, out, need_coordinator=False, require_install_permissions=args.unattended)
        ),
        "deploy": lambda: run_deploy(inv, args, out, commit),
        "db": lambda: stage_db(inv, args, out),
        "config": lambda: stage_config(inv, args, out),
        "control": lambda: stage_control(inv, args, out),
        "enroll": lambda: stage_enroll(inv, args, out),
        "network": lambda: stage_network(inv, args, out),
        "workers": lambda: stage_workers(inv, args, out),
        "terminan": lambda: stage_terminan(inv, args, out),
        "verify": lambda: stage_verify(inv, args, out),
    }
    for i in range(first, last + 1):
        name, what = STAGES[i]
        say(out, f"== stage {i + 1}/{len(STAGES)} {name}: {what}")
        if run[name]():
            say(out, f"stage {name} failed; fix it and continue with  install --from {name}")
            return 1
    if args.activate and activate_installation(inv, args, out):
        return 1
    return accept_installation(inv, args, out) if args.accept else 0


def main(argv=None, out=sys.stdout):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--inventory")
    parser.add_argument("--hosts", help="comma-separated subset of host names")
    parser.add_argument("--ssh", default="ssh", help="ssh client to use")
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--dry-run", action="store_true", help="print the commands only")
    parser.add_argument("--unattended", action="store_true",
                        help="require known SSH host keys and provision without prompts")
    parser.add_argument("--activate", action="store_true",
                        help="install: resume market work after verification and wait for ACTIVE")
    parser.add_argument("--accept", action="store_true",
                        help="install: after activation, verify real data for every configured symbol")
    parser.add_argument("--journal-firewall", action="store_true",
                        help="install: label Windows allow rules for ownership-checked cleanup")
    parser.add_argument("--json", action="store_true", help="check: also print JSON")
    parser.add_argument("--from", dest="from_stage", help="install: first stage")
    parser.add_argument("--to", dest="to_stage", help="install: last stage")
    parser.add_argument("--ref", help="deploy/install: commit, branch or tag to put on every PC (default: HEAD here)")
    parser.add_argument("--purge-data", action="store_true",
                        help="uninstall: also delete logs and the archive cache (never PostgreSQL)")
    parser.add_argument("--wait", type=int, default=120,
                        help="seconds to wait for coordinator, heartbeats, Math or Terminan readiness")
    parser.add_argument("command", choices=("install", "check", "deploy", "start", "stop", "status", "restart",
                                            "run", "pause", "resume", "state", "network", "network-policy", "accept",
                                            "cleanup-firewall", "discover", "rollback", "uninstall"))
    argv = list(sys.argv[1:] if argv is None else argv)
    # Everything after "--" is the remote command of "run"; options may follow the command.
    rest = argv[argv.index("--") + 1:] if "--" in argv else []
    args = parser.parse_args(argv[:argv.index("--")] if "--" in argv else argv)
    try:
        if (args.activate or args.accept or args.journal_firewall) and args.command != "install":
            raise InventoryError("--activate, --accept and --journal-firewall are only available with install")
        if args.ref is not None and args.command not in ("install", "deploy"):
            raise InventoryError("--ref is only available with deploy and install")
        if args.purge_data and args.command != "uninstall":
            raise InventoryError("--purge-data is only available with uninstall")
        if args.command == "discover":
            return discover_tailscale(args, out)
        if not args.inventory:
            raise InventoryError("--inventory is required for this command")
        inv = load_inventory(args.inventory)
        if args.command == "install":
            return cmd_install(inv, args, out)
        if args.command in ("pause", "resume", "state"):
            return fleet_command(inv, args, out, args.command)
        if args.command == "check":
            return cmd_check(inv, args, out, require_same_commit=True)
        if args.command == "network":
            return stage_network(inv, args, out)
        if args.command == "network-policy":
            return check_network_policy(inv, args, out)
        if args.command == "accept":
            return accept_installation(inv, args, out)
        if args.command == "cleanup-firewall":
            return cleanup_firewall(inv, args, out)
        if args.command == "deploy":
            return run_deploy(inv, args, out, resolve_ref(args.ref or "HEAD"))
        if args.command == "rollback":
            return run_rollback(inv, args, out)
        if args.command == "uninstall":
            return cmd_uninstall(inv, args, out)
        if args.command in ("start","restart"):
            if args.command=='restart':
                failed=run_each(inv,args,out,lambda h:stop_commands(inv,h),max(args.timeout,STOP_TIMEOUT))
                if failed:return failed
            hosts = selected(inv, args)
            if coordinator(inv) in hosts and stage_control(inv, args, out):
                return 1
            if stage_network(inv, args, out, hosts):
                return 1
            failed = start_roles(inv, args, out, hosts, ("worker", "archive"))
            terminal_failed = stage_terminan(inv, args, out, hosts)
            return failed or terminal_failed
        if args.command == "stop":
            return run_each(inv, args, out, lambda h: stop_commands(inv, h, disable=True),
                            max(args.timeout, STOP_TIMEOUT))
        if args.command == "status":
            return run_each(inv, args, out, lambda h: status_commands(inv, h), args.timeout)
        if not rest:
            raise InventoryError("run needs a command after --")
        return run_each(inv, args, out, lambda h: [[" ".join(rest)]], args.timeout)
    except InventoryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
