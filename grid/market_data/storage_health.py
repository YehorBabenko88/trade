"""SQLite storage health for market-data stores.

Ported from donor strattester marketdata/integrity.py + marketdata/storage_health.py:
read-only PRAGMA quick_check, free-space + write probe, quarantine of a corrupt
database (never overwrite) with WAL/SHM sidecars, footprint and a bounded-headroom
PASSIVE WAL checkpoint (never VACUUM).
"""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
import shutil,sqlite3,time

@dataclass(frozen=True)
class IntegrityResult:
    ok: bool
    message: str

def quick_check(path: Path) -> IntegrityResult:
    path=Path(path)
    if not path.is_file():
        return IntegrityResult(False,'missing')
    try:
        con=sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True)
        try:
            msg=str(con.execute('PRAGMA quick_check').fetchone()[0])
        finally:
            con.close()
        return IntegrityResult(msg.lower()=='ok',msg)
    except sqlite3.Error as exc:
        return IntegrityResult(False,str(exc))

@dataclass(frozen=True)
class StorageHealth:
    ok:bool
    writable:bool
    free_bytes:int
    integrity_ok:bool
    message:str=''

def storage_health(path:Path,min_free_bytes:int=2*1024**3)->StorageHealth:
    path=Path(path)
    base=path if path.is_dir() else path.parent
    try:
        free=shutil.disk_usage(base).free
    except OSError as exc:
        return StorageHealth(False,False,0,False,str(exc))
    if free<min_free_bytes:
        return StorageHealth(False,False,free,True,'insufficient disk space')
    if path.is_file():
        integrity=quick_check(path)
        if not integrity.ok:
            return StorageHealth(False,False,free,False,integrity.message)
    probe=base/f'.grid-write-probe-{time.time_ns()}'
    try:
        with open(probe,'wb') as fh:
            fh.write(b'ok'); fh.flush()
        probe.unlink(missing_ok=True)
    except OSError as exc:
        probe.unlink(missing_ok=True)
        return StorageHealth(False,False,free,True,str(exc))
    return StorageHealth(True,True,free,True,'')

def quarantine_database(path:Path,quarantine_dir:Path)->Path:
    path=Path(path); quarantine_dir=Path(quarantine_dir)
    if not path.is_file(): raise FileNotFoundError(path)
    check=quick_check(path)
    if check.ok: raise ValueError('refusing to quarantine a healthy database')
    quarantine_dir.mkdir(parents=True,exist_ok=True)
    stamp=int(time.time())
    target=quarantine_dir/f'{path.name}.corrupt-{stamp}'
    path.replace(target)
    for suffix in ('-wal','-shm'):
        side=Path(str(path)+suffix)
        if side.exists():
            side.replace(Path(str(target)+suffix))
    return target


def sqlite_footprint(path:Path)->int:
    path=Path(path)
    return sum(p.stat().st_size for p in (path,Path(str(path)+'-wal'),Path(str(path)+'-shm')) if p.exists())

def safe_checkpoint(connection,*,free_bytes:int,db_footprint:int,minimum_headroom:int=256*1024**2):
    """Checkpoint only with bounded disk headroom; never VACUUM automatically."""
    free_bytes=int(free_bytes);db_footprint=max(0,int(db_footprint));minimum_headroom=max(0,int(minimum_headroom))
    required=max(minimum_headroom,min(db_footprint,2*1024**3))
    if free_bytes<required:
        return False,'insufficient headroom for safe WAL checkpoint'
    row=connection.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
    return True,row
