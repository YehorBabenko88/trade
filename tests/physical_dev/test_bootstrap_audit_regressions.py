"""Inert audit validation only: no process, physical host, or command launch."""
import os
import subprocess
import unittest
from tools.physical_dev.bootstrap import validate_child_audit

class SourceOnlyAuditRegressions(unittest.TestCase):
    def test_arbitrary_pinned_git_commands_are_denied(self):
        git='C:/private tooling/git.exe'
        for tail in (['-c','alias.x=!inert-never-executed','x'], ['clean','-fd'], ['clone','https://invalid.invalid/repo'], ['--exec-path=C:/foreign','status']):
            selected=[git,'--no-replace-objects',*tail]
            for platform, executable, argv in [('posix',git,selected),('nt',None,subprocess.list2cmdline(selected))]:
                with self.subTest(tail=tail,platform=platform),self.assertRaises(RuntimeError):
                    validate_child_audit(executable,argv,git,platform)

    def test_complete_source_prefix_cannot_add_alias_or_foreign_root(self):
        from tools.physical_dev.bootstrap import validate_source_command
        git='C:/private tooling/git.exe'; root='C:/source/terminan'
        prefix=[git,'--no-replace-objects','-c','core.fsmonitor=false','-c','core.hooksPath='+os.devnull,'-C',root]
        for tail in (['-c','alias.x=!inert-never-executed','x'], ['clean','-fd'], ['fetch','origin']):
            selected=prefix+tail
            for platform, executable, raw in [('nt',None,subprocess.list2cmdline(selected)),('posix',git,selected)]:
                with self.subTest(tail=tail,platform=platform),self.assertRaises(RuntimeError):
                    validate_child_audit(executable,raw,git,platform,selected=selected,roots={root})
        with self.assertRaises(RuntimeError):
            validate_source_command(prefix+['rev-parse','HEAD'],git,{'C:/source/math'})

    def test_only_exact_selected_windows_vector_is_admitted(self):
        git='C:/private tooling/git.exe';root='C:/source/terminan'
        selected=[git,'--no-replace-objects','-c','core.fsmonitor=false','-c','core.hooksPath='+os.devnull,'-C',root,'rev-parse','HEAD']
        raw=subprocess.list2cmdline(selected)
        self.assertIsNone(validate_child_audit(None,raw,git,'nt',selected=selected,roots={root}))
        for actual in (raw+' --help', raw.replace('HEAD','HEAD~1')):
            with self.assertRaises(RuntimeError):
                validate_child_audit(None,actual,git,'nt',selected=selected,roots={root})
        with self.assertRaises(RuntimeError):
            validate_child_audit(None,raw,git,'nt',roots={root})
