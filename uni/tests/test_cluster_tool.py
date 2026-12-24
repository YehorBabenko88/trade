"""scripts/cluster.py: running the system on several PCs over SSH.

A fake ``ssh`` executes the remote command locally (``sh -c``) for linux hosts
and records it, so the real argv, inventory checks, fan-out and exit codes are
exercised without a network. Windows commands are decoded from their
-EncodedCommand form and checked as PowerShell text.
"""
import base64
import importlib.util
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("cluster_tool", ROOT / "scripts" / "cluster.py")
cluster = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cluster)

FAKE_SSH = r'''#!{python}
import json, os, subprocess, sys
args = sys.argv[1:]
log = os.environ["FAKE_SSH_LOG"]
target, command = args[-2], args[-1]
with open(log, "a") as f:
    f.write(json.dumps({"target": target, "command": command, "options": args[:-2]}) + "\n")
if target.endswith("@unreachable"):
    sys.stderr.write("ssh: connect to host unreachable port 22: Connection refused\n"); sys.exit(255)
if command.startswith("powershell"):
    print("windows-ok"); sys.exit(0)
stdin = sys.stdin.read()
sys.exit(subprocess.run(["sh", "-c", command], input=stdin, text=True).returncode)
'''


POSIX = unittest.skipUnless(os.name == "posix", "the fake ssh runs remote commands with POSIX sh")


class ClusterToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.ssh = self.tmp / "ssh"
        self.ssh.write_text(FAKE_SSH.replace("{python}", sys.executable))
        self.ssh.chmod(self.ssh.stat().st_mode | stat.S_IXUSR)
        self.log = self.tmp / "ssh.log"
        os.environ["FAKE_SSH_LOG"] = str(self.log)
        self.repo = self.tmp / "trade"
        (self.repo / "grid").mkdir(parents=True)

    def inventory(self, **overrides):
        inv = {"repo": str(self.repo), "coordinator": "pc1", "coordinator_port": 9,
               "hosts": [{"name": "pc1", "ssh": "u@pc1", "os": "linux", "roles": ["control", "worker"]},
                         {"name": "pc2", "ssh": "u@pc2", "os": "linux", "roles": ["worker", "archive"]},
                         {"name": "pc3", "ssh": "u@pc3", "os": "windows", "roles": ["worker", "terminan"]}]}
        inv.update(overrides)
        path = self.tmp / "inv.json"
        path.write_text(json.dumps(inv))
        return str(path)

    def run_tool(self, *argv, inventory=None):
        out = io.StringIO()
        code = cluster.main(["--inventory", inventory or self.inventory(), "--ssh", str(self.ssh),
                             "--timeout", "30", *argv], out=out)
        return code, out.getvalue()

    def calls(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_inventory_is_validated_before_any_ssh(self):
        bad = [{"hosts": []}, {"coordinator": "nope"},
               {"hosts": [{"name": "pc1", "ssh": "-oProxyCommand=x", "os": "linux", "roles": ["control"]}]},
               {"hosts": [{"name": "pc1", "ssh": "u@pc1", "roles": ["miner", "control"]}]},
               {"repo": "C:/trade; rm -rf /"}, {"repo": 'C:/a" & calc'}, {"repo": "C:/$(x)"},
               {"hosts": [{"name": "pc1", "ssh": "u@pc1", "roles": ["control"]},
                          {"name": "pc2", "ssh": "u@pc2", "roles": ["control"]}]}]
        for overrides in bad:
            code, _ = self.run_tool("status", inventory=self.inventory(**overrides))
            self.assertEqual(code, 2, overrides)
        self.assertEqual(self.calls(), [])

    @POSIX
    def test_check_reports_capacity_share_and_failures(self):
        inv = self.inventory(hosts=[
            {"name": "pc1", "ssh": "u@pc1", "os": "linux", "roles": ["control"]},
            {"name": "pc2", "ssh": "u@pc2", "os": "linux", "roles": ["worker"]},
            {"name": "pc9", "ssh": "u@unreachable", "os": "linux", "roles": ["worker"]}])
        code, out = self.run_tool("--json", "check", inventory=inv)
        self.assertEqual(code, 1)  # pc9 is down and the repo is not a git checkout
        self.assertIn("pc9          FAIL  ssh: connect to host unreachable", out)
        report = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(report["hosts"]["pc1"]["reachable"])
        self.assertGreater(report["hosts"]["pc1"]["cpu_count"], 0)
        self.assertIn("coordinator_reachable", report["hosts"]["pc1"])
        for call in self.calls():
            self.assertIn("BatchMode=yes", call["options"])  # never prompts for a password

    def test_start_runs_the_coordinator_first_and_each_role(self):
        code, out = self.run_tool("--dry-run", "start", "--hosts", "pc2,pc1")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("pc1:"))  # coordinator first
        self.assertFalse(any(x.startswith("pc3:") for x in lines))  # only the hosts asked for
        self.assertIn("run_coordinator.py", lines[0])
        self.assertTrue(any("grid.archive_service" in x for x in lines if x.startswith("pc2:")))
        self.assertTrue(any("run_worker.py" in x for x in lines if x.startswith("pc2:")))

    def test_restart_stops_selected_roles_before_starting_them(self):
        code,out=self.run_tool('--dry-run','restart','--hosts','pc3')
        self.assertEqual(code,0,out)
        scripts=[base64.b64decode(line.split('-EncodedCommand ',1)[1]).decode('utf-16-le') for line in out.splitlines()]
        self.assertEqual(len(scripts),5)  # polite task stop, process check, then worker, Math, Terminan
        self.assertIn('Stop-ScheduledTask',scripts[0])
        self.assertIn('Stop-Process',scripts[1])
        self.assertNotIn('Disable-ScheduledTask',scripts[0])  # a restart keeps the tasks enabled for boot
        self.assertTrue(all('Start-ScheduledTask' in line for line in scripts[2:]))

    def test_windows_commands_are_encoded_powershell(self):
        code, out = self.run_tool("--dry-run", "start", "--hosts", "pc3")
        self.assertEqual(code, 0)
        scripts = []
        for line in out.splitlines():
            encoded = line.rsplit("-EncodedCommand ", 1)[1]
            scripts.append(base64.b64decode(encoded).decode("utf-16-le"))
        self.assertEqual(len(scripts), 3)  # worker, local Math service, Terminan
        inv = cluster.load_inventory(self.inventory())
        pc3 = inv["hosts"][2]
        for script, role in zip(scripts, ("worker", "math", "terminan")):
            self.assertIn(f"-TaskName '{cluster.task_name(inv, pc3, role)}'", script)
            self.assertIn("Start-ScheduledTask", script)
            self.assertNotIn("Popen", script)       # nothing is launched from the SSH session
        # What the tasks run is fixed when config registers them.
        register = {role: "; ".join(cluster.register_lines(inv, pc3, role)) for role in ("worker", "math", "terminan")}
        self.assertIn("run_worker.py", register["worker"])
        self.assertIn("math_service", register["math"])
        self.assertIn("--set TERMINAN_HOST=0.0.0.0", register["terminan"])
        self.assertIn("--set TERMINAN_GRID_URL=http://pc1:9", register["terminan"])

    @POSIX
    def test_status_and_stop_run_on_linux_hosts(self):
        code, out = self.run_tool("status", "--hosts", "pc1,pc2")
        self.assertEqual(code, 0, out)
        self.assertIn("worker running: 0", out)
        code, out = self.run_tool("stop", "--hosts", "pc2")
        self.assertEqual(code, 0, out)
        self.assertIn("archive stopped: 0", out)

    @POSIX
    def test_run_reports_remote_failure(self):
        code, out = self.run_tool("run", "--hosts", "pc1", "--", "exit", "3")
        self.assertEqual(code, 1)
        self.assertIn("pc1          FAIL", out)

    def test_windows_paths_with_spaces_are_accepted(self):
        code, out = self.run_tool("--dry-run", "deploy", "--hosts", "pc3",
                                  inventory=self.inventory(repo="C:/Users/RUNNER~1/My Trade"))
        self.assertEqual(code, 0, out)
        script = base64.b64decode(out.split("-EncodedCommand ", 1)[1].split()[0]).decode("utf-16-le")
        self.assertIn("'C:/Users/RUNNER~1/My Trade/.venv/Scripts/python.exe'", script)
        self.assertIn("py -3.13 -m venv", script)  # Grid and Math need exactly 3.13

    def test_python_override_and_validation(self):
        hosts = [{"name": "pc1", "ssh": "u@pc1", "os": "linux", "roles": ["control"],
                  "python": "/opt/py313/bin/python3.13"}]
        code, out = self.run_tool("--dry-run", "deploy", inventory=self.inventory(hosts=hosts))
        self.assertEqual(code, 0, out)
        self.assertIn("/opt/py313/bin/python3.13 -m venv", out)
        hosts[0]["python"] = "python; rm -rf /"
        code, _ = self.run_tool("--dry-run", "deploy", inventory=self.inventory(hosts=hosts))
        self.assertEqual(code, 2)

    def test_capacity_matches_grid_formula(self):
        gb = 1024 ** 3
        row = {"cpu_count": 16, "cpu_pct": 20.0, "ram_total": 64 * gb, "ram_available": 32 * gb,
               "ram_pct": 50.0, "disk_total": 1000 * gb, "disk_free": 500 * gb}
        self.assertAlmostEqual(cluster.capacity(row), 14 * 0.8 * 0.5 * 0.5)
        self.assertEqual(cluster.capacity(dict(row, cpu_pct=90.0)), 0.0)
        self.assertEqual(cluster.capacity({}), 0.0)


