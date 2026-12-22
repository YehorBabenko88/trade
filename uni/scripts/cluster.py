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

Roles and what ``start`` runs on the PC (from ``<repo>/grid``, with the PC's own
``grid/.env`` holding ``COORDINATOR_URL``, ``GRID_SHARED_TOKEN``, ``POSTGRES_DSN``,
``NODE_ROLE``):

* ``control``  - Grid coordinator: places live symbols and Math jobs by PC capacity.
* ``worker``   - Grid worker: live collection of its symbols, runs Math jobs it is given.
* ``archive``  - archive downloader; parallel lanes scale with the PC's capacity.
* ``terminan`` - Terminan on all interfaces; needs ``TERMINAN_ACCESS_TOKEN`` in the
  PC's environment or in ``~/.terminan/access-token`` on that PC.

Every PC needs an OpenSSH server and key login (``ssh-copy-id`` or the key in
``authorized_keys``); the tool never asks for or stores passwords. Commands::

    python uni/scripts/cluster.py --inventory cluster.json check
    python uni/scripts/cluster.py --inventory cluster.json deploy [--dry-run]
    python uni/scripts/cluster.py --inventory cluster.json start|stop|status [--hosts pc2,pc3]
    python uni/scripts/cluster.py --inventory cluster.json run -- git -C C:/trade log -1

``check`` reports per PC: reachability, cores, RAM, free disk, Python, the trade
commit, whether the PC reaches the coordinator port, and the PC's share of the
cluster capacity (the same formula the coordinator uses to place work).
"""
import argparse
import base64
import concurrent.futures
import json
import pathlib
import re
import shlex
import subprocess
import sys

ROLES = ("control", "worker", "archive", "terminan")
# A checkout path: no quotes, $, %, !, backticks or shell operators, so it is safe
# inside double quotes for cmd.exe and sh (spaces and ~ are fine there).
REPO = re.compile(r"[A-Za-z0-9:/\\._~ -]{1,200}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SSH_TARGET = re.compile(r"(?:[A-Za-z0-9._-]{1,64}@)?[A-Za-z0-9.:_\[\]-]{1,255}")
SSH_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
               "-o", "StrictHostKeyChecking=accept-new")
# Same shape as Grid's resources.capacity_score with the default limits.
CPU_LIMIT, RAM_LIMIT, MIN_DISK_GB, RESERVE_CORES = 75.0, 78.0, 25.0, 2

PROBE = r'''
import json, os, platform, shutil, socket, subprocess, sys
repo, host, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
out = {"hostname": socket.gethostname(), "python": platform.python_version(),
       "platform": platform.platform(), "cpu_count": os.cpu_count() or 1}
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
        if "python" in h and (type(h["python"]) is not str
                              or not re.fullmatch(r"[A-Za-z0-9:/\\._ -]{1,200}", h["python"])):
            raise InventoryError(f"{h['name']}: bad python command")
        if h.get("os", "windows") not in ("windows", "linux"):
            raise InventoryError(f"{h['name']}: os must be windows or linux")
        roles = h.get("roles", ["worker"])
        if type(roles) is not list or not roles or any(r not in ROLES for r in roles):
            raise InventoryError(f"{h['name']}: roles must be from {', '.join(ROLES)}")
        if "repo" in h and (type(h["repo"]) is not str or not REPO.fullmatch(h["repo"])):
            raise InventoryError(f"{h['name']}: bad repo path")
    if inv.get("coordinator") not in names:
        raise InventoryError("coordinator must name one of the hosts")
    controls = [h["name"] for h in inv["hosts"] if "control" in h.get("roles", [])]
    if controls != [inv["coordinator"]]:
        raise InventoryError("exactly the coordinator host must have the control role")
    for key, default in (("coordinator_port", 8765), ("terminan_port", 8770)):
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


def ps_quote(text):
    return "'" + text.replace("'", "''") + "'"


def python_cmd(host):
    """Any Python, for the probe."""
    return "python" if host.get("os", "windows") == "windows" else "python3"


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
    "terminan": ("terminan", ["-m", "terminan"], "-m terminan"),
}


def remote_script(host, lines):
    """One remote command string for the PC's shell."""
    if host.get("os", "windows") == "windows":
        # -EncodedCommand survives whatever shell OpenSSH starts (cmd.exe by default).
        body = "$ErrorActionPreference='Stop'; " + "; ".join(lines)
        encoded = base64.b64encode(body.encode("utf-16-le")).decode("ascii")
        return "powershell -NoProfile -NonInteractive -EncodedCommand " + encoded
    return "set -e; " + "; ".join(lines)


def start_lines(inv, host, role):
    folder, args, _ = ROLE_COMMANDS[role]
    py = venv_python(inv, host)
    cwd = repo_of(inv, host).rstrip("/\\") + "/" + folder
    log = repo_of(inv, host).rstrip("/\\") + f"/logs/{role}.log"
    if host.get("os", "windows") == "windows":
        env = ""
        if role == "terminan":
            env = (f"$env:TERMINAN_HOST='0.0.0.0'; $env:TERMINAN_PORT='{inv['terminan_port']}'; "
                   f"$env:TERMINAN_GRID_URL='http://{ssh_host(coordinator(inv)['ssh'])}:{inv['coordinator_port']}'; ")
        arglist = ",".join(ps_quote(a) for a in args)
        return [f"New-Item -ItemType Directory -Force {ps_quote(repo_of(inv, host) + '/logs')} | Out-Null",
                env + f"Start-Process -FilePath {ps_quote(py)} -ArgumentList {arglist} "
                f"-WorkingDirectory {ps_quote(cwd)} -WindowStyle Hidden "
                f"-RedirectStandardOutput {ps_quote(log)} -RedirectStandardError {ps_quote(log + '.err')}"]
    env = ""
    if role == "terminan":
        env = (f"TERMINAN_HOST=0.0.0.0 TERMINAN_PORT={inv['terminan_port']} "
               f"TERMINAN_GRID_URL=http://{ssh_host(coordinator(inv)['ssh'])}:{inv['coordinator_port']} ")
    return [f"mkdir -p {shlex.quote(repo_of(inv, host) + '/logs')}",
            f"cd {shlex.quote(cwd)}",
            f"{env}nohup {shlex.quote(py)} {' '.join(shlex.quote(a) for a in args)} "
            f">>{shlex.quote(log)} 2>&1 </dev/null &"]


