import importlib.util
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
