"""Guards of scripts/real_machine_smoke.py that need no PostgreSQL, wheels or network.

The full disposable run (venvs, private PostgreSQL, Grid, Math service, Terminan) is a
real-computer procedure described in docs/REAL_MACHINE_TEST_KIT.md.
"""
import importlib.util
import io
import json
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def smoke():
    spec = importlib.util.spec_from_file_location("real_machine_smoke", ROOT / "scripts/real_machine_smoke.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RealMachineSmokeGuards(unittest.TestCase):
    def test_plan_lists_every_stage_and_the_refusals(self):
        module = smoke()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(module.main(["plan"]), 0)
        plan = json.loads(out.getvalue())
        self.assertEqual(plan["stages"], list(module.STAGES))
        joined = " ".join(plan["not_authorized"]).lower()
        for word in ("service", "firewall", "existing postgresql", "order", "adminit", "outside --root"):
            self.assertIn(word, joined)

    def test_uninstall_refuses_a_directory_it_did_not_create(self):
        module = smoke()
        with tempfile.TemporaryDirectory() as parent:
            victim = Path(parent) / "data"
            victim.mkdir()
            (victim / "keep.txt").write_text("x")
            with self.assertRaises(SystemExit):
                module.uninstall(victim)
            self.assertTrue((victim / "keep.txt").exists())

    def test_uninstall_refuses_while_private_postgres_runs(self):
        module = smoke()
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "run"
            (root / "pg" / "data").mkdir(parents=True)
            (root / module.MARKER).write_text("x")
            (root / "pg" / "data" / "postmaster.pid").write_text("1")
            with self.assertRaises(SystemExit):
                module.uninstall(root)
            self.assertTrue(root.exists())

    def test_uninstall_removes_its_own_stopped_root(self):
        module = smoke()
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "run"
            (root / "logs").mkdir(parents=True)
            (root / module.MARKER).write_text("x")
            self.assertEqual(module.uninstall(root)["exists_after"], False)
            self.assertFalse(root.exists())

    def test_preflight_refuses_a_non_empty_root(self):
        module = smoke()
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "busy"
            root.mkdir()
            (root / "existing").write_text("x")
            args = module.argparse.Namespace(root=str(root), grid_src=parent, math_wheel=__file__,
                                             terminan_wheel=__file__, pg_bin=parent)
            run = module.Run(args)
            with self.assertRaises(module.StageFailed):
                run.preflight()
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["existing"])

    def test_child_environment_drops_module_and_database_settings(self):
        module = smoke()
        run = module.Run(module.argparse.Namespace(root=tempfile.gettempdir()))
        with unittest.mock.patch.dict("os.environ", {"PGPASSWORD": "p", "GRID_SHARED_TOKEN": "t",
                                                    "TERMINAN_GRID_TOKEN": "t", "PYTHONPATH": "x",
                                                    "MARKET_DATA_DSN": "d", "UNIFIED_MODULE_ID": "m",
                                                    "MATH_SERVICE_TOKEN": "t", "TERMINAN_MATH_TOKEN": "t"}):
            env = run.env(EXTRA="1")
        for key in ("PGPASSWORD", "GRID_SHARED_TOKEN", "TERMINAN_GRID_TOKEN", "PYTHONPATH",
                    "MARKET_DATA_DSN", "UNIFIED_MODULE_ID", "MATH_SERVICE_TOKEN", "TERMINAN_MATH_TOKEN"):
            self.assertNotIn(key, env)
        self.assertEqual(env["EXTRA"], "1")

    def test_terminan_venv_gets_no_math_wheel_and_math_runs_as_a_service(self):
        module = smoke()
        run = module.Run(module.argparse.Namespace(root=tempfile.gettempdir(), math_wheel="m.whl",
                                                   terminan_wheel="t.whl", grid_src="."))
        calls = []
        run.command = lambda name, argv, **kw: calls.append((name, [str(a) for a in argv]))
        run.state["grid_commit"] = "HEAD"
        with unittest.mock.patch.object(module.subprocess, "run"), \
                unittest.mock.patch.object(module.zipfile, "ZipFile"):
            run.install()
        terminan = [argv for name, argv in calls if name == "install-terminan" and "install" in argv
                    and "t.whl" in argv]
        self.assertEqual(len(terminan), 1)
        self.assertNotIn("m.whl", terminan[0])
        self.assertIn("mathsvc", module.STAGES)
        self.assertLess(module.STAGES.index("mathsvc"), module.STAGES.index("terminan"))

    def test_paper_sample_respects_math_no_lookahead(self):
        sample = smoke().paper_sample()
        self.assertGreaterEqual(sample["source"]["as_of_ms"],
                                max(event["event_ms"] for event in sample["events"]))
        self.assertEqual(sample["schema"], "terminan.paper.replay.v1")


if __name__ == "__main__":
    unittest.main()
