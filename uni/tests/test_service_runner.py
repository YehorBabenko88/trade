import importlib.util
import os
import time
from unittest import mock
from pathlib import Path
import sys
import tempfile
import unittest

spec=importlib.util.spec_from_file_location('service_runner',Path(__file__).resolve().parents[1]/'scripts/run_service.py')
runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)

class RunnerTests(unittest.TestCase):
    def test_second_launch_while_service_lock_is_held_skips_child(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "service.log"
            command = ["--log", str(path), "--", sys.executable, "-c", "raise SystemExit(7)"]
            with path.with_name(path.name + ".lock").open("a+b") as lock:
                self.assertTrue(runner.claim_service(lock))
                self.assertEqual(runner.main(command), 0)
                self.assertFalse(path.exists())
            self.assertEqual(runner.main(command), 7)

    def test_child_exit_and_unicode_stderr_are_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'service.log'
            code="import sys;sys.stdout.buffer.write(('данные'*2000).encode());sys.stderr.write('failure');sys.exit(7)"
            self.assertEqual(runner.main(['--log',str(path),'--',sys.executable,'-c',code]),7)
            self.assertEqual(path.read_text(encoding='utf-8'),'данные'*2000)
            self.assertEqual(Path(str(path)+'.err').read_text(encoding='utf-8'),'failure')

    def test_rotation_bounds_high_volume_output(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'service.log'
            self.assertEqual(runner.main(['--log',str(path),'--',sys.executable,'-c',"import sys;sys.stdout.buffer.write(b'x'*(45*1024**2))"]),0)
            logs=[p for p in Path(temp).glob('service.log*') if p.stat().st_size]
            self.assertLessEqual(len(logs),4)
            self.assertTrue(all(p.stat().st_size<=10*1024**2+4096 for p in logs))


POSIX = unittest.skipUnless(os.name == "posix", "POSIX signals")


class SupervisionTests(unittest.TestCase):
    """--restart, the polite stop file and the role environment."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.log = self.dir / "role.log"
        self.stop = self.dir / "role.log.stop"
        fast = mock.patch.multiple(runner, RESTART_MIN=0.05, RESTART_MAX=0.1)
        fast.start()
        self.addCleanup(fast.stop)

    @POSIX  # on Windows the polite stop is a console-wide Ctrl+C, meant for the task's own console
    def test_crashed_service_is_started_again_until_a_stop_is_requested(self):
        counter = self.dir / "runs"
        code = (f"import pathlib,time\nc=pathlib.Path({str(counter)!r})\n"
                "n=len(c.read_text()) if c.exists() else 0\nc.write_text('x'*(n+1))\n"
                f"if n+1>=3:\n    pathlib.Path({str(self.stop)!r}).touch(); time.sleep(30)\n"
                "raise SystemExit(3)\n")
        started = time.monotonic()
        result = runner.main(["--log", str(self.log), "--restart", "--grace", "5", "--", sys.executable, "-c", code])
        self.assertEqual(result, 0)                       # a requested stop is not a failure
        self.assertEqual(counter.read_text(), "xxx")      # two crashes, two restarts
        self.assertLess(time.monotonic() - started, 20)   # the sleeping third run was stopped politely
        notes = Path(str(self.log) + ".err").read_text()
        self.assertEqual(notes.count("service exited with 3: starting it again"), 2)
        self.assertIn("stop requested", notes)

    def test_without_restart_the_exit_code_is_kept_and_stale_stop_file_ignored(self):
        self.stop.touch()   # left over from before a reboot
        self.assertEqual(runner.main(["--log", str(self.log), "--", sys.executable, "-c", "raise SystemExit(7)"]), 7)
        self.assertFalse(self.stop.exists())

    @POSIX
    def test_service_that_ignores_the_polite_stop_is_killed_after_the_grace_period(self):
        code = (f"import pathlib,signal,time\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\n"
                f"pathlib.Path({str(self.stop)!r}).touch()\ntime.sleep(60)\n")
        started = time.monotonic()
        self.assertEqual(runner.main(["--log", str(self.log), "--restart", "--grace", "0.5", "--",
                                      sys.executable, "-c", code]), 0)
        self.assertLess(time.monotonic() - started, 30)
        self.assertIn("killing it", Path(str(self.log) + ".err").read_text())

    @POSIX
    def test_sigterm_to_the_runner_stops_the_service_without_restart(self):
        import subprocess
        script = Path(runner.__file__)
        ready = self.dir / "ready"
        code = (f"import pathlib,signal,sys,time\npathlib.Path({str(ready)!r}).touch()\n"
                "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\ntime.sleep(60)\n")
        proc = subprocess.Popen([sys.executable, str(script), "--log", str(self.log), "--restart", "--",
                                 sys.executable, "-c", code])
        deadline = time.monotonic() + 20
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=30), 0)
        self.assertIn("service stopped", Path(str(self.log) + ".err").read_text())

    def test_env_files_then_set_values_reach_the_service(self):
        env = self.dir / ".env"
        env.write_text("A=from file\r\nB=file\n# comment\nlower=no\n")
        out = self.dir / "env.txt"
        code = f"import os,pathlib;pathlib.Path({str(out)!r}).write_text(os.environ['A']+'|'+os.environ['B']+'|'+str('lower' in os.environ))"
        self.assertEqual(runner.main(["--log", str(self.log), "--env-file", str(env),
                                      "--env-file", str(self.dir / "missing.env"), "--set", "B=over",
                                      "--", sys.executable, "-c", code]), 0)
        self.assertEqual(out.read_text(), "from file|over|False")
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            runner.main(["--log", str(self.log), "--set", "bad value", "--", sys.executable, "-c", "pass"])
