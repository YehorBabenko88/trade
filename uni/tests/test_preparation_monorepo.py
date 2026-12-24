"""Real disposable Git trees: standalone and monorepo source boundaries."""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
import unittest

DRIVER=Path(__file__).resolve().parents[1]/'tools/ci/qualify_preparation_integrity.py'
spec=importlib.util.spec_from_file_location('preparation_scope',DRIVER)
driver=importlib.util.module_from_spec(spec);spec.loader.exec_module(driver)

class PreparationScopeTests(unittest.TestCase):
    def exercise(self,monorepo):
        git=shutil.which('git');self.assertIsNotNone(git)
        with tempfile.TemporaryDirectory() as temporary:
            repo=Path(temporary).resolve()
            def command(*args):
                return subprocess.check_output([git,'-C',str(repo),*args],stderr=subprocess.STDOUT)
            command('init','-q')
            root=repo/'uni' if monorepo else repo;root.mkdir(exist_ok=True)
            (root/'a.py').write_bytes(b'x=1\n')
            if monorepo:(repo/'outside.txt').write_bytes(b'other owner\n')
            command('add','.')
            command('-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','fixture')
            head=command('rev-parse','HEAD').decode().strip()
            result=driver.snapshot(root,git,head)
            self.assertEqual(set(result['files']),{'a.py'})
            raw=subprocess.check_output([git,'-C',str(root),'cat-file','blob',head+':./a.py'])
            self.assertEqual(raw,b'x=1\n')
            (root/'a.py').write_bytes(b'x=2\n')
            with self.assertRaises(ValueError):driver.snapshot(root,git,head)
    def test_standalone_exact_source(self):self.exercise(False)
    def test_monorepo_scopes_exact_source_to_uni(self):self.exercise(True)
    def test_crash_fixture_cannot_inherit_the_workers_control_pipe(self):
        code='''
import sys,threading,unittest,os,time
sys.path.insert(0,sys.argv[1])
ready=threading.Event()
def control():
 ready.set();sys.stdin.readline()
threading.Thread(target=control,daemon=True).start();ready.wait();time.sleep(.05)
suite=unittest.defaultTestLoader.loadTestsFromName('tests.test_agent5_scheduler_components.DurablePreparationTests.test_process_crash_before_event_commit_recovers_without_partial_hold')
result=unittest.TextTestRunner().run(suite)
os._exit(0 if result.wasSuccessful() else 1)
'''
        with tempfile.TemporaryFile() as log:
            process=subprocess.Popen([sys.executable,'-I','-S','-B','-c',code,str(DRIVER.parents[2])],
                                     stdin=subprocess.PIPE,stdout=log,stderr=log)
            try:process.wait(timeout=30)
            finally:
                if process.poll() is None:process.kill();process.wait(timeout=5)
                process.stdin.close()
            log.seek(0)
            self.assertEqual(process.returncode,0,log.read().decode(errors='replace'))
