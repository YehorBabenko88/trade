"""Capture writer metadata-link qualification with a modeled SQL transaction."""
import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest
from market_data.capture_store import CaptureStore

C1 = '00000000-0000-4000-8000-000000000001'
C2 = '00000000-0000-4000-8000-000000000002'
MISSING = 'f' * 64


def record(index, *, connection=C1, previous=None, frame=None, kind='frame', symbol='BTCUSDT'):
    payload = b'{}' if kind == 'frame' else None
    value = dict(schema='market_data.raw-capture-observation.v2',
        instrument=dict(exchange='bybit', category='linear', symbol=symbol, instrument_version='1'),
        producer_source_revision='a'*40, source_kind='PUBLIC_PROVIDER_OBSERVED_UNAUTHENTICATED',
        endpoint='wss://stream.bybit.com/v5/public/linear', connection_id=connection,
        observation_index=str(index), kind=kind, received_at_utc='2026-01-01T00:00:00.000Z',
        received_monotonic_ns='1', payload_kind='BINARY_APPLICATION_PAYLOAD' if payload is not None else 'NONE',
        payload_sha256=sha256(payload).hexdigest() if payload is not None else None,
        payload_bytes=str(len(payload or b'')), frame_metadata_sha256=frame,
        previous_metadata_sha256=previous, exchange_event_at_utc=None, sequence=None,
        update_id=None, reason='normal_stop' if kind == 'disconnect' else None,
        publication='LOCAL_UNATTESTED', archive=None)
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')
    return raw, payload


def digest(row):
    return sha256(row[0]).hexdigest()


class Connection:
    def __init__(self):
        self.info = SimpleNamespace(transaction_status=0)
        self.rows = {}
        self.closed = False
        self.inserts = 0
        self.active = False

    @asynccontextmanager
    async def transaction(self):
        self.active = True
        before = dict(self.rows)
        try:
            yield
        except BaseException:
            self.rows = before
            raise
        finally:
            self.active = False

    async def execute(self, query, args):
        assert self.active
        if query.startswith('INSERT'):
            self.inserts += 1
            self.rows.setdefault(args[0], args[1:3])
            return
        assert query.startswith('SELECT observation_bytes')
        row = self.rows.get(args[0])
        if row is not None and query.startswith('SELECT observation_bytes FROM'):
            row = (row[0],)
        async def fetchone():
            return row
        return SimpleNamespace(fetchone=fetchone)

    async def close(self):
        self.closed = True


async def put(store, row):
    return await store.store_capture(observation_bytes=row[0], payload_bytes=row[1])


def test_chain_and_idempotent_readback():
    async def scenario():
        conn = Connection(); store = CaptureStore(conn)
        a = record(1)
        b = record(2, previous=digest(a), frame=digest(a), kind='validated')
        c = record(3, previous=digest(b), kind='disconnect')
        d = record(1, connection=C2, previous=digest(c))
        for row in (a, b, c, d, b):
            receipt = await put(store, row)
            assert receipt.observation_sha256 == digest(row)
            assert receipt.durability == 'UNKNOWN' and not receipt.native_authority_verified
        assert len(conn.rows) == 4
    asyncio.run(scenario())


@pytest.mark.parametrize('case', ['missing-prev', 'no-prev', 'skip', 'scope',
    'same-connection-rollover', 'append-disconnected', 'missing-frame',
    'foreign-frame', 'wrong-frame-kind', 'corrupt-link'])
def test_bad_links_never_insert(case):
    async def scenario():
        conn = Connection(); store = CaptureStore(conn)
        a = record(1); await put(store, a)
        if case == 'missing-prev': bad = record(2, previous=MISSING)
        elif case == 'no-prev': bad = record(2)
        elif case == 'skip': bad = record(3, previous=digest(a))
        elif case == 'scope': bad = record(2, previous=digest(a), symbol='ETHUSDT')
        elif case == 'same-connection-rollover': bad = record(1, previous=digest(a))
        elif case == 'append-disconnected':
            b = record(2, previous=digest(a), kind='disconnect'); await put(store, b)
            bad = record(3, previous=digest(b))
        elif case == 'missing-frame': bad = record(2, previous=digest(a), frame=MISSING, kind='validated')
        elif case == 'foreign-frame':
            b = record(1, connection=C2); await put(store, b)
            bad = record(2, previous=digest(a), frame=digest(b), kind='validated')
        elif case == 'wrong-frame-kind':
            b = record(2, previous=digest(a), frame=digest(a), kind='validated'); await put(store, b)
            bad = record(3, previous=digest(b), frame=digest(b), kind='validated')
        else:
            conn.rows[digest(a)] = (b'corrupt', None)
            bad = record(2, previous=digest(a))
        before = dict(conn.rows); inserts = conn.inserts
        with pytest.raises(ValueError, match='capture '):
            await put(store, bad)
        assert conn.rows == before and conn.inserts == inserts and conn.closed
    asyncio.run(scenario())


@pytest.mark.parametrize('case', ['changed-predecessor-payload', 'missing-predecessor-payload',
    'changed-linked-frame', 'unexpected-control-payload'])
def test_corrupt_linked_payload_never_inserts(case):
    async def scenario():
        conn = Connection(); store = CaptureStore(conn)
        a = record(1); await put(store, a)
        if case == 'changed-predecessor-payload':
            conn.rows[digest(a)] = (a[0], b'[]')
            bad = record(2, previous=digest(a))
        elif case == 'missing-predecessor-payload':
            conn.rows[digest(a)] = (a[0], None)
            bad = record(2, previous=digest(a))
        else:
            b = record(2, previous=digest(a), frame=digest(a), kind='validated')
            await put(store, b)
            if case == 'changed-linked-frame':
                conn.rows[digest(a)] = (a[0], b'[]')
                bad = record(3, previous=digest(b), frame=digest(a), kind='validated')
            else:
                conn.rows[digest(b)] = (b[0], b'')
                bad = record(3, previous=digest(b))
        before = dict(conn.rows); inserts = conn.inserts
        with pytest.raises(ValueError, match='capture linked payload'):
            await put(store, bad)
        assert conn.rows == before and conn.inserts == inserts and conn.closed
    asyncio.run(scenario())