class InstallStageTests(unittest.TestCase):
    """install stages, generated secrets, pause/resume (fake ssh, no network)."""

    setUp = ClusterToolTests.setUp
    inventory = ClusterToolTests.inventory
    run_tool = ClusterToolTests.run_tool
    calls = ClusterToolTests.calls

    def venv(self, repo):
        py = pathlib.Path(repo) / ".venv" / "bin" / "python"
        py.parent.mkdir(parents=True, exist_ok=True)
        py.symlink_to(sys.executable)

    def test_secrets_are_generated_once_kept_private_and_reused(self):
        inv = self.inventory()
        args = type("A", (), {"inventory": inv})()
        with self.assertRaises(cluster.InventoryError):
            cluster.load_secrets(args)                      # config before db: refused
        first = cluster.load_secrets(args, create=True)
        self.assertEqual(set(first), set(cluster.SECRET_KEYS))
        self.assertTrue(all(len(v) >= 32 for v in first.values()))
        self.assertEqual(cluster.load_secrets(args), first)  # reused, not regenerated
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(cluster.secrets_path(args).stat().st_mode), 0o600)

    def test_database_address_only_on_coordinator_and_archive_pcs(self):
        inv = cluster.load_inventory(self.inventory())
        db = cluster.db_settings(inv)
        sec = {k: k.upper() + "x" * 32 for k in cluster.SECRET_KEYS}
        files = {h["name"]: cluster.env_files(inv, h, sec, db) for h in inv["hosts"]}
        control, dsn1 = files["pc1"]
        self.assertIn("NODE_ROLE=CONTROL", control[f"{self.repo}/grid/.env"])
        self.assertTrue(dsn1.startswith("postgresql://trade_grid:DB_PASSWORD"))
        self.assertIn("@127.0.0.1:5432/trade_test", dsn1)
        archive, dsn2 = files["pc2"]
        self.assertIn("@pc1:5432/trade_test", dsn2)          # the coordinator PC's address
        worker, dsn3 = files["pc3"]
        self.assertIsNone(dsn3)
        self.assertNotIn("POSTGRES_DSN", worker[f"{self.repo}/grid/.env"])
        self.assertIn("TERMINAN_CONTROL_TOKEN=TERMINAN_OPERATOR_TOKEN", worker[f"{self.repo}/terminan/.env"])
        self.assertNotIn(f"{self.repo}/terminan/.env", control)
        # Audit H1 (intentional change): the administrative Grid token is now
        # written only on the coordinator PC, never on workers or Terminan.
        self.assertIn("GRID_SHARED_TOKEN=GRID_TOKEN", control[f"{self.repo}/grid/.env"])
        for f in (archive, worker):
            for content in f.values():
                self.assertNotIn("GRID_SHARED_TOKEN", content)
                self.assertNotIn("GRID_TOKENx", content)
        self.assertIn("TERMINAN_GRID_TOKEN=GRID_READ_TOKEN", worker[f"{self.repo}/terminan/.env"])
        self.assertIn("TERMINAN_GRID_OPERATOR_TOKEN=GRID_OPERATOR_TOKEN", worker[f"{self.repo}/terminan/.env"])

    def test_each_worker_env_carries_only_its_own_node_credential(self):
        inv = cluster.load_inventory(self.inventory())
        db = cluster.db_settings(inv)
        sec = {k: k.upper() + "x" * 32 for k in cluster.SECRET_KEYS}
        sec["node_credentials"] = {name: f"fake-node-credential-{name}-" + "n" * 24 for name in ("pc1", "pc2", "pc3")}
        for host in inv["hosts"]:
            files, _ = cluster.env_files(inv, host, sec, db)
            grid_env = files[f"{self.repo}/grid/.env"]
            own = sec["node_credentials"][host["name"]]
            self.assertIn(f"NODE_CREDENTIAL={own}\n", grid_env)
            for name, other in sec["node_credentials"].items():
                if name != host["name"]:
                    self.assertNotIn(other, "".join(files.values()))
            if host["name"] != "pc1":
                self.assertNotIn("GRID_SHARED_TOKEN", "".join(files.values()))
                self.assertNotIn(sec["grid_token"], "".join(files.values()))
        # A PC without the worker role gets no node credential.
        terminal = {"name": "pc9", "ssh": "u@pc9", "roles": ["terminan"]}
        files, _ = cluster.env_files(inv, terminal, {**sec, "node_credentials": {"pc9": "x" * 40}}, db)
        self.assertNotIn("NODE_CREDENTIAL", "".join(files.values()))
        self.assertNotIn("GRID_SHARED_TOKEN", "".join(files.values()))

    def run_trust(self, hba, action, reload=("true",)):
        import subprocess
        script = cluster.with_params(cluster.TRUST_SCRIPT, {
            "admin": "postgres", "port": 1, "hba_file": str(hba), "reload_command": list(reload),
            "action": action})
        done = subprocess.run([sys.executable, "-"], input=script, capture_output=True, text=True, timeout=120)
        return json.loads(done.stdout.strip().splitlines()[-1])

    @POSIX
    def test_automatic_mode_adds_one_temporary_line_and_removes_only_it(self):
        hba = self.tmp / "pg_hba.conf"
        original = "local all all peer\r\nhost all all 127.0.0.1/32 scram-sha-256\r\n"
        hba.write_bytes(original.encode())
        hba.chmod(0o600)
        self.assertTrue(self.run_trust(hba, "open")["ok"])
        lines = hba.read_bytes().decode().splitlines()
        self.assertEqual(lines[0], "host all postgres 127.0.0.1/32 trust # trade-cluster-temporary")
        self.assertEqual((self.tmp / "pg_hba.conf.trade-backup").read_bytes(), original.encode())
        with open(hba, "a", newline="") as f:              # what the db stage appends meanwhile
            f.write("host trade_test trade_grid 100.64.0.0/10 scram-sha-256\r\n")
        self.assertTrue(self.run_trust(hba, "close")["ok"])
        self.assertEqual(hba.read_bytes().decode(),
                         original + "host trade_test trade_grid 100.64.0.0/10 scram-sha-256\r\n")
        self.assertEqual(stat.S_IMODE(hba.stat().st_mode), 0o600)
        failed = self.run_trust(hba, "open", reload=("false",))
        self.assertFalse(failed["ok"])
        self.assertIn("reload failed", failed["error"])

    def test_bad_database_settings_are_refused(self):
        for db in ({"name": "x; drop"}, {"port": 0}, {"allow": ["0.0.0.0/0 trust"]}, {"role": "A"}):
            code, _ = self.run_tool("--dry-run", "install", "--from", "db", "--to", "db",
                                    inventory=self.inventory(database=db))
            self.assertEqual(code, 2, db)

    @POSIX
    def test_config_writes_private_files_and_keeps_secrets_off_command_lines(self):
        hosts = [{"name": "pc1", "ssh": "u@pc1", "os": "linux", "roles": ["control"]},
                 {"name": "pc4", "ssh": "u@pc4", "os": "linux", "roles": ["worker", "terminan"],
                  "repo": str(self.tmp / "pc4")}]
        inv = self.inventory(hosts=hosts)
        self.venv(self.tmp / "pc4")
        sec = cluster.load_secrets(type("A", (), {"inventory": inv})(), create=True)
        code, out = self.run_tool("--hosts", "pc4", "install", "--from", "config", "--to", "config",
                                  inventory=inv)
        self.assertEqual(code, 0, out)
        env = (self.tmp / "pc4" / "grid" / ".env").read_text()
        self.assertIn("NODE_ID=pc4\n", env)
        self.assertIn("COORDINATOR_URL=http://pc1:9\n", env)
        # Audit H1 (intentional change): a worker/Terminan PC no longer gets
        # the administrative token; Terminan gets the read and operator tokens.
        self.assertNotIn("GRID_SHARED_TOKEN", env)
        self.assertNotIn(sec["grid_token"], env)
        self.assertNotIn("POSTGRES_DSN", env)
        term = (self.tmp / "pc4" / "terminan" / ".env").read_text()
        self.assertNotIn(sec["grid_token"], term)
        self.assertIn(f"TERMINAN_GRID_TOKEN={sec['grid_read_token']}\n", term)
        self.assertIn(f"TERMINAN_GRID_OPERATOR_TOKEN={sec['grid_operator_token']}\n", term)
        self.assertIn(f"TERMINAN_ACCESS_TOKEN={sec['terminan_access_token']}", term)
        self.assertEqual(stat.S_IMODE((self.tmp / "pc4" / "grid" / ".env").stat().st_mode), 0o600)
        argv = self.log.read_text()
        for value in sec.values():
            self.assertNotIn(value, argv)                    # only stdin carried them

    def test_install_runs_stages_in_order_coordinator_first(self):
        code, out = self.run_tool("--dry-run", "install", "--from", "control", "--to", "verify")
        self.assertEqual(code, 0, out)
        heads = [line.split()[3].rstrip(":") for line in out.splitlines() if line.startswith("== stage")]
        # Audit H1: workers are enrolled right after the coordinator starts.
        self.assertEqual(heads, ["control", "enroll", "network", "workers", "terminan", "verify"])
        starts = [line for line in out.splitlines() if "nohup" in line or "EncodedCommand" in line]
        self.assertIn("run_coordinator.py", starts[0])
        code, out = self.run_tool("install", "--from", "nope")
        self.assertEqual(code, 2)

    @POSIX
    def test_pause_resume_and_state_reach_the_coordinator_with_its_token(self):
        import http.server, threading
        seen = []

        class Grid(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def reply(self):
                seen.append((self.command, self.path, self.headers.get("x-grid-token")))
                ok = self.headers.get("x-grid-token") == "T" * 40
                body = json.dumps({"state": {"/fleet/pause": "STOPPING", "/fleet/resume": "RESUMING"}
                                   .get(self.path, "STOPPED"), "operation": None}).encode()
                self.send_response(200 if ok else 401); self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)
            do_GET = do_POST = reply

        server = http.server.HTTPServer(("127.0.0.1", 0), Grid)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            self.venv(self.repo)
            (self.repo / "grid" / ".env").write_text("NODE_ID=pc1\nGRID_SHARED_TOKEN=" + "T" * 40 + "\n")
            inv = self.inventory(coordinator_port=server.server_port)
            for verb, state in (("pause", "STOPPING"), ("resume", "RESUMING"), ("state", "STOPPED")):
                code, out = self.run_tool(verb, inventory=inv)
                self.assertEqual(code, 0, out)
                self.assertIn("system state: " + state, out)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual([(m, p) for m, p, _ in seen],
                         [("POST", "/fleet/pause"), ("POST", "/fleet/resume"), ("GET", "/fleet/state")])
        self.assertEqual({t for _, _, t in seen}, {"T" * 40})
        self.assertEqual({c["target"] for c in self.calls()}, {"u@pc1"})   # only the coordinator PC


