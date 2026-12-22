"""Ported from donor strattester tests/marketdata/test_storage_health.py and test_audit.py."""
from pathlib import Path
import sqlite3
from market_data.storage_health import quick_check,storage_health,quarantine_database,sqlite_footprint,safe_checkpoint
from market_data.history_audit import HistoryClass,classify_history


def _db(path):
    con=sqlite3.connect(path);con.execute('CREATE TABLE candles(ts INTEGER PRIMARY KEY, close REAL)')
    con.execute('INSERT INTO candles VALUES(0,1.0)');con.commit();con.close()


def test_storage_health_accepts_writable_database(tmp_path):
    path=tmp_path/'m.db';_db(path)
    h=storage_health(path,min_free_bytes=1)
    assert h.ok and h.writable and h.integrity_ok
    assert not list(tmp_path.glob('.grid-write-probe-*'))


def test_storage_health_blocks_when_free_space_threshold_is_impossible(tmp_path):
    h=storage_health(tmp_path,min_free_bytes=10**30)
    assert not h.ok and not h.writable and 'disk space' in h.message


def test_quick_check_missing_and_healthy(tmp_path):
    assert quick_check(tmp_path/'none.db').message=='missing'
    path=tmp_path/'ok.db';_db(path);assert quick_check(path).ok


def test_corrupt_database_is_quarantined_not_overwritten(tmp_path):
    path=tmp_path/'m.db';path.write_bytes(b'not a sqlite database')
    Path(str(path)+'-wal').write_bytes(b'w')
    h=storage_health(path,min_free_bytes=1)
    assert not h.ok and not h.integrity_ok
    target=quarantine_database(path,tmp_path/'quarantine')
    assert not path.exists() and target.read_bytes()==b'not a sqlite database'
    assert Path(str(target)+'-wal').read_bytes()==b'w'


def test_healthy_database_is_never_quarantined(tmp_path):
    path=tmp_path/'m.db';_db(path)
    try:
        quarantine_database(path,tmp_path/'q');assert False
    except ValueError:pass
    assert path.exists()


def test_sqlite_footprint_counts_wal_sidecars(tmp_path):
    p=tmp_path/'x.db';p.write_bytes(b'123');Path(str(p)+'-wal').write_bytes(b'45')
    assert sqlite_footprint(p)==5


def test_safe_checkpoint_refuses_low_headroom_without_touching_db():
    class C:
        def execute(self,*a):raise AssertionError('checkpoint must not run')
    ok,msg=safe_checkpoint(C(),free_bytes=10,db_footprint=100,minimum_headroom=50)
    assert not ok and 'headroom' in msg


def test_safe_checkpoint_runs_passive_with_headroom():
    class C:
        def __init__(self):self.sql=None
        def execute(self,sql):self.sql=sql;return self
        def fetchone(self):return (0,0,0)
    c=C();ok,row=safe_checkpoint(c,free_bytes=1000,db_footprint=100,minimum_headroom=50)
    assert ok and row==(0,0,0) and c.sql=='PRAGMA wal_checkpoint(PASSIVE)'


def test_complete_active_history():
    assert classify_history(required_start=100,required_end=300,available_start=100,available_end=300,delisted=False,recoverable=True) is HistoryClass.COMPLETE_HISTORY


def test_unrecoverable_delisted_gap_is_partial():
    assert classify_history(required_start=100,required_end=300,available_start=150,available_end=250,delisted=True,recoverable=False) is HistoryClass.PARTIAL_HISTORY


def test_missing_mandatory_dataset_is_insufficient():
    assert classify_history(required_start=100,required_end=300,available_start=None,available_end=None,delisted=False,recoverable=True) is HistoryClass.INSUFFICIENT_HISTORY


def test_history_before_listing_is_not_complete():
    assert classify_history(required_start=100,required_end=300,available_start=200,available_end=300,delisted=False,recoverable=True,listed_at=200) is HistoryClass.INSUFFICIENT_HISTORY


def test_active_gap_is_insufficient_not_partial():
    assert classify_history(required_start=100,required_end=300,available_start=150,available_end=250,delisted=False,recoverable=False) is HistoryClass.INSUFFICIENT_HISTORY
