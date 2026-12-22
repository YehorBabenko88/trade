"""Inactive market_data gateway cutover regression; no collector or DB."""
import json
from market_data.provenance import producer, minute_record, canonical, digest
from market_data.provenance_gateway import read_snapshot
import pytest


def make(start, source):
    row=dict(symbol='BTCUSDT',start_ms=start,source_event_start_ms=start+1,
             source_event_end_ms=start+59999,source_provenance=source,
             open=1,high=2,low=1,close=2,buy_volume=1,sell_volume=0,delta=1,
             trade_count=1,poc_price=2,quality_status='GOOD',quality_reasons=[],
             levels=[dict(price=2,buy_volume=1,sell_volume=0,delta=1,volume=1,buy_count=1,sell_count=0)])
    result=minute_record(row,start+60000,'fixture')
    assert result['status']=='PARTIAL'
    assert result['coverage']['exchange_completeness_attested'] is False
    return json.loads(canonical(result))


def read(rows, before):
    seen=[]
    def reader(*args):
        seen.append(args)
        return rows
    result=read_snapshot({'status':'UNAVAILABLE','rows':[]},'BTCUSDT',2,before,reader)
    assert seen==[('BTCUSDT',2,before)]
    return result


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setenv('MARKET_DATA_PROVENANCE_READ','1')
    return producer('fixture','a'*40,'wss://stream.bybit.com/v5/public/linear')


@pytest.mark.parametrize('bad_start',[60000,120000])
def test_stage_mixed_cut_refused(source,bad_start):
    rows=[make(bad_start,source),make(0,source)]
    original=canonical(rows)
    out=read(rows,60000)
    assert out['status']=='UNAVAILABLE'
    assert out['rows']==[]
    assert canonical(rows)==original


def test_stage_negative_time_resealed_fixture_refused(source):
    row=make(0,source)
    row.update(start_ms=-60000,end_ms=-1,source_event_start_ms=-59999,source_event_end_ms=-1,ingestion_ms=0)
    row['dataset_fingerprint']=digest({k:v for k,v in row.items() if k!='dataset_fingerprint'})
    out=read([row],60000)
    assert out['status']=='UNAVAILABLE'
    assert out['rows']==[]


def test_stage_valid_descending_page_bytes_unchanged(source):
    rows=[make(60000,source),make(0,source)]
    out=read(rows,120000)
    assert out['status']=='STALE'
    assert out['rows']==rows
    assert out['dataset_fingerprint']==digest(rows)
    assert canonical(out['rows'])==canonical(rows)
    assert out['next_before_ms']==0
    assert out['execution_authority'] is False


def test_stage_empty_is_not_coverage(source):
    out=read([],60000)
    assert out=={'status':'UNAVAILABLE','rows':[]}


def test_stage_v2_not_reinterpreted_as_legacy(source):
    row=make(0,source)
    row['api_version']={'major':2,'minor':0}
    row['dataset_fingerprint']=digest({k:v for k,v in row.items() if k!='dataset_fingerprint'})
    out=read([row],60000)
    assert out['status']=='UNAVAILABLE'
    assert out['rows']==[]


def test_stage_disabled_does_not_call_reader(monkeypatch):
    monkeypatch.delenv('MARKET_DATA_PROVENANCE_READ',raising=False)
    def reader(*args):
        raise AssertionError('inactive route called reader')
    original={'status':'UNAVAILABLE','rows':[]}
    assert read_snapshot(original,'BTCUSDT',2,60000,reader) is original
