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
import sys
import tempfile
import unittest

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

    def test_windows_commands_are_encoded_powershell(self):
        code, out = self.run_tool("--dry-run", "start", "--hosts", "pc3")
        self.assertEqual(code, 0)
        scripts = []
        for line in out.splitlines():
            encoded = line.rsplit("-EncodedCommand ", 1)[1]
            scripts.append(base64.b64decode(encoded).decode("utf-16-le"))
        self.assertEqual(len(scripts), 2)  # worker, terminan; not the coordinator on pc1
        terminan = [s for s in scripts if "'terminan'" in s]
        self.assertTrue(any("Start-Process" in s and "run_worker.py" in s for s in scripts))
        self.assertTrue(terminan and "TERMINAN_HOST='0.0.0.0'" in terminan[0])
        self.assertIn("TERMINAN_GRID_URL='http://pc1:9'", terminan[0])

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


if __name__ == "__main__":
    unittest.main()