def decoded(line):
    """The PowerShell text of one dry-run line."""
    return base64.b64decode(line.rsplit("-EncodedCommand ", 1)[1].split()[0]).decode("utf-16-le")


COMMIT_A, COMMIT_B = "a" * 40, "b" * 40


class ServiceDeploymentTests(unittest.TestCase):
    """Scheduled tasks, pinned deploys, rollback and uninstall (no network)."""

    setUp = ClusterToolTests.setUp
    inventory = ClusterToolTests.inventory
    run_tool = ClusterToolTests.run_tool
    calls = ClusterToolTests.calls

    def loaded(self, **overrides):
        return cluster.load_inventory(self.inventory(**overrides))

    def args(self, **values):
        base = {"dry_run": False, "hosts": None, "timeout": 12, "ssh": "ssh", "json": False,
                "inventory": str(self.tmp / "inv.json"), "purge_data": False}
        return type("Args", (), {**base, **values})()

    def test_each_role_is_a_boot_task_that_restarts_and_runs_without_a_logon(self):
        inv = self.loaded(repo="C:/Users/RUNNER~1/My Trade")
        pc3 = inv["hosts"][2]
        script = "; ".join(cluster.register_lines(inv, pc3, "worker"))
        for part in ("New-ScheduledTaskTrigger -AtStartup", "-RestartCount 999",
                     "-RestartInterval (New-TimeSpan -Minutes 1)", "-UserId 'SYSTEM' -LogonType ServiceAccount",
                     "-MultipleInstances IgnoreNew", "$s.ExecutionTimeLimit='PT0S'",
                     "-WorkingDirectory 'C:\\Users\\RUNNER~1\\My Trade\\grid'",
                     "-Execute 'C:\\Users\\RUNNER~1\\My Trade\\.venv\\Scripts\\python.exe'",
                     f"-TaskPath '\\TradeCluster\\' -TaskName '{cluster.task_name(inv, pc3, 'worker')}'",
                     "throw 'task "):
            self.assertIn(part, script)
        argument = script.split("-Argument '", 1)[1].split("' -WorkingDirectory", 1)[0]
        self.assertIn('"C:/Users/RUNNER~1/My Trade/uni/scripts/run_service.py"', argument)
        self.assertIn("--restart", argument)
        self.assertIn('--env-file "C:/Users/RUNNER~1/My Trade/grid/.env"', argument)
        self.assertTrue(argument.endswith('-- "C:/Users/RUNNER~1/My Trade/.venv/Scripts/python.exe" run_worker.py'))
        self.assertNotIn("Start-ScheduledTask", script)        # config registers, start starts
        # Each checkout has its own tasks; the name never carries inventory text.
        other = self.loaded(repo="D:/trade")
        self.assertNotEqual(cluster.task_name(other, other["hosts"][2], "worker"),
                            cluster.task_name(inv, pc3, "worker"))
        self.assertRegex(cluster.task_name(inv, pc3, "terminan"), r"^terminan-[0-9a-f]{8}$")

    def test_stop_is_polite_first_then_forced_and_disables_boot_start(self):
        code, out = self.run_tool("--dry-run", "stop", "--hosts", "pc3")
        self.assertEqual(code, 0, out)
        tasks, processes = (decoded(line) for line in out.splitlines())
        polite, forced = tasks.index("New-Item -ItemType File"), tasks.index("Stop-ScheduledTask")
        self.assertLess(tasks.index("Disable-ScheduledTask"), polite)
        self.assertLess(polite, tasks.index("Start-Sleep"))
        self.assertLess(tasks.index("Start-Sleep"), forced)
        self.assertIn(f"{self.repo}/logs/worker.log.stop", tasks)
        self.assertIn("Stop-Process", processes)                 # leftovers of this checkout only
        self.assertIn("throw ('still running: '", processes)

    def test_status_reads_the_task_state(self):
        code, out = self.run_tool("--dry-run", "status", "--hosts", "pc3")
        self.assertEqual(code, 0, out)
        scripts = [decoded(line) for line in out.splitlines()]
        self.assertEqual(len(scripts), 3)
        self.assertTrue(all("Get-ScheduledTaskInfo" in s and "'not registered'" in s for s in scripts))

    def test_deploy_puts_one_exact_commit_on_every_pc_with_services_stopped_during_install(self):
        code, out = self.run_tool("--dry-run", "deploy", "--ref", COMMIT_A)
        self.assertEqual(code, 0, out)
        self.assertIn(f"deploy {COMMIT_A}", out)
        self.assertNotIn("pull", out)
        for name in ("pc1", "pc2", "pc3"):
            steps = [line.split("]", 1)[0].split("[", 1)[1] for line in out.splitlines() if line.startswith(name + " [")]
            # Linux PCs have no tasks: their "stop tasks" only records the running roles.
            self.assertEqual(steps[:4], ["prepare", "stop tasks", "stop", "install"])
            self.assertEqual(steps[-1], "start")
            self.assertTrue(all(s.startswith("start") for s in steps[4:]))
        linux = [line for line in out.splitlines() if line.startswith("pc1 [install]")][0]
        self.assertIn(f"checkout --quiet --detach {COMMIT_A}", linux)
        self.assertIn(".git/trade-deploy-previous", linux)
        windows = {line.split("]", 1)[0] + "]": decoded(line) for line in out.splitlines() if line.startswith("pc3 [")}
        self.assertIn(f"checkout --quiet --detach '{COMMIT_A}'", windows["pc3 [install]"])
        self.assertIn("pip install", windows["pc3 [install]"])
        self.assertIn(f"throw 'commit {COMMIT_A} is not on origin", windows["pc3 [prepare]"])
        self.assertIn("trade-deploy-running", windows["pc3 [stop tasks]"])
        self.assertIn("Start-ScheduledTask", windows["pc3 [start worker]"])
        self.assertIn("-contains 'worker'", windows["pc3 [start worker]"])   # only what was running

    def test_research_extras_install_math_research_extra_only_where_asked(self):
        hosts = [{"name": "pc1", "ssh": "u@pc1", "os": "linux", "roles": ["control", "worker"]},
                 {"name": "pc2", "ssh": "u@pc2", "os": "linux", "roles": ["worker"], "research_extras": True},
                 {"name": "pc3", "ssh": "u@pc3", "os": "windows", "roles": ["worker"], "research_extras": True}]
        code, out = self.run_tool("--dry-run", "deploy", "--ref", COMMIT_A, inventory=self.inventory(hosts=hosts))
        self.assertEqual(code, 0, out)
        lines = {line.split("]", 1)[0] + "]": decoded(line) if line.startswith("pc3 [") else line
                 for line in out.splitlines() if "[install]" in line}
        self.assertNotIn("math[research]", lines["pc1 [install]"])
        self.assertIn("/math[research]", lines["pc2 [install]"])
        self.assertIn("/math[research]'", lines["pc3 [install]"])
        bad = [dict(hosts[1], research_extras="yes")]
        code, out = self.run_tool("--dry-run", "deploy", "--ref", COMMIT_A,
                                  inventory=self.inventory(hosts=[hosts[0]] + bad))
        self.assertEqual(code, 2)

    def test_deploy_ref_is_resolved_here_and_validated(self):
        with mock.patch.object(cluster.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, COMMIT_B + "\n", "")) as git:
            self.assertEqual(cluster.resolve_ref("origin/main"), COMMIT_B)
        argv = git.call_args.args[0]
        self.assertEqual(argv[-2:], ["--end-of-options", "origin/main^{commit}"])
        with mock.patch.object(cluster.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 1, "", "")):
            with self.assertRaisesRegex(cluster.InventoryError, "not a commit"):
                cluster.resolve_ref("no-such-branch")
        for bad in ("--upload-pack=x", "a..b", "HEAD^{tree}", "main;calc", "x y", "-x"):
            code, _ = self.run_tool("--dry-run", "deploy", f"--ref={bad}")
            self.assertEqual(code, 2, bad)
        self.assertEqual(self.calls(), [])
        for argv in (("--ref", COMMIT_A, "stop"), ("--purge-data", "stop")):
            code, _ = self.run_tool("--dry-run", *argv)
            self.assertEqual(code, 2, argv)

    def test_failed_pc_is_reported_with_its_step(self):
        inv = self.loaded()

        def fake(_args, host, command, _timeout):
            if host["name"] == "pc2" and "pip install" in command:
                return 1, "", "pip: no matching distribution"
            return 0, "ok", ""

        out = io.StringIO()
        with mock.patch.object(cluster, "ssh", side_effect=fake) as ssh:
            self.assertEqual(cluster.run_deploy(inv, self.args(), out, COMMIT_A), 1)
        text = out.getvalue()
        self.assertIn("pc2          FAIL  at step install: pip: no matching distribution", text)
        self.assertIn("its roles stay stopped", text)
        self.assertIn("pc1          ok    at aaaaaaaaaaaa", text)
        self.assertIn("failed on 1/3 PC(s): pc2 (install)", text)
        pc2 = [c.args[2] for c in ssh.call_args_list if c.args[1]["name"] == "pc2"]
        self.assertFalse(any("nohup" in c for c in pc2))   # nothing started on top of a broken install

    def probe_rows(self, commits):
        def fake(_args, host, _command, _timeout, stdin_text=None):
            row = {"cpu_count": 4, "python": "3.13", "python313": True, "coordinator_reachable": True,
                   "commit": commits[host["name"]]}
            return 0, json.dumps(row), ""
        return fake

    def test_check_fails_when_pcs_run_different_commits(self):
        inv = self.loaded()
        out = io.StringIO()
        with mock.patch.object(cluster, "ssh", side_effect=self.probe_rows({"pc1": COMMIT_A, "pc2": COMMIT_A,
                                                                            "pc3": COMMIT_B})):
            self.assertEqual(cluster.cmd_check(inv, self.args(), out, require_same_commit=True), 1)
            self.assertIn("the PCs run different commits: pc1=aaaaaaaa, pc2=aaaaaaaa, pc3=bbbbbbbb", out.getvalue())
            # Before the first deploy of an install the PCs may differ: reported, not fatal.
            self.assertEqual(cluster.cmd_check(inv, self.args(), io.StringIO()), 0)
        with mock.patch.object(cluster, "ssh", side_effect=self.probe_rows(dict.fromkeys(("pc1", "pc2", "pc3"),
                                                                                         COMMIT_A))):
            self.assertEqual(cluster.cmd_check(inv, self.args(), io.StringIO(), require_same_commit=True), 0)

    def test_check_prints_where_to_open_terminan(self):
        inv = self.loaded()
        out = io.StringIO()
        with mock.patch.object(cluster, "ssh", side_effect=self.probe_rows(dict.fromkeys(("pc1", "pc2", "pc3"),
                                                                                         COMMIT_A))):
            self.assertEqual(cluster.cmd_check(inv, self.args(), out), 0)
        hosts = [h for h in inv["hosts"] if "terminan" in h.get("roles", ())]
        self.assertTrue(hosts)
        for host in hosts:
            url = f"http://{cluster.url_host(cluster.service_address(host))}:{inv['terminan_port']}/"
            self.assertIn(f"terminan     {url} ({host['name']}", out.getvalue())
        self.assertEqual(inv["terminan_port"], 8770)

    def test_rollback_deploys_the_one_recorded_previous_commit(self):
        inv = self.loaded()
        for previous, expected in (({"pc1": COMMIT_B, "pc2": COMMIT_B, "pc3": COMMIT_B}, 0),
                                   ({"pc1": COMMIT_B, "pc2": COMMIT_A, "pc3": COMMIT_B}, 1),
                                   ({"pc1": COMMIT_B, "pc2": "", "pc3": COMMIT_B}, 1)):
            out = io.StringIO()
            with mock.patch.object(cluster, "ssh", side_effect=lambda _a, h, _c, _t: (0, previous[h["name"]], "")), \
                    mock.patch.object(cluster, "run_deploy", return_value=0) as deploy:
                self.assertEqual(cluster.run_rollback(inv, self.args(), out), expected, out.getvalue())
            if expected == 0:
                self.assertEqual(deploy.call_args.args[3], COMMIT_B)
            else:
                deploy.assert_not_called()

    def test_uninstall_removes_tasks_and_settings_but_keeps_data_unless_purged(self):
        code, out = self.run_tool("--dry-run", "uninstall", "--hosts", "pc3")
        self.assertEqual(code, 0, out)
        scripts = [decoded(line) for line in out.splitlines() if "-EncodedCommand" in line]
        text = "\n".join(scripts)
        self.assertLess(text.index("Disable-ScheduledTask"), text.index("Unregister-ScheduledTask"))
        self.assertEqual(text.count("Unregister-ScheduledTask"), 3)
        for path in ("grid/.env", "math/.env", "terminan/.env"):
            self.assertIn(f"Remove-Item -LiteralPath '{self.repo}/{path}'", text)
        self.assertNotIn("/logs'", text)
        self.assertNotIn("archive-cache", text)
        self.assertIn("kept: PostgreSQL databases, archive cache and logs", out)
        code, out = self.run_tool("--dry-run", "uninstall", "--purge-data", "--hosts", "pc3")
        self.assertEqual(code, 0, out)
        text = "\n".join(decoded(line) for line in out.splitlines() if "-EncodedCommand" in line)
        self.assertIn(f"Remove-Item -LiteralPath '{self.repo}/logs' -Recurse", text)
        self.assertIn("C:/ProgramData/BybitClusterGrid/archive-cache", text)
        for word in ("DROP", "psql", "pg_hba", "postgresql.conf", "Remove-Item -LiteralPath 'C:/Program Files/PostgreSQL"):
            self.assertNotIn(word, text)

    @POSIX
    def test_uninstall_on_a_linux_pc_deletes_settings_and_keeps_logs(self):
        hosts = [{"name": "pc1", "ssh": "u@pc1", "os": "linux", "roles": ["control", "worker"]}]
        inv = self.inventory(hosts=hosts)
        (self.repo / "grid" / ".env").write_text("GRID_SHARED_TOKEN=x\n")
        (self.repo / "logs").mkdir()
        (self.repo / "logs" / "worker.log").write_text("history")
        code, out = self.run_tool("uninstall", inventory=inv)
        self.assertEqual(code, 0, out)
        self.assertFalse((self.repo / "grid" / ".env").exists())
        self.assertEqual((self.repo / "logs" / "worker.log").read_text(), "history")
        code, out = self.run_tool("uninstall", "--purge-data", inventory=inv)
        self.assertEqual(code, 0, out)
        self.assertFalse((self.repo / "logs").exists())
        self.assertTrue((self.repo / "grid").is_dir())     # the checkout itself stays


if __name__ == "__main__":
    unittest.main()
