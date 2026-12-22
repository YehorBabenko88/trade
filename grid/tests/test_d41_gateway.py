import pytest
from grid.provenance import digest
from grid.provenance_gateway import read_snapshot


def record(start):
    row=dict(api_version={'major':1,'minor':1},producer='bybit-cluster-grid',symbol='BTCUSDT',source={'epoch':'00000000-0000-4000-8000-000000000001','identity':'fixture','source_revision':'a'*40},start_ms=start,end_ms=start+59999,source_event_start_ms=start,source_event_end_ms=start+59999,ingestion_ms=start+60000,status='PARTIAL')
    row['dataset_fingerprint']=digest(row)
    return row

@pytest.mark.parametrize('start,before',[(60000,60000),(120000,60000),(-60000,60000)])
def test_out_of_window_refuses(monkeypatch,start,before):
    monkeypatch.setenv('TERMINAN_GRID_PROVENANCE_READ','1')
    result=read_snapshot({'status':'UNAVAILABLE','rows':[]},'BTCUSDT',10,before,lambda *_:[record(start)])
    assert result['status']=='UNAVAILABLE'
    assert result['rows']==[]


def test_valid_previous_minute(monkeypatch):
    monkeypatch.setenv('TERMINAN_GRID_PROVENANCE_READ','1')
    row=record(0)
    result=read_snapshot({'status':'UNAVAILABLE','rows':[]},'BTCUSDT',10,60000,lambda *_:[row])
    assert result['status']=='STALE'
    assert result['rows']==[row]
    assert result['next_before_ms']==0
    assert result['dataset_fingerprint']==digest([row])
