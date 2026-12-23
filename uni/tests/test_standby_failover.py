from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from unified_system.standby_failover import LocalStandby,promote_local

class StandbyTests(unittest.TestCase):
    def test_witness_denial_never_stops_or_promotes(self):
        class Witness:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def execute(self,*args):return self
            def fetchone(self):return (False,)
        with tempfile.TemporaryDirectory(prefix='unified-ha-lab-') as name:
            root=Path(name);(root/'.disposable-ha-lab').touch();data=root/'a';data.mkdir();ctl=root/'pg_ctl.exe';ctl.touch()
            with patch('unified_system.standby_failover.subprocess.run') as run:
                with self.assertRaisesRegex(RuntimeError,'witness'):
                    promote_local(LocalStandby(root,data,ctl,'standby','witness'),connect=lambda *a,**k:Witness())
                run.assert_not_called()

    def test_unconfirmed_fence_never_connects_to_promotion_target(self):
        class Witness:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def execute(self,*args):return self
            def fetchone(self):return (True,)
        calls=[]
        def connect(dsn,**kwargs):calls.append(dsn);return Witness()
        with tempfile.TemporaryDirectory(prefix='unified-ha-lab-') as name:
            root=Path(name);(root/'.disposable-ha-lab').touch();data=root/'a';data.mkdir();ctl=root/'pg_ctl.exe';ctl.touch()
            with patch('unified_system.standby_failover.subprocess.run',return_value=SimpleNamespace(returncode=0)):
                with self.assertRaisesRegex(RuntimeError,'shutdown unconfirmed'):
                    promote_local(LocalStandby(root,data,ctl,'standby','witness'),connect=connect)
            self.assertEqual(calls,['witness'])