def match_lines(host, role, action):
    """Find (status) or stop the processes of one role by their command line."""
    marker = ROLE_COMMANDS[role][2]
    if host.get("os", "windows") == "windows":
        find = (f"$p=@(Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like "
                f"{ps_quote('*' + marker + '*')} -and $_.Name -like 'python*' }})")
        if action == "stop":
            return [find, "$p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }",
                    f"Write-Output ({ps_quote(role + ' stopped: ')} + $p.Count)"]
        return [find, f"Write-Output ({ps_quote(role + ' running: ')} + $p.Count)"]
    pattern = shlex.quote("[p]ython.* " + marker.replace(".", "[.]"))
    if action == "stop":
        # TERM first; a process that ignores it (e.g. still retrying its startup)
        # gets KILL after 10 s.
        return [f"n=$(pgrep -fc {pattern} || true)", f"pkill -f {pattern} || true",
                f"for i in 1 2 3 4 5 6 7 8 9 10; do pgrep -f {pattern} >/dev/null || break; sleep 1; done",
                f"pkill -9 -f {pattern} || true", f"echo {role} stopped: $n"]
    return [f"echo {role} running: $(pgrep -fc {pattern} || true)"]


def deploy_lines(inv, host):
    repo = repo_of(inv, host)
    py = venv_creator(host)
    vpy = venv_python(inv, host)
    if host.get("os", "windows") == "windows":
        return [f"if (!(Test-Path {ps_quote(repo + '/.git')})) {{ git clone https://github.com/YehorBabenko88/trade.git {ps_quote(repo)} }}",
                f"git -C {ps_quote(repo)} pull --ff-only",
                f"if (!(Test-Path {ps_quote(vpy)})) {{ {py} -m venv {ps_quote(repo + '/.venv')} }}",
                f"& {ps_quote(vpy)} -m pip install -q -r {ps_quote(repo + '/grid/requirements.txt')}",
                f"& {ps_quote(vpy)} -m pip install -q {ps_quote(repo + '/math')} {ps_quote(repo + '/terminan')}"]
    q = shlex.quote
    return [f"[ -d {q(repo + '/.git')} ] || git clone https://github.com/YehorBabenko88/trade.git {q(repo)}",
            f"git -C {q(repo)} pull --ff-only",
            f"[ -x {q(vpy)} ] || {py} -m venv {q(repo + '/.venv')}",
            f"{q(vpy)} -m pip install -q -r {q(repo + '/grid/requirements.txt')}",
            f"{q(vpy)} -m pip install -q {q(repo + '/math')} {q(repo + '/terminan')}"]


def coordinator(inv):
    return next(h for h in inv["hosts"] if h["name"] == inv["coordinator"])


def ssh(args, host, command, timeout, stdin_text=None):
    argv = [args.ssh, *SSH_OPTIONS, host["ssh"], command]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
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


def cmd_check(inv, args, out):
    coord = ssh_host(coordinator(inv)["ssh"])

    def probe(host):
        # The probe goes over stdin: no quoting differences between cmd.exe and sh.
        command = f'{python_cmd(host)} - "{repo_of(inv, host)}" "{coord}" {inv["coordinator_port"]}'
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
        if not row.get("coordinator_reachable") or not row.get("commit") or not row.get("python313"):
            failed += 1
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
    return list(reversed(roles)) if reverse else roles


def main(argv=None, out=sys.stdout):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--inventory", required=True)
    parser.add_argument("--hosts", help="comma-separated subset of host names")
    parser.add_argument("--ssh", default="ssh", help="ssh client to use")
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--dry-run", action="store_true", help="print the commands only")
    parser.add_argument("--json", action="store_true", help="check: also print JSON")
    parser.add_argument("command", choices=("check", "deploy", "start", "stop", "status", "run"))
    argv = list(sys.argv[1:] if argv is None else argv)
    # Everything after "--" is the remote command of "run"; options may follow the command.
    rest = argv[argv.index("--") + 1:] if "--" in argv else []
    args = parser.parse_args(argv[:argv.index("--")] if "--" in argv else argv)
    try:
        inv = load_inventory(args.inventory)
        if args.command == "check":
            return cmd_check(inv, args, out)
        if args.command == "deploy":
            return run_each(inv, args, out, lambda h: [deploy_lines(inv, h)], max(args.timeout, 1800))
        if args.command == "start":
            # The coordinator first, so workers find it when they start.
            order = sorted(selected(inv, args), key=lambda h: h["name"] != inv["coordinator"])
            args.hosts = ",".join(h["name"] for h in order)
            return run_each(inv, args, out, lambda h: [start_lines(inv, h, r) for r in roles_in_order(h)],
                            args.timeout)
        if args.command in ("stop", "status"):
            return run_each(inv, args, out,
                            lambda h: [[line for r in roles_in_order(h, args.command == "stop")
                                        for line in match_lines(h, r, args.command)]], args.timeout)
        if not rest:
            raise InventoryError("run needs a command after --")
        return run_each(inv, args, out, lambda h: [[" ".join(rest)]], args.timeout)
    except InventoryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
