import hashlib,os,shutil,subprocess,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch

REPO=Path(__file__).resolve().parents[2]
BOOTSTRAP=REPO/'tools/physical_dev/bootstrap.py'

def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def real_tools():
    """Non-symlink interpreter and Git (the adapter refuses linked tool paths)."""
    python=Path(os.path.realpath(sys.executable));found=shutil.which('git')
    if found is None:raise unittest.SkipTest('git executable unavailable')
    return python,Path(os.path.realpath(found))

class BootstrapPathTests(unittest.TestCase):
    def test_audit_admits_only_pinned_git_with_no_replace_objects_prefix(self):
        from tools.physical_dev.bootstrap import validate_child_audit
        git='C:/private tooling/git.exe'
        selected=[git,'--no-replace-objects','-c','core.fsmonitor=false','-c','core.hooksPath='+os.devnull,'-C','C:/private source','rev-parse','HEAD']
        commandline=subprocess.list2cmdline(selected)
        # Windows audits the list2cmdline string; executable is None unless given.
        self.assertIsNone(validate_child_audit(None,commandline,git,'nt',selected=selected))
        self.assertIsNone(validate_child_audit(git,commandline,git,'nt',selected=selected))
        self.assertIsNone(validate_child_audit(git,selected,git,'posix'))
        for exe,raw,platform in [('C:/foreign/git.exe',commandline,'nt'),(None,subprocess.list2cmdline(['C:/foreign/git.exe',*selected[1:]]),'nt'),
                (None,subprocess.list2cmdline([git,*selected[2:]]),'nt'),(None,subprocess.list2cmdline([git]),'nt'),(git,selected,'nt'),
                (git,commandline,'posix'),('/foreign/git',selected,'posix'),(git,['git',*selected[1:]],'posix'),(git,[git,'status'],'posix'),
                (None,selected,'posix'),(git,selected,'java')]:
            with self.subTest(platform=platform,exe=exe,raw=str(raw)[:60]),self.assertRaises(RuntimeError):validate_child_audit(exe,raw,git,platform)

    def test_allocate_existing_stand_contract_requires_new_empty_directory(self):
        # The current stand requires an isolated runtime, so exercise it in a real
        # -I -S -B child with actual tool pins instead of the in-process pytest.
        python,git=real_tools()
        code='\n'.join(['import sys','sys.path.insert(0,sys.argv[1])','from pathlib import Path',
            'from tools.physical_dev.bootstrap import allocate_stand_root,prepare_private_runtime',
            'from unified_system.gateway_target_adapter import DisposableTargetStand,TargetRejected',
            'root=Path(sys.argv[2]).resolve();prepare_private_runtime(root)',
            'kw=dict(terminan_source_root=sys.argv[3],math_source_root=sys.argv[4],git_executable=sys.argv[5],git_sha256=sys.argv[6],runtime_sha256=sys.argv[7])',
            'try:DisposableTargetStand(str(root/"direct-state"),**kw)',
            'except TargetRejected:pass',
            'else:raise SystemExit("MISSING_STATE_ACCEPTED")',
            'state=allocate_stand_root(root);stand=DisposableTargetStand(str(state),**kw)',
            'try:assert stand.invocations==0 and (state/"canonical-target.v2.sqlite").is_file()',
            'finally:stand.close()',
            'try:allocate_stand_root(root)',
            'except FileExistsError:print("ALLOCATE_CONTRACT_OK")',
            'else:raise SystemExit("REALLOCATED")'])
        with tempfile.TemporaryDirectory(prefix='pure-stand-root-') as tmp:
            base=Path(tmp).resolve();root=base/'run';root.mkdir(mode=0o700)
            terminan=base/'terminan';math=base/'math';terminan.mkdir();math.mkdir()
            result=subprocess.run([str(python),'-I','-S','-B','-c',code,str(REPO),str(root),str(terminan),str(math),str(git),sha(git),sha(python)],capture_output=True,timeout=60)
            self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace')[-2000:])
            self.assertIn(b'ALLOCATE_CONTRACT_OK',result.stdout)

    def test_audit_contract_matches_actual_source_fence_git_command(self):
        # No Popen monkeypatch: the adapter's SourceFence launches the pinned
        # absolute Git itself; the bootstrap audit must admit exactly that shape.
        from tools.physical_dev.bootstrap import validate_child_audit
        from integration.source_guard import SourceFence,SourceQualificationError
        _,git=real_tools();seen=[]
        def capture(command,**options):
            seen.append(list(command));raise OSError('inert capture, no child')
        fence=SourceFence(REPO,git_executable=str(git),git_sha256=sha(git))
        with patch('integration.source_guard.subprocess.Popen',side_effect=capture),self.assertRaises(SourceQualificationError):fence.git('rev-parse','HEAD')
        self.assertEqual(len(seen),1);command=seen[0]
        self.assertEqual(command[:2],[str(git),'--no-replace-objects'])
        self.assertIsNone(validate_child_audit(command[0],command,git,'posix'))
        self.assertIsNone(validate_child_audit(None,subprocess.list2cmdline(command),git,'nt',selected=command))
        with self.assertRaises(RuntimeError):validate_child_audit('git',['git',*command[1:]],git,'posix')

    def test_bootstrap_refuses_wrong_git_or_runtime_pin(self):
        from tools.physical_dev.bootstrap import verify_tool_pins
        python,git=real_tools();good_git=sha(git);good_python=sha(python)
        self.assertIsNone(verify_tool_pins(git,good_git,good_python,executable=python))
        for git_pin,runtime_pin,code in [('0'*64,good_python,'GIT_PIN_MISMATCH'),(good_git,'0'*64,'RUNTIME_PIN_MISMATCH'),(good_python,good_git,'GIT_PIN_MISMATCH'),('G'*64,good_python,'BOOTSTRAP_ARGUMENTS')]:
            with self.subTest(code=code):
                with self.assertRaises(RuntimeError) as raised:verify_tool_pins(git,git_pin,runtime_pin,executable=python)
                self.assertEqual(str(raised.exception),code)
        # Actual bootstrap process: after GO, a wrong caller pin stops before any
        # stand/cache/source work and leaves the own state directory empty.
        for git_pin,runtime_pin,code in [('0'*64,good_python,b'GIT_PIN_MISMATCH'),(good_git,'0'*64,b'RUNTIME_PIN_MISMATCH')]:
            with self.subTest(process=code),tempfile.TemporaryDirectory(prefix='pure-pin-') as tmp:
                base=Path(tmp).resolve();package=base/'package';state=base/'state';package.mkdir();state.mkdir()
                nonce='b'*32
                result=subprocess.run([str(python),'-I','-S','-B',str(BOOTSTRAP),nonce,str(package),str(state),str(git),git_pin,runtime_pin,'SYNTHETIC_DIRECT_ONLY'],
                    input=('GO '+nonce+'\n').encode(),capture_output=True,timeout=60,cwd=str(base))
                self.assertEqual(result.returncode,71)
                self.assertIn(b'SYNTHETIC_BOOTSTRAP_FAILED:RuntimeError:'+code,result.stderr)
                self.assertNotIn(b'DIRECT_TARGET_PASS',result.stdout)
                self.assertEqual(list(state.iterdir()),[])

    def test_bootstrap_requires_both_caller_pins_in_fixed_argv(self):
        python,git=real_tools()
        with tempfile.TemporaryDirectory(prefix='pure-argv-') as tmp:
            base=Path(tmp).resolve()
            # Old 6-element argv (no pins) is refused before the ready frame.
            result=subprocess.run([str(python),'-I','-S','-B',str(BOOTSTRAP),'b'*32,str(base),str(base),str(git),'SYNTHETIC_DIRECT_ONLY'],capture_output=True,timeout=60)
            self.assertEqual(result.returncode,71);self.assertEqual(result.stdout,b'')
            self.assertIn(b'BOOTSTRAP_ARGUMENTS',result.stderr)

    def test_source_roster_has_no_retired_donor_names(self):
        from tools.physical_dev import bootstrap,ls5_smoke
        self.assertEqual(bootstrap.SOURCES,('runtime-unified','terminan','math'))
        self.assertEqual(ls5_smoke.SOURCE_ROSTER,('runtime-unified','math','terminan','harness'))
        retired=('strattester','meta_analyse','metaanalyse','meta-analyse')
        own=Path(__file__).resolve()
        for path in sorted([*(REPO/'tools/physical_dev').glob('*.py'),*(REPO/'tests/physical_dev').glob('*.py')]):
            if path.resolve()==own:continue
            text=path.read_text(encoding='utf-8').lower()
            for name in retired:
                with self.subTest(path=path.name,name=name):self.assertNotIn(name,text)

    def test_own_sqlite_readonly_uri_preserves_exact_state_boundary(self):
        from tools.physical_dev.bootstrap import validate_state_path
        with tempfile.TemporaryDirectory(prefix='pure-smoke-state-') as tmp:
            root=Path(tmp).resolve();db=root/'own.sqlite'
            self.assertIsNone(validate_state_path(db,root))
            self.assertIsNone(validate_state_path(db.as_uri()+'?mode=ro',root))
            for bad in [(root.parent/'foreign.sqlite'),db.as_uri()+'?mode=rw',db.as_uri()+'?mode=ro&cache=shared','file://foreign/own.sqlite?mode=ro',root/'../escape.sqlite']:
                with self.subTest(path=str(bad)),self.assertRaises(RuntimeError):validate_state_path(bad,root)

if __name__=='__main__':unittest.main()
