"""Cluster integration regressions; no SSH or installed services are touched."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import contextlib

spec = importlib.util.spec_from_file_location("cluster_review", Path(__file__).resolve().parents[1] / "scripts/cluster.py")
cluster = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cluster)


class ClusterRegressions(unittest.TestCase):
    @unittest.skipUnless(os.name=='nt' and shutil.which('powershell'),'Windows PowerShell required')
    def test_scoped_stop_never_targets_other_checkout(self):
        fixtures="function Get-CimInstance { [pscustomobject]@{CommandLine='C:/Trade/.venv/Scripts/python.exe run_worker.py';Name='python.exe';ProcessId=101}; [pscustomobject]@{CommandLine='C:/Other/.venv/Scripts/python.exe run_worker.py';Name='python.exe';ProcessId=202} }; function Stop-Process { param($Id,[switch]$Force); Write-Output ('STOPPED_ID='+$Id) }"
        command=cluster.remote_script({'os':'windows'},[fixtures,*cluster.match_lines({'os':'windows'},'worker','stop','C:/Trade')])
        result=subprocess.run(command.split(),capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('STOPPED_ID=101',result.stdout)
        self.assertNotIn('STOPPED_ID=202',result.stdout)

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell"), "Windows PowerShell required")
    def test_stop_continues_when_a_child_already_exited_with_its_parent(self):
        def stop(alive):
            fixtures = (
                "function Get-CimInstance { foreach ($i in 101,102,103) { [pscustomobject]@{"
                "CommandLine='C:/Trade/.venv/Scripts/python.exe run_worker.py';Name='python.exe';ProcessId=$i} } }; "
                "function Stop-Process { [CmdletBinding()] param($Id,[switch]$Force) "
                "if ($Id -eq 102) { Write-Error 'NoProcessFoundForGivenId' } else { Write-Output ('STOPPED_ID='+$Id) } }; "
                "function Start-Sleep {}; "
                "function Get-Process { [CmdletBinding()] param($Id) if ($Id -in @(" + alive + ")) { 'alive' } }")
            command = cluster.remote_script({"os": "windows"}, [
                fixtures, *cluster.stop_lines({"repo": "C:/Trade"}, {"os": "windows", "roles": ["worker"]})])
            return subprocess.run(command.split(), capture_output=True, text=True, errors="replace", timeout=30)

        gone = stop("")
        self.assertEqual(gone.returncode, 0, gone.stderr)
        self.assertIn("STOPPED_ID=103", gone.stdout)
        self.assertNotEqual(stop("103").returncode, 0)  # still running is a failure, not "stopped"

    def test_dry_run_does_not_create_credentials(self):
        with tempfile.TemporaryDirectory() as temp:
            args = type('Args', (), {'inventory': str(Path(temp) / 'cluster.json'), 'dry_run': True})()
            secrets = cluster.load_secrets(args, create=True)
            self.assertEqual(set(secrets), set(cluster.SECRET_KEYS))
            self.assertFalse(cluster.secrets_path(args).exists())

    def test_unattended_requires_database_authority_before_any_deployment(self):
        with mock.patch.object(cluster, "load_inventory", return_value=self.inventory()), \
                mock.patch.object(cluster, "cmd_check") as check, \
                mock.patch.object(cluster, "run_each") as deploy, \
                mock.patch.dict(os.environ, {"PGPASSWORD": ""}), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            result = cluster.main(["--inventory", "unused", "--unattended", "install"], out=io.StringIO())
        self.assertEqual(result, 2)
        self.assertIn("requires PGPASSWORD", errors.getvalue())
        check.assert_not_called()
        deploy.assert_not_called()

    def test_unattended_ssh_requires_an_already_trusted_host_key(self):
        args = type("Args", (), {"ssh": "ssh", "unattended": True})()
        with mock.patch.object(cluster.subprocess, "run") as run:
            cluster.ssh(args, {"ssh": "user@pc1"}, "hostname", 10)
        argv = run.call_args.args[0]
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertNotIn("StrictHostKeyChecking=accept-new", argv)
        self.assertIn("BatchMode=yes", argv)

    def test_existing_database_uses_limited_credentials_and_keeps_tokens(self):
        inv = {**self.inventory(), "database": {"mode": "existing"}}
        with tempfile.TemporaryDirectory() as temp:
            args = type("Args", (), {"inventory": str(Path(temp) / "cluster.json"),
                                     "dry_run": False, "unattended": True, "timeout": 12})()
            with mock.patch.dict(os.environ, {"TRADE_CLUSTER_DB_PASSWORD": "d" * 40}), \
                    mock.patch.object(cluster, "run_python", return_value=(0, '{"ok":true}')) as remote:
                self.assertEqual(cluster.stage_db(inv, args, io.StringIO()), 0)
                original = cluster.load_secrets(args)
                self.assertEqual(cluster.stage_db(inv, args, io.StringIO()), 0)
                self.assertEqual(cluster.load_secrets(args), original)
            script, payload = remote.call_args.args[3:5]
            self.assertIs(script, cluster.CONFIG_SCRIPT)
            self.assertTrue(payload["verify_write"])
            self.assertIn("d" * 40, payload["dsn"])

    def test_activation_waits_until_fleet_acknowledges(self):
        args = type("Args", (), {"dry_run": False, "wait": 0})()
        pending = {"ok": True, "status": 200, "body": {"state": "RESUMING"}}
        active = {"ok": True, "status": 200, "body": {"state": "ACTIVE"}}
        with mock.patch.object(cluster, "coordinator_call", side_effect=[pending, active]) as call:
            self.assertEqual(cluster.activate_installation(self.inventory(), args, io.StringIO()), 0)
        self.assertEqual([item.args[2:] for item in call.call_args_list],
                         [("POST", "/fleet/resume"), ("GET", "/fleet/state")])

    def test_old_secrets_gain_only_a_new_math_token(self):
        with tempfile.TemporaryDirectory() as temp:
            args = type('Args', (), {'inventory': str(Path(temp) / 'cluster.json')})()
            existing = {k: 'x' * 40 for k in cluster.SECRET_KEYS if k != 'math_service_token'}
            cluster.secrets_path(args).write_text(json.dumps(existing))
            upgraded = cluster.load_secrets(args)
            self.assertEqual({k: upgraded[k] for k in existing}, existing)
            self.assertGreaterEqual(len(upgraded['math_service_token']), 32)
            self.assertEqual(cluster.load_secrets(args), upgraded)

    def test_windows_services_leave_the_ssh_session_job(self):
        # Windows OpenSSH kills the session's job when the connection closes.
        inv = self.inventory()
        for host, role in ((inv["hosts"][0], "control"), (inv["hosts"][1], "math"), (inv["hosts"][1], "terminan")):
            command = cluster.remote_script(host, cluster.start_lines(inv, host, role))
            script = base64.b64decode(command.split("-EncodedCommand ", 1)[1]).decode("utf-16-le")
            self.assertIn("CREATE_BREAKAWAY_FROM_JOB", script)
            self.assertLess(len(command), 8191)  # cmd.exe command line limit

    def test_status_and_stop_fit_the_windows_command_line(self):
        host = {"name": "pc1", "ssh": "u@pc1", "roles": list(cluster.ROLES)}
        status = [line for role in cluster.roles_in_order(host)
                  for line in cluster.match_lines(host, role, "status", "C:/trade")]
        for lines in (status, cluster.stop_lines({"repo": "C:/trade"}, host)):
            self.assertLess(len(cluster.remote_script(host, lines)), 8191)

    def test_each_pc_can_use_its_own_ssh_key(self):
        args = type("Args", (), {"ssh": "ssh"})()
        with mock.patch.object(cluster.subprocess, "run") as run:
            cluster.ssh(args, {"ssh": "u@pc1", "identity_file": "~/.ssh/second key"}, "hostname", 10)
            cluster.ssh(args, {"ssh": "u@pc2"}, "hostname", 10)
        own, default = (call.args[0] for call in run.call_args_list)
        self.assertEqual(own[own.index("-i") + 1], "~/.ssh/second key")
        self.assertIn("IdentitiesOnly=yes", own)
        self.assertEqual(own[-2:], ["u@pc1", "hostname"])
        self.assertNotIn("-i", default)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cluster.json"
            for invalid in ("", "-oProxyCommand=x", 'a"b', 7):
                inv = self.inventory()
                inv["hosts"][0]["identity_file"] = invalid
                path.write_text(json.dumps(inv))
                with self.assertRaisesRegex(cluster.InventoryError, "identity_file"):
                    cluster.load_inventory(path)

    def test_windows_probe_does_not_depend_on_python_in_path(self):
        # On a clean Windows 11 "python" is the Microsoft Store stub.
        self.assertEqual(cluster.python_cmd({"os": "windows"}), "py")
        self.assertEqual(cluster.python_cmd({"os": "linux"}), "python3")

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell"), "Windows PowerShell required")
    def test_policy_probe_ignores_block_rules_of_another_account(self):
        def broad(local_user):
            fixtures = (
                "function Get-NetFirewallRule { param($PolicyStore,$ErrorAction) [pscustomobject]@{Enabled='True';"
                "Action='Block';DisplayName='codex_sandbox_offline_block_inbound';Direction='Inbound'} }; "
                "function Get-NetFirewallPortFilter { param([Parameter(ValueFromPipeline)]$r) process { "
                "[pscustomobject]@{Protocol='Any';LocalPort='Any';RemotePort='Any'} } }; "
                "function Get-NetFirewallApplicationFilter { param([Parameter(ValueFromPipeline)]$r) process { "
                "[pscustomobject]@{Program='Any'} } }; "
                "function Get-NetFirewallSecurityFilter { param([Parameter(ValueFromPipeline)]$r) process { "
                "[pscustomobject]@{LocalUser=" + local_user + "} } }")
            command = cluster.remote_script({"os": "windows"}, [fixtures, cluster.WINDOWS_NETWORK_POLICY_PROBE])
            result = subprocess.run(command.split(), capture_output=True, text=True, errors="replace", timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout.strip().splitlines()[-1])["rules"][0]["broad"]

        me = "$([Security.Principal.WindowsIdentity]::GetCurrent().User.Value)"
        self.assertFalse(broad("'O:LSD:(A;;CC;;;S-1-5-21-1-2-3-1006)'"))
        self.assertTrue(broad("'Any'"))
        self.assertTrue(broad(f'"O:LSD:(A;;CC;;;{me})"'))
        self.assertTrue(broad("'O:LSD:(A;;CC;;;WD)'"))   # Everyone
        self.assertTrue(broad("'not a descriptor'"))      # unreadable scope is not proof of safety

    def test_workers_stage_starts_and_waits_only_for_selected_hosts(self):
        inv = self.inventory()
        inv["hosts"] = [{"name": n, "ssh": f"u@{n}", "roles": r} for n, r in
                        (("pc1", ["control", "worker"]), ("pc2", ["worker"]), ("ls7", ["worker"]))]
        args = type("Args", (), {"dry_run": False, "hosts": "pc1,pc2", "wait": 0})()
        body = {"nodes": [{"node_id": n, "online": True} for n in ("pc1", "pc2")]}
        with mock.patch.object(cluster, "start_roles", return_value=0) as start, \
                mock.patch.object(cluster, "summary", return_value=body):
            self.assertEqual(cluster.stage_workers(inv, args, io.StringIO()), 0)
            self.assertEqual([h["name"] for h in start.call_args.args[3]], ["pc1", "pc2"])
            args.hosts = None
            self.assertEqual(cluster.stage_workers(inv, args, io.StringIO()), 1)

    def test_acceptance_uses_the_configured_number_of_symbols(self):
        inv = self.inventory()
        inv["hosts"][1]["roles"].append("worker")
        args = type("Args", (), {"dry_run": False, "hosts": None, "timeout": 12, "wait": 0, "json": False})()
        with self.assertRaisesRegex(cluster.InventoryError, "market_symbols"):
            cluster.accept_installation(inv, args, io.StringIO())
        inv["market_symbols"] = ["BTCUSDT", "ETHUSDT"]
        rows = {"ok": True, "instruments": [{"symbol": s, "ok": True, "errors": {}} for s in inv["market_symbols"]]}
        out = io.StringIO()
        with mock.patch.object(cluster, "check_network_policy", return_value=0), \
                mock.patch.object(cluster, "stage_network", return_value=0), \
                mock.patch.object(cluster, "run_python", return_value=(0, json.dumps(rows))):
            self.assertEqual(cluster.accept_installation(inv, args, out), 0)
        self.assertIn("2/2 instruments accepted", out.getvalue())

    def inventory(self):
        return {"repo": "C:/trade", "coordinator": "pc1", "coordinator_port": 19001,
                "terminan_port": 19002, "math_service_port": 19003,
                "hosts": [{"name": "pc1", "ssh": "u@pc1", "roles": ["control"]},
                          {"name": "pc2", "ssh": "u@pc2", "roles": ["terminan"]}]}

    def test_terminal_gets_local_math_service_and_matching_credentials(self):
        inv = self.inventory()
        sec = {key: key + "x" * 40 for key in (*cluster.SECRET_KEYS, "math_service_token")}
        files, _ = cluster.env_files(inv, inv["hosts"][1], sec, cluster.db_settings(inv))
        self.assertIn("C:/trade/math/.env", files)
        self.assertIn("MATH_SERVICE_HOST=127.0.0.1\n", files["C:/trade/math/.env"])
        self.assertIn("MATH_SERVICE_PORT=19003\n", files["C:/trade/math/.env"])
        self.assertIn("MATH_SERVICE_TOKEN=" + sec["math_service_token"], files["C:/trade/math/.env"])
        self.assertIn("TERMINAN_MATH_URL=http://127.0.0.1:19003\n", files["C:/trade/terminan/.env"])
        self.assertIn("TERMINAN_MATH_TOKEN=" + sec["math_service_token"], files["C:/trade/terminan/.env"])
        roles = cluster.roles_in_order(inv["hosts"][1])
        self.assertLess(roles.index("math"), roles.index("terminan"))
        self.assertEqual(cluster.roles_in_order(inv["hosts"][1], reverse=True), list(reversed(roles)))

    def test_coordinator_receives_configured_port(self):
        inv = self.inventory()
        files, _ = cluster.env_files(inv, inv["hosts"][0],
                                    {k: "x" * 40 for k in cluster.SECRET_KEYS}, cluster.db_settings(inv))
        self.assertIn("COORDINATOR_PORT=19001\n", files["C:/trade/grid/.env"])

    def test_firewall_cleanup_matches_only_journalled_allow_rules(self):
        inv = self.inventory()
        with tempfile.TemporaryDirectory() as temp:
            args = type("Args", (), {"inventory": str(Path(temp) / "cluster.json"),
                                     "dry_run": False, "timeout": 12})()
            owner = cluster.firewall_journal(inv, args, create=True)
            self.assertEqual(cluster.firewall_journal(inv, args, create=True), owner)
            added = cluster.firewall_lines(inv, inv["hosts"][0], cluster.db_settings(inv), owner)
            self.assertIn(f"-Name 'trade-grid-coordinator-{owner}'", added[0])
            with mock.patch.object(cluster, "run_each", return_value=0) as run:
                self.assertEqual(cluster.cleanup_firewall(inv, args, io.StringIO()), 0)
            commands = run.call_args.args[3](inv["hosts"][0])
            self.assertIn(f"-Name 'trade-grid-coordinator-{owner}'", commands[0][0])
            self.assertIn(f"Trade installer journal {owner}", commands[0][1])
            self.assertIn("$rule | Remove-NetFirewallRule", commands[0][1])
            with self.assertRaisesRegex(cluster.InventoryError, "different inventory"):
                cluster.firewall_journal({**inv, "coordinator_port": 11111}, args)

    def test_inventory_market_symbols_are_validated_and_shared(self):
        inv = self.inventory()
        inv["market_symbols"] = ["BTCUSDT", "ETHUSDT"]
        sec = {key: "x" * 40 for key in (*cluster.SECRET_KEYS, "math_service_token")}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cluster.json"
            path.write_text(json.dumps(inv))
            parsed = cluster.load_inventory(path)
            for host in parsed["hosts"]:
                files, _ = cluster.env_files(parsed, host, sec, cluster.db_settings(parsed))
                self.assertIn('MARKET_SYMBOLS=["BTCUSDT","ETHUSDT"]\n', files["C:/trade/grid/.env"])
            linux = {**parsed["hosts"][0], "os": "linux"}
            files, _ = cluster.env_files(parsed, linux, sec, cluster.db_settings(parsed))
            self.assertIn("MARKET_SYMBOLS='[\"BTCUSDT\",\"ETHUSDT\"]'\n", files["C:/trade/grid/.env"])
            for invalid in ([], ["BTCUSDT", "BTCUSDT"], ["btc-usdt"], ["BTCUSDT", {}]):
                path.write_text(json.dumps({**inv, "market_symbols": invalid}))
                with self.assertRaisesRegex(cluster.InventoryError, "market_symbols"):
                    cluster.load_inventory(path)

    def test_restart_waits_for_math_and_terminal_source(self):
        inv = self.inventory()
        events = []

        def start(_inv, _args, _out, _hosts, roles):
            events.append(roles)
            return 0

        def probe(_args, _inv, _host, script, _params, _timeout):
            if script == cluster.MATH_PROBE:
                events.append("math ready")
                return 0, '{"ok": true}'
            events.append("terminal source unavailable")
            return 0, '{"ok": false}'

        with mock.patch.object(cluster, "load_inventory", return_value=inv), \
                mock.patch.object(cluster, "run_each", return_value=0), \
                mock.patch.object(cluster, "stage_control") as control, \
                mock.patch.object(cluster, "stage_network", return_value=0), \
                mock.patch.object(cluster, "start_roles", side_effect=start), \
                mock.patch.object(cluster, "run_python", side_effect=probe):
            result = cluster.main(["--inventory", "unused", "--hosts", "pc2", "--wait", "0", "restart"],
                                  out=io.StringIO())
        self.assertEqual(result, 1)
        control.assert_not_called()
        self.assertEqual(events, [("worker", "archive"), ("math",), "math ready",
                                  ("terminan",), "terminal source unavailable"])

    def test_worker_launch_stops_on_network_failure(self):
        inv = self.inventory()
        with mock.patch.object(cluster, "load_inventory", return_value=inv), \
                mock.patch.object(cluster, "stage_network", return_value=1), \
                mock.patch.object(cluster, "start_roles") as start:
            result = cluster.main(["--inventory", "unused", "--hosts", "pc2", "start"], out=io.StringIO())
        self.assertEqual(result, 1)
        start.assert_not_called()

    def test_existing_isolation_blocks_unattended_install_before_deploy(self):
        inv = self.inventory()
        policy = {"rules": [{"name": "codex_sandbox_offline_block_outbound",
                             "direction": "Outbound", "broad": True}]}
        out = io.StringIO()
        with mock.patch.object(cluster, "load_inventory", return_value=inv), \
                mock.patch.object(cluster, "ssh", return_value=(0, json.dumps(policy), "")), \
                mock.patch.object(cluster, "run_each") as deploy, \
                mock.patch.dict(os.environ, {"PGPASSWORD": "test-not-a-production-password"}):
            result = cluster.main(["--inventory", "unused", "--unattended", "install"], out=out)
        self.assertEqual(result, 1)
        self.assertIn("BLOCKED  Outbound codex_sandbox_offline_block_outbound", out.getvalue())
        deploy.assert_not_called()

    def test_six_host_probe_uses_service_address_and_reports_the_blocked_pc(self):
        inv = self.inventory()
        inv["hosts"][0]["service_address"] = "10.0.0.1"
        inv["hosts"].extend({"name": name, "ssh": f"user@ssh-{name}", "roles": ["worker"]}
                            for name in ("ls5", "ls7", "pc3", "pc4"))

        def run(_args, _inv, host, script, params, _timeout):
            self.assertIs(script, cluster.NETWORK_PROBE)
            self.assertEqual(params["address"], "127.0.0.1" if host["name"] == "pc1" else "10.0.0.1")
            if host["name"] == "pc4":
                return 0, '{"ok":false,"layer":"network","reason":"connection timed out"}'
            return 0, '{"ok":true,"state":"INFRA_ONLY"}'

        args = type("Args", (), {"dry_run": False, "hosts": None, "timeout": 12})()
        out = io.StringIO()
        with mock.patch.object(cluster, "run_python", side_effect=run) as probe:
            self.assertEqual(cluster.stage_network(inv, args, out), 1)
        self.assertEqual(probe.call_count, 6)
        self.assertEqual(out.getvalue().count("ok    http"), 5)
        self.assertIn("pc4          FAIL  http://10.0.0.1:19001 [network]", out.getvalue())

    def test_archive_database_probe_waits_for_firewall_configuration(self):
        inv = self.inventory()
        inv["hosts"][1]["roles"].append("archive")
        args = type("Args", (), {"dry_run": False, "hosts": None, "timeout": 12})()
        sec = {key: "x" * 40 for key in (*cluster.SECRET_KEYS, "math_service_token")}
        firewall = []

        def apply_firewall(*_args):
            firewall.append(True)
            return 0, "configured", ""

        def probe(_args, _inv, _host, _script, params, _timeout):
            if params.get("dsn"):
                self.assertEqual(len(firewall), 3)
                return 0, '{"ok":true,"files":[],"database":"login ok"}'
            return 0, '{"ok":true,"files":["grid/.env"]}'

        with mock.patch.object(cluster, "load_secrets", return_value=sec), \
                mock.patch.object(cluster, "ssh", side_effect=apply_firewall), \
                mock.patch.object(cluster, "run_python", side_effect=probe):
            self.assertEqual(cluster.stage_config(inv, args, io.StringIO()), 0)

    def test_service_address_separates_ssh_and_runtime_traffic(self):
        inv = self.inventory()
        control, term = inv["hosts"]
        control["service_address"] = "10.0.0.1"
        term["roles"].append("archive")
        sec = {key: "x" * 40 for key in (*cluster.SECRET_KEYS, "math_service_token")}
        files, dsn = cluster.env_files(inv, term, sec, cluster.db_settings(inv))
        self.assertIn("@10.0.0.1:", dsn)
        self.assertIn("TERMINAN_GRID_URL=http://10.0.0.1:19001\n", files["C:/trade/terminan/.env"])
        self.assertEqual(cluster.grid_url(inv, control), "http://127.0.0.1:19001")
        self.assertEqual(control["ssh"], "u@pc1")

    def test_network_probe_distinguishes_service_identity_and_token_refusal(self):
        requests = []

        class Fixture(BaseHTTPRequestHandler):
            def do_GET(self):
                token = self.headers.get("X-Grid-Token")
                requests.append((self.path, token))
                if self.path == "/health":
                    status, payload = 200, {"service": self.server.service_name}
                elif token == "lab-token":
                    status, payload = 200, {"state": "INFRA_ONLY"}
                else:
                    status, payload = 401, {}
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        server.service_name = "Bybit Cluster Grid Coordinator"
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                envfile = Path(temp) / ".env"
                params = {"address": "127.0.0.1", "port": server.server_port, "envfile": str(envfile)}

                def probe(token):
                    envfile.write_text(f"GRID_SHARED_TOKEN={token}\n")
                    script = cluster.with_params(cluster.NETWORK_PROBE, params)
                    result = subprocess.run([sys.executable, "-"], input=script, capture_output=True,
                                            text=True, check=True, timeout=12)
                    return json.loads(result.stdout)

                self.assertEqual(probe("lab-token"), {"ok": True, "state": "INFRA_ONLY"})
                self.assertEqual(probe("wrong")["layer"], "authentication")
                requests.clear()
                server.service_name = "other HTTP service"
                self.assertEqual(probe("lab-token")["layer"], "service")
                self.assertEqual(requests, [("/health", None)])
        finally:
            server.shutdown()
            thread.join(5)
            server.server_close()

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell"), "Windows PowerShell required")
    def test_native_command_failure_stops_remote_deploy(self):
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "should-not-exist"
            command = cluster.remote_script({"os": "windows"}, [
                "& " + cluster.ps_quote(sys.executable) + " -c 'raise SystemExit(7)'",
                "Set-Content -LiteralPath " + cluster.ps_quote(str(marker)) + " -Value continued"])
            encoded = command.split("-EncodedCommand ", 1)[1]
            # Exercise the actual Windows PowerShell 5.1 exit semantics.
            result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                                     "-EncodedCommand", encoded], capture_output=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(marker.exists(), base64.b64decode(encoded).decode("utf-16-le"))

    @unittest.skipUnless(os.name == "nt", "Windows ACL handling")
    def test_config_acl_failure_preserves_existing_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / '.env'
            path.write_text('old-private-settings')

            def denied(*args, **kwargs):
                if kwargs.get('check'):
                    raise subprocess.CalledProcessError(1, args[0])
                return subprocess.CompletedProcess(args[0], 1, stdout=b'', stderr=b'')

            with mock.patch('subprocess.run', side_effect=denied):
                with self.assertRaises(subprocess.CalledProcessError):
                    exec(cluster.CONFIG_SCRIPT, {'P': {'files': {str(path): 'new-secret'}, 'dsn': None},
                                                  'json': __import__('json')})
            self.assertEqual(path.read_text(), 'old-private-settings')

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell"), "Windows launcher required")
    def test_windows_launcher_releases_ssh_pipes_before_child_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'math').mkdir()
            runner=root/'uni/scripts/run_service.py';runner.parent.mkdir(parents=True)
            runner.write_bytes((Path(__file__).resolve().parents[1]/'scripts/run_service.py').read_bytes())
            release = root / 'release'
            (root / 'math/wait.py').write_text(
                "import pathlib,time\n"
                f"release=pathlib.Path({str(release)!r})\n"
                "deadline=time.monotonic()+10\n"
                "while not release.exists() and time.monotonic()<deadline: time.sleep(.05)\n")
            host = {'os': 'windows'}
            with mock.patch.object(cluster, 'venv_python', return_value=sys.executable), \
                    mock.patch.dict(cluster.ROLE_COMMANDS, {'math': ('math', ['wait.py'], 'wait.py')}):
                command = cluster.remote_script(host, cluster.start_lines({'repo': temp}, host, 'math'))
            process = subprocess.Popen(command.split(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            child_pid = None
            try:
                try:
                    stdout, _ = process.communicate(timeout=3)
                    child_pid = int(stdout.strip().splitlines()[-1])
                except subprocess.TimeoutExpired:
                    self.fail('launcher kept SSH output pipes open until the service exited')
                self.assertEqual(process.returncode, 0)
            finally:
                release.touch()
                process.communicate(timeout=15)
                if child_pid is not None:
                    # The SSH pipe must close first, but the fixture's child
                    # must exit before TemporaryDirectory removes its logs.
                    import ctypes
                    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
                    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
                    kernel.OpenProcess.restype = ctypes.c_void_p
                    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
                    handle = kernel.OpenProcess(0x100000, 0, child_pid)
                    if handle:
                        try:
                            self.assertEqual(kernel.WaitForSingleObject(handle, 5000), 0)
                        finally:
                            kernel.CloseHandle(handle)
