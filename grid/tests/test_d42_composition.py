import json
from grid.provenance import producer, minute_record, canonical, digest
from grid.provenance_gateway import read_snapshot


def make(start, source):
    row=dict(symbol='BTCUSDT',start_ms=start,source_event_start_ms=start+1,
             source_event_end_ms=start+59999,source_provenance=source,
             open=1,high=2,low=1,close=2,buy_volume=1,sell_volume=0,delta=1,
             trade_count=1,poc_price=2,quality_status='GOOD',quality_reasons=[],
             levels=[dict(price=2,buy_volume=1,sell_volume=0,delta=1,volume=1,buy_count=1,sell_count=0)])
    result=minute_record(row,start+60000,'fixture')
    assert result['status']=='PARTIAL'
    assert result['source_identity_verified'] is True
    assert result['coverage']['exchange_completeness_attested'] is False
    return json.loads(canonical(result))


def test_actual_producer_rejects_mixed_cut_atomically(monkeypatch):
    monkeypatch.setenv('TERMINAN_GRID_PROVENANCE_READ','1')
    source=producer('fixture','a'*40,'wss://stream.bybit.com/v5/public/linear')
    rows=[make(60000,source),make(0,source)]
    result=read_snapshot({'status':'UNAVAILABLE','rows':[]},'BTCUSDT',2,60000,lambda *_:rows)
    assert result['status']=='UNAVAILABLE'
    assert result['rows']==[]


def test_actual_producer_descending_page_roundtrip(monkeypatch):
    monkeypatch.setenv('TERMINAN_GRID_PROVENANCE_READ','1')
    source=producer('fixture','a'*40,'wss://stream.bybit.com/v5/public/linear')
    rows=[make(60000,source),make(0,source)]
    result=read_snapshot({'status':'UNAVAILABLE','rows':[]},'BTCUSDT',2,120000,lambda *_:rows)
    assert result['status']=='STALE'
    assert result['rows']==rows
    assert result['dataset_fingerprint']==digest(rows)
    assert result['next_before_ms']==0
    assert result['execution_authority'] is False
    assert canonical(result['rows'])==canonical(rows)


def test_v2_explicitly_not_accepted_as_legacy(monkeypatch):
    monkeypatch.setenv('TERMINAN_GRID_PROVENANCE_READ','1')
    source=producer('fixture','a'*40,'wss://stream.bybit.com/v5/public/linear')
    row=make(0,source)
    row['api_version']={'major':2,'minor':0}
    row['dataset_fingerprint']=digest({k:v for k,v in row.items() if k!='dataset_fingerprint'})
    result=read_snapshot({'status':'UNAVAILABLE','rows':[]},'BTCUSDT',2,60000,lambda *_:[row])
    assert result['status']=='UNAVAILABLE'
    assert result['rows']==[]
