"""Full exact archive importer/audit/codec/Math/physical WAL, inert store only."""
import asyncio,csv,gzip,hashlib
from decimal import Decimal as D
import pytest
from market_data.archive_import import ArchiveImporter,parse_archive_events,import_identity,batch_observation
from market_data.bybit_archive_audit import audit_trade_gzip
from market_data.public_trades import digest_json,decode_execution_record
from market_data.raw_capture import decode_observation
from market_data.segment_wal import SegmentWAL


def archive(tmp_path,rows):
    path=tmp_path/'trades.csv.gz'
    with gzip.open(path,'wt',encoding='utf-8',newline='') as f:
        w=csv.writer(f);w.writerow(['symbol','trdMatchID','timestamp','price','size','side'])
        for ident,ts in rows:w.writerow(['BTCUSDT',ident,ts,'100.000000000000000001','1.000000000000000001','Buy'])
    raw=path.read_bytes()
    return path,hashlib.sha256(raw).hexdigest(),len(raw)


class Store:
    def __init__(self):self.checkpoints=[];self.calls=[]
    async def archive_checkpoint(self,identity):self.checkpoints.append(identity);return None
    async def store_archive_batch(self,*,observation_bytes,events):
        a=decode_observation(observation_bytes)['archive']
        self.calls.append((a,events))
        return dict(import_id=a['import_id'],committed_source_rows=int(a['end_row']),
            observation_sha256=hashlib.sha256(observation_bytes).hexdigest(),committed=True,
            source_authenticity='UNKNOWN',point_in_time_availability='UNKNOWN',native_authority_verified=False)


def bytes_at(root):return {p.name:p.read_bytes() for p in root.iterdir() if p.is_file()}


def test_placed_precision_guard_refuses_late_bad_row_before_wal(tmp_path):
    path,sha,size=archive(tmp_path,[('a','1700000000.000123'),('b','1700000000.0001241')])
    assert audit_trade_gzip(path).valid and not audit_trade_gzip(path).complete
    store=Store();wal=SegmentWAL(tmp_path/'wal',max_bytes=65536)
    before=bytes_at(wal.root);raw=path.read_bytes()
    owner=ArchiveImporter(tmp_path,store,wal,source_revision='a'*40)
    with pytest.raises(ValueError,match='ARCHIVE_TIMESTAMP_NOT_EXACT_US'):
        asyncio.run(owner.ingest(path.name,sha,size,'BTCUSDT',batch_size=1))
    assert not store.checkpoints and not store.calls
    assert bytes_at(wal.root)==before and path.read_bytes()==raw and owner.failed


def test_old_valid_prefix_of_nonrepresentable_source_remains_pending(tmp_path):
    path,sha,size=archive(tmp_path,[('a','1700000000.000123'),('b','1700000000.0001241')])
    assert audit_trade_gzip(path).valid
    events=[next(parse_archive_events(path,'BTCUSDT'))]
    identity=import_identity(sha,'BTCUSDT')
    a=dict(import_id=identity,blob_sha256=sha,blob_bytes=str(size),locator=path.name,format='BYBIT_CSV_GZIP',rows='2',start_row='0',end_row='1',events_sha256=digest_json(events),source_authenticity='UNKNOWN',point_in_time_availability='UNKNOWN')
    raw=batch_observation(a,'BTCUSDT','a'*40,None)
    payload=dict(schema='market_data.archive-wal.v1',observation=decode_observation(raw),events=events)
    wal=SegmentWAL(tmp_path/'wal',max_bytes=65536);rid=asyncio.run(wal.append(payload))
    before=bytes_at(wal.root);source=path.read_bytes();store=Store()
    owner=ArchiveImporter(tmp_path,store,SegmentWAL(wal.root,max_bytes=65536),source_revision='a'*40)
    with pytest.raises(ValueError,match='ARCHIVE_TIMESTAMP_NOT_EXACT_US'):
        asyncio.run(owner.recover())
    assert not store.calls and not store.checkpoints and owner.failed
    assert bytes_at(wal.root)==before and path.read_bytes()==source
    assert SegmentWAL(wal.root,max_bytes=65536).recover()==[(rid,payload)]


def test_exact_cut_and_local_receipt_are_not_source_coverage(tmp_path):
    path,sha,size=archive(tmp_path,[('a','1700000039.999999000'),('b','1700000040.000000')])
    store=Store();wal=SegmentWAL(tmp_path/'wal',max_bytes=65536)
    owner=ArchiveImporter(tmp_path,store,wal,source_revision='a'*40)
    receipt=asyncio.run(owner.ingest(path.name,sha,size,'BTCUSDT',batch_size=1))
    values=[decode_execution_record(e) for _,batch in store.calls for e in batch]
    assert [v.ts_us for v in values]==[1700000039999999,1700000040000000]
    assert len({v.ts_us//60000000 for v in values})==2
    assert all(v.price==D('100.000000000000000001') and v.qty==D('1.000000000000000001') for v in values)
    assert not SegmentWAL(wal.root,max_bytes=65536).recover()
    assert receipt['coverage']=='UNKNOWN' and receipt['source_authenticity']=='UNKNOWN' and not receipt['execution_authority']


def test_stable_id_conflict_spans_minute_not_transport(tmp_path):
    path,_,_=archive(tmp_path,[('same','1700000039.999999'),('same','1700000040.000000')])
    a,b=list(parse_archive_events(path,'BTCUSDT'))
    assert a['delivery_key']==b['delivery_key'] and a['content_sha256']!=b['content_sha256']
    assert int(a['timestamp_us'])//60000000 != int(b['timestamp_us'])//60000000
    # Codec distinction only; real transaction conflict/rollback is separate.

@pytest.mark.parametrize('rows',[[],[('b','1700000000.1'),('a','1700000000.0')]],ids=['empty','descending'])
def test_invalid_or_empty_archive_never_claims_coverage(tmp_path,rows):
    path,sha,size=archive(tmp_path,rows)
    assert not audit_trade_gzip(path).valid
    store=Store();wal=SegmentWAL(tmp_path/'wal',max_bytes=65536)
    owner=ArchiveImporter(tmp_path,store,wal,source_revision='a'*40)
    with pytest.raises(ValueError,match='archive content audit refused'):
        asyncio.run(owner.ingest(path.name,sha,size,'BTCUSDT',batch_size=1))
    assert not store.checkpoints and not store.calls and not wal.recover()
