"""Local disposable PostgreSQL failover adapter, never a physical-host grant.

The independent witness serializes promotion. Old primary shutdown is verified
before promotion; an unreachable/unfenced primary cannot be promoted around.
Remote production fencing and service installation remain external prerequisites.
"""
from dataclasses import dataclass
from pathlib import Path
import json
import subprocess
import time
import tempfile


@dataclass(frozen=True)
class LocalStandby:
    root: Path
    primary_data: Path
    pg_ctl: Path
    standby_dsn: str
    witness_dsn: str

    def check(self):
        root=self.root.resolve(strict=True)
        if not root.name.startswith('unified-ha-lab-') or Path(tempfile.gettempdir()).resolve() not in root.parents:
            raise ValueError('only disposable temporary HA roots are supported')
        if not (root/'.disposable-ha-lab').is_file():raise ValueError('disposable lab marker required')
        target=self.primary_data.resolve(strict=True)
        if root not in target.parents or target==root:raise ValueError('primary outside disposable lab')
        for path in (self.root,self.primary_data,self.pg_ctl):
            if path.is_symlink() or getattr(path,'is_junction',lambda:False)():raise ValueError('linked HA path')
        if not self.pg_ctl.is_file() or self.pg_ctl.name.lower() not in ('pg_ctl','pg_ctl.exe'):raise ValueError('pg_ctl required')


def promote_local(pair:LocalStandby,connect=None):
    """Promote only after a live witness lock and verified local primary stop.

    A failed witness, failed fence or unknown status blocks promotion. This
    adapter intentionally provides no remote host or force-delete operation.
    """
    pair.check()
    if connect is None:
        import psycopg
        connect=psycopg.connect
    with connect(pair.witness_dsn,connect_timeout=5,autocommit=True) as witness:
        locked=witness.execute('SELECT pg_try_advisory_lock(792315608)').fetchone()[0]
        if locked is not True:raise RuntimeError('another failover owns the witness')
        try:
            subprocess.run([str(pair.pg_ctl),'-D',str(pair.primary_data),'-m','fast','-w','-t','30','stop'],
                           capture_output=True,timeout=40)
            status=subprocess.run([str(pair.pg_ctl),'-D',str(pair.primary_data),'status'],capture_output=True,timeout=10)
            if status.returncode!=3:raise RuntimeError('primary shutdown unconfirmed; promotion blocked')
            # Confirm the witness session still exists after fencing.
            witness.execute('SELECT 1').fetchone()
            with connect(pair.standby_dsn,connect_timeout=5,autocommit=True) as standby:
                recovering=standby.execute('SELECT pg_is_in_recovery()').fetchone()[0]
                if recovering is not True:raise RuntimeError('target is not a standby')
                promoted=standby.execute('SELECT pg_promote(true,30)').fetchone()[0]
                if promoted is not True or standby.execute('SELECT pg_is_in_recovery()').fetchone()[0] is not False:
                    raise RuntimeError('promotion unconfirmed')
            return {'schema':'unified.local-standby-promotion.v1','old_primary_fenced':True,
                    'standby_promoted':True,'recorded_at':time.time(),'production_qualified':False}
        finally:
            witness.execute('SELECT pg_advisory_unlock(792315608)')


def monitor_local(pair,primary_probe,*,failed_checks=3,interval=2,stop=None):
    """Automatic local-standby failover after consecutive failed probes."""
    if type(failed_checks) is not int or failed_checks<1 or interval<.1:raise ValueError('invalid monitor bounds')
    failures=0
    while stop is None or not stop.is_set():
        try:healthy=primary_probe() is True
        except Exception:healthy=False
        failures=0 if healthy else failures+1
        if failures>=failed_checks:return promote_local(pair)
        if stop is not None:stop.wait(interval)
        else:time.sleep(interval)
    return None
