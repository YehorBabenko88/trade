import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import json
import psycopg

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from unified_system.standby_failover import LocalStandby,monitor_local
pg=Path('C:/Program Files/PostgreSQL/18/bin')
def command(*args):
    # File handles, rather than captured pipes, avoid Windows grandchildren
    # retaining a pipe after pg_ctl itself exits.
    with tempfile.TemporaryFile(mode='w+',encoding='utf-8') as output:
        result=subprocess.run([str(x) for x in args],stdout=output,stderr=subprocess.STDOUT,timeout=60)
        output.seek(0);details=output.read()
    if result.returncode:raise RuntimeError(details[-1200:])
    return result
with tempfile.TemporaryDirectory(prefix='unified-ha-lab-') as name:
    root=Path(name);(root/'.disposable-ha-lab').touch()
    a=root/'a';b=root/'b';w=root/'w'
    try:
        for path,port in ((a,55331),(w,55333)):
            command(pg/'initdb.exe','-D',path,'-U','ha_lab','--auth=trust','--encoding=UTF8','--locale=C')
            command(pg/'pg_ctl.exe','-D',path,'-l',root/f'{port}.log','-o',f'-h 127.0.0.1 -p {port}','-w','start')
        primary='postgresql://ha_lab@127.0.0.1:55331/postgres'
        standby='postgresql://ha_lab@127.0.0.1:55332/postgres'
        witness='postgresql://ha_lab@127.0.0.1:55333/postgres'
        with psycopg.connect(primary,autocommit=True) as c:
            c.execute('CREATE TABLE ha_payload(id int PRIMARY KEY,value text)')
            c.execute("INSERT INTO ha_payload VALUES(1,'survives_failover')")
        command(pg/'pg_basebackup.exe','-h','127.0.0.1','-p','55331','-U','ha_lab','-D',b,'-R','-X','stream')
        command(pg/'pg_ctl.exe','-D',b,'-l',root/'55332.log','-o','-h 127.0.0.1 -p 55332','-w','start')
        with psycopg.connect(standby,autocommit=True) as c:
            assert c.execute('SELECT pg_is_in_recovery()').fetchone()[0] is True
            assert c.execute('SELECT value FROM ha_payload').fetchone()[0]=='survives_failover'
        with psycopg.connect(primary,autocommit=True) as c:c.execute("INSERT INTO ha_payload VALUES(2,'streamed_after_basebackup')")
        deadline=time.monotonic()+15
        while True:
            with psycopg.connect(standby,autocommit=True) as c:replicated=c.execute('SELECT count(*) FROM ha_payload').fetchone()[0]==2
            if replicated:break
            if time.monotonic()>deadline:raise RuntimeError('streaming replication did not catch up')
            time.sleep(.1)
        command(pg/'pg_ctl.exe','-D',a,'-m','immediate','-w','stop')
        def probe():
            with psycopg.connect(primary,connect_timeout=1) as c:return c.execute('SELECT 1').fetchone()[0]==1
        receipt=monitor_local(LocalStandby(root,a,pg/'pg_ctl.exe',standby,witness),probe,failed_checks=2,interval=.1)
        with psycopg.connect(standby,autocommit=True) as c:
            c.execute("INSERT INTO ha_payload VALUES(3,'accepts_new_writes')")
            assert c.execute('SELECT count(*) FROM ha_payload').fetchone()[0]==3
        print(json.dumps({**receipt,'replication':'PASS','crash_failover':'PASS','post_failover_write':'PASS','topology':'three local PostgreSQL instances; not independent computers'}))
    finally:
        for path in (a,b,w):
            if path.exists():subprocess.run([str(pg/'pg_ctl.exe'),'-D',str(path),'-m','immediate','-w','stop'],capture_output=True,timeout=30)
