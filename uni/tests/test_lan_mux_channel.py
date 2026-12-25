"""Bounded fragment contracts; real TLS cases follow negotiated record integration."""
import hashlib
import struct
import unittest
import uuid

from unified_system import lan_mux_channel as mux
from unified_system.lan_transport import TransportError


class FragmentContractTests(unittest.TestCase):
    def setUp(self):
        self.nonce=str(uuid.uuid4())
        self.binding=mux.MuxBinding(str(uuid.uuid4()),1,str(uuid.uuid4()),'a'*64)
        self.transfer=str(uuid.uuid4())

    def fragment(self,total,index,chunk,kind=3,digest=None):
        return mux.encode_fragment(self.binding,self.nonce,self.transfer,kind,total,index,
                                   digest or hashlib.sha256(chunk).digest(),chunk)

    def test_exact_header_and_derived_chunk_count_residual(self):
        self.assertEqual(mux.HEADER.size,160)
        self.assertEqual(mux.CHUNK_SIZE,65536-mux.HEADER.size)
        for total in (1,mux.CHUNK_SIZE,mux.CHUNK_SIZE+1,133120,133128,2097152):
            kind=4 if total>133128 else 3
            count=(total+mux.CHUNK_SIZE-1)//mux.CHUNK_SIZE
            for index in range(count):
                size=min(mux.CHUNK_SIZE,total-index*mux.CHUNK_SIZE)
                raw=self.fragment(total,index,b'x'*size,kind)
                self.assertLessEqual(len(raw),65536)
                part=mux.decode_fragment(raw,self.binding,self.nonce,{kind})
                self.assertEqual((part.total,part.index,part.count,len(part.chunk)),(total,index,count,size))

    def test_wrong_session_stream_attempt_profile_and_kind_rejected(self):
        raw=self.fragment(1,0,b'x')
        with self.assertRaises(mux.MuxError):mux.decode_fragment(raw,self.binding,str(uuid.uuid4()),{3})
        for binding in (mux.MuxBinding(self.binding.connection_id,1,str(uuid.uuid4()),'a'*64),
                        mux.MuxBinding(self.binding.connection_id,2,self.binding.stream_attempt_id,'a'*64),
                        mux.MuxBinding(self.binding.connection_id,1,self.binding.stream_attempt_id,'b'*64)):
            with self.assertRaises(mux.MuxError):mux.decode_fragment(raw,binding,self.nonce,{3})
        with self.assertRaises(mux.MuxError):mux.decode_fragment(raw,self.binding,self.nonce,{2})

    def test_malformed_length_count_index_flags_magic_and_kind_rejected(self):
        raw=self.fragment(1,0,b'x');fields=list(mux.HEADER.unpack(raw[:mux.HEADER.size]))
        for position,value in ((0,b'NOPE'),(1,2),(2,9),(3,1),(10,0),(11,1),(12,2),(13,2)):
            bad=list(fields);bad[position]=value
            with self.subTest(position=position),self.assertRaises(mux.MuxError):
                mux.decode_fragment(mux.HEADER.pack(*bad)+b'x',self.binding,self.nonce,{3})
        for bad in (b'',raw[:-1],raw+b'x'):
            with self.assertRaises(mux.MuxError):mux.decode_fragment(bad,self.binding,self.nonce,{3})

    def test_nonfinal_short_chunk_and_kind_oversize_rejected(self):
        with self.assertRaises(mux.MuxError):self.fragment(mux.CHUNK_SIZE+1,0,b'x')
        with self.assertRaises(mux.MuxError):self.fragment(133129,0,b'x'*mux.CHUNK_SIZE,3)
        with self.assertRaises(mux.MuxError):self.fragment(2097153,0,b'x'*mux.CHUNK_SIZE,4)

    def test_binding_rejects_noncanonical_ids_bool_epoch_and_invalid_hash(self):
        for epoch in (0,True,2**63):
            with self.assertRaises(mux.MuxError):mux.MuxBinding(str(uuid.uuid4()),epoch,str(uuid.uuid4()),'a'*64)
        with self.assertRaises(mux.MuxError):mux.MuxBinding('provisional',1,str(uuid.uuid4()),'a'*64)



class ReassemblyContractTests(unittest.TestCase):
    def setUp(self):
        from unified_system.lan_transport import _Memory
        self.memory=_Memory();self.now=[100.0];self.nonce=str(uuid.uuid4())
        self.binding=mux.MuxBinding(str(uuid.uuid4()),1,str(uuid.uuid4()),'a'*64)
        self.rx=mux.Reassembler(self.binding,self.nonce,self.memory,{3,4},clock=lambda:self.now[0])
        self.addCleanup(self.rx.close)

    def frames(self,payload,kind=3,*,digest=None,transfer=None):
        digest=digest or hashlib.sha256(payload).digest();transfer=transfer or str(uuid.uuid4())
        return [mux.encode_fragment(self.binding,self.nonce,transfer,kind,len(payload),i,digest,payload[i*mux.CHUNK_SIZE:(i+1)*mux.CHUNK_SIZE])
                for i in range((len(payload)+mux.CHUNK_SIZE-1)//mux.CHUNK_SIZE)]

    def test_complete_hash_verified_and_memory_retained_until_handoff(self):
        payload=b'x'*133128;frames=self.frames(payload)
        for frame in frames[:-1]:
            self.rx.push(frame);self.assertIsNone(self.rx.pop())
        self.assertEqual(self.memory.used,2*len(payload))
        self.rx.push(frames[-1]);self.assertEqual(self.memory.used,2*len(payload))
        message=self.rx.pop();self.assertEqual((message.kind,message.payload),(3,payload));self.assertEqual(self.memory.used,0)

    def test_wrong_whole_hash_rejects_no_partial_and_releases(self):
        frames=self.frames(b'x'*133128,digest=b'0'*32)
        for frame in frames[:-1]:self.rx.push(frame)
        with self.assertRaisesRegex(mux.MuxError,'HASH'):self.rx.push(frames[-1])
        self.assertEqual(self.memory.used,0)
        with self.assertRaises(mux.MuxError):self.rx.push(frames[0])

    def test_absolute_assembly_deadline_not_refreshed_and_close_releases(self):
        frames=self.frames(b'x'*133128);self.rx.push(frames[0]);self.now[0]+=9
        self.rx.push(frames[1]);self.now[0]+=1.01
        with self.assertRaisesRegex(mux.MuxError,'DEADLINE'):self.rx.check_deadline()
        self.assertEqual(self.memory.used,0)

    def test_gap_duplicate_interleaving_reject_and_release(self):
        for mode in ('gap','duplicate','interleave'):
            from unified_system.lan_transport import _Memory
            memory=_Memory();rx=mux.Reassembler(self.binding,self.nonce,memory,{3})
            frames=self.frames(b'x'*133128);rx.push(frames[0])
            bad=frames[2] if mode=='gap' else frames[0] if mode=='duplicate' else self.frames(b'x'*133128)[1]
            with self.assertRaises(mux.MuxError):rx.push(bad)
            self.assertEqual(memory.used,0)

    def test_shared_node_pool_denies_before_allocation_and_queue_bound(self):
        self.assertTrue(self.memory.take(8388608))
        with self.assertRaisesRegex(mux.MuxError,'MEMORY'):self.rx.push(self.frames(b'x')[0])
        self.assertEqual(self.memory.used,8388608);self.memory.release(8388608)

class TransportNotificationTests(unittest.TestCase):
    """Deterministic wait-policy checks, independent of OS timer granularity."""
    def test_idle_sender_waits_for_notification(self):
        from types import SimpleNamespace
        from unified_system.lan_transport import Connection
        from unittest.mock import MagicMock
        state=SimpleNamespace(closed=False,outgoing=[],tx_streams={},cv=MagicMock())
        def stop(*args):state.closed=True
        state.cv.wait.side_effect=stop
        Connection._sender(state,False)
        state.cv.wait.assert_called_once_with()

    def test_credit_wait_uses_deadline_and_retains_external_cancel_poll(self):
        import threading,time
        from types import SimpleNamespace
        from unified_system.lan_transport import Connection
        from unittest.mock import MagicMock
        for cancel in (None,threading.Event()):
            with self.subTest(cancel=cancel is not None):
                job=dict(kind='MUX_FRAGMENT',cls='control',stream=16,payload=b'x',
                         error=None,cancel=cancel,deadline=time.monotonic()+10)
                state=SimpleNamespace(closed=False,outgoing=[job],
                    tx_streams={16:dict(opened=True,sent=0,grant=0)},cv=MagicMock())
                def stop(*args):state.closed=True
                state.cv.wait.side_effect=stop
                Connection._sender(state,False)
                state.cv.wait.assert_called_once()
                timeout=state.cv.wait.call_args.args[0]
                if cancel is None:self.assertGreater(timeout,1)
                else:self.assertGreater(timeout,0);self.assertLessEqual(timeout,.01)
                self.assertEqual(state.outgoing,[job])
                self.assertEqual(state.tx_streams[16]['sent'],0)

    def test_large_deadline_capped_to_platform_wait_limit(self):
        import threading
        from collections import deque
        from types import SimpleNamespace
        from unified_system.lan_transport import Connection
        from unittest.mock import MagicMock
        job=dict(kind='MUX_FRAGMENT',cls='control',stream=16,payload=b'x',
                 error=None,cancel=None,deadline=1e100)
        state=SimpleNamespace(closed=False,outgoing=[job],
            tx_streams={16:dict(opened=True,sent=0,grant=0)},cv=MagicMock())
        def stop(*args):state.closed=True
        state.cv.wait.side_effect=stop
        Connection._sender(state,False)
        state.cv.wait.assert_called_once_with(threading.TIMEOUT_MAX)
        delivery=SimpleNamespace(record_kind='APP',traffic_class='control',stream_id=0,payload=b'x')
        receiver=SimpleNamespace(incoming=deque(),cv=MagicMock(),_current=lambda:None,
            control_held=1,owner=SimpleNamespace(memory=MagicMock()))
        receiver.cv.wait.side_effect=lambda *args:receiver.incoming.append(delivery)
        self.assertIs(Connection._receive(receiver,'APP',deadline=float('inf')),delivery)
        receiver.cv.wait.assert_called_once_with(threading.TIMEOUT_MAX)

    def test_receive_wait_uses_deadline_and_retains_external_cancel_poll(self):
        import threading,time
        from collections import deque
        from types import SimpleNamespace
        from unified_system.lan_transport import Connection
        from unittest.mock import MagicMock
        for cancel in (None,threading.Event()):
            with self.subTest(cancel=cancel is not None):
                delivery=SimpleNamespace(record_kind='APP',traffic_class='control',stream_id=0,payload=b'x')
                state=SimpleNamespace(incoming=deque(),cv=MagicMock(),_current=lambda:None,
                    control_held=1,owner=SimpleNamespace(memory=MagicMock()))
                state.cv.wait.side_effect=lambda *args:state.incoming.append(delivery)
                result=Connection._receive(state,'APP',deadline=time.monotonic()+10,cancel=cancel)
                self.assertIs(result,delivery)
                state.cv.wait.assert_called_once()
                timeout=state.cv.wait.call_args.args[0]
                if cancel is None:self.assertGreater(timeout,1)
                else:self.assertGreater(timeout,0);self.assertLessEqual(timeout,.01)
                state.owner.memory.release.assert_called_once_with(1)
                self.assertEqual(state.control_held,0)


class MuxTlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import test_lan_transport as fixtures
        cls.fixtures=fixtures;fixtures.TLSIsolationTests.setUpClass()

    @classmethod
    def tearDownClass(cls):cls.fixtures.TLSIsolationTests.tearDownClass()

    def setUp(self):
        self.fixture=self.fixtures.TLSIsolationTests();self.fixture.setUp()

    def tearDown(self):self.fixture.tearDown()

    @staticmethod
    def _pair_observer():
        import threading
        return {},threading.Lock()

    @staticmethod
    def _pair_summary(timings,lock):
        with lock:
            return ','.join(f'{key}:{count}/{total:.6f}/{maximum:.6f}'
                for key,(count,total,maximum) in sorted(timings.items()))

    @staticmethod
    def _observe_pair(client,server,record):
        """Time each phase of the two-channel mTLS connect/accept handshake.

        tls = wrap_socket incl. handshake; hello_tx/hello_rx = HELLO frame write
        or read (read includes waiting for the peer); wait_take = budget debit;
        txn_enter = lock+open+PRAGMA+BEGIN IMMEDIATE, txn_exit = COMMIT+close
        (synchronous=FULL); connection_start = Connection() incl. thread start.
        """
        import time
        from contextlib import ExitStack,contextmanager
        from unittest.mock import patch
        from unified_system import lan_transport
        def side(budget):return 'client' if budget is client.budget else 'server'
        def timed(label,original):
            def observed(*args,**kwargs):
                started=time.perf_counter()
                try:return original(*args,**kwargs)
                finally:record(label,'tls',time.perf_counter()-started)
            return observed
        def frame(original,key):
            def observed(sock,lock_or_budget,*args,**kwargs):
                # _read_frame(sock,budget,...); _write_frame(sock,lock,budget,peer,kind,...)
                budget,kind=(lock_or_budget,None) if key=='rx' else (args[0],args[2])
                started=time.perf_counter()
                try:
                    result=original(sock,lock_or_budget,*args,**kwargs)
                    if key=='rx':kind=result[0]['kind']
                    return result
                finally:
                    record(side(budget),('hello_' if kind=='HELLO' else 'frame_'+str(kind)+'_')+key,time.perf_counter()-started)
            return observed
        def waits(budget):
            original=budget.wait_take
            def observed(*args,**kwargs):
                started=time.perf_counter()
                try:return original(*args,**kwargs)
                finally:record(side(budget),'wait_take',time.perf_counter()-started)
            return observed
        def transactions(budget):
            original=budget.transaction
            @contextmanager
            def observed():
                started=time.perf_counter();body_end=None
                try:
                    with original() as con:
                        entered=time.perf_counter();record(side(budget),'txn_enter',entered-started)
                        try:yield con
                        finally:body_end=time.perf_counter()
                finally:
                    now=time.perf_counter();record(side(budget),'txn_total',now-started)
                    if body_end is not None:record(side(budget),'txn_exit',now-body_end)
            return observed
        connection_type=lan_transport.Connection
        def connection(owner,*args,**kwargs):
            started=time.perf_counter()
            try:return connection_type(owner,*args,**kwargs)
            finally:record('client' if owner is client else 'server','connection_start',time.perf_counter()-started)
        stack=ExitStack()
        stack.enter_context(patch.object(client.client_context,'wrap_socket',new=timed('client',client.client_context.wrap_socket)))
        stack.enter_context(patch.object(server.server_context,'wrap_socket',new=timed('server',server.server_context.wrap_socket)))
        stack.enter_context(patch.object(lan_transport,'_read_frame',new=frame(lan_transport._read_frame,'rx')))
        stack.enter_context(patch.object(lan_transport,'_write_frame',new=frame(lan_transport._write_frame,'tx')))
        stack.enter_context(patch.object(lan_transport,'Connection',new=connection))
        for budget in (client.budget,server.budget):
            stack.enter_context(patch.object(budget,'wait_take',new=waits(budget)))
            stack.enter_context(patch.object(budget,'transaction',new=transactions(budget)))
        return stack

    def pair(self,server_protocol='unified-lan-mux-v1',client_protocol='unified-lan-mux-v1'):
        from pathlib import Path
        import queue,threading,time
        from unified_system import lan_transport
        from unified_system.lan_transport import LanTransport,PeerRegistry,tls_context
        from unified_system.network_budget import BandwidthPolicy,NodeBudget
        f=self.fixture;doc=f.document()
        for row in doc['nodes']:row['roles']=['control']
        def transport(node,protocol):
            policy=BandwidthPolicy({n:{'rate':64000000,'burst':8000000} for n in self.fixtures.NODES},cluster_rate=384000000,cluster_burst=48000000,classes={'control':80,'live':10,'bulk':10})
            budget=NodeBudget.isolated(Path(f.store.name)/(node+'.sqlite'),node,policy)
            t=LanTransport.isolated(node,PeerRegistry.from_document(doc),budget=budget,application_protocol=protocol,
                client_context=tls_context(f.root/'ca.pem',f.root/(node+'.pem'),f.root/(node+'.key'),application_protocol=protocol),
                server_context=tls_context(f.root/'ca.pem',f.root/(node+'.pem'),f.root/(node+'.key'),server=True,application_protocol=protocol))
            f.transports.append(t);return t
        server=transport('LS5',server_protocol);port=server.listen();doc['nodes'][0]['endpoints'][0]['port']=port
        client=transport('PC1',client_protocol);q=queue.Queue()
        timings,timing_lock=self._pair_observer()
        def record(side,key,elapsed):
            with timing_lock:
                entry=timings.setdefault(side+'_'+key,[0,0.,0.])
                entry[0]+=1;entry[1]+=elapsed;entry[2]=max(entry[2],elapsed)
        # Wall-clock bound: the transport's own connect/accept contract. The
        # handshake is a serial chain of 8 durable (synchronous=FULL) SQLite
        # budget commits -- per channel client HELLO tx, server rx, server
        # reply tx, client rx -- and COMMIT is ~90% of its time. Hosted
        # windows-latest measured 20-140 ms per commit (connect 0.22-0.48 s)
        # and, on a slow-disk runner, uninterruptible ~1 s commit stalls, so
        # the former fixed 3 s failed on disk latency alone. Budget retry or
        # extra-commit regressions are caught by the exact count below.
        connect_seconds=lan_transport.CONNECT_SECONDS
        accept_elapsed=[];thread_started=[]
        def accept():
            started=time.perf_counter();thread_started.append(started)
            try:q.put(server.accept(deadline=time.monotonic()+connect_seconds))
            except Exception as exc:q.put(exc)
            finally:accept_elapsed.append(time.perf_counter()-started)
        with self._observe_pair(client,server,record):
            thread=threading.Thread(target=accept);spawned=time.perf_counter();thread.start()
            started=time.perf_counter();connect_error=None
            try:c=client.connect('LS5',deadline=time.monotonic()+connect_seconds)
            except Exception as exc:connect_error=exc
            # A commit already in progress at the deadline is not interruptible.
            finally:connect_elapsed=time.perf_counter()-started;thread.join(connect_seconds+3)
        detail=(f'client_connect_seconds={connect_elapsed:.6f} '
                f'server_accept_seconds={f"{accept_elapsed[-1]:.6f}" if accept_elapsed else None} '
                f'accept_thread_start_seconds={f"{thread_started[0]-spawned:.6f}" if thread_started else None} '
                f'accept_alive={thread.is_alive()} '
                f'phase_calls_total_max_seconds={self._pair_summary(timings,timing_lock)}')
        print('MUX_PAIR_TIMING '+detail,flush=True)
        if connect_error is not None:
            try:server_result=q.get_nowait()
            except queue.Empty:server_result=None
            connect_error.add_note('MUX_PAIR_PHASE '+detail+
                f' accept_result={type(server_result).__name__ if server_result is not None else "PENDING"}')
            raise connect_error
        s=q.get(timeout=1)
        if isinstance(s,Exception):raise s
        # Deterministic handshake cost: one HELLO each way per channel, one
        # budget debit per HELLO frame, so exactly 4 wait_take per side (all 96
        # hosted pairs measured exactly 4 transactions). Buckets start empty and
        # refill ~51 KB/ms (control class), so only a side's first tx and first
        # rx debit can meet a bucket created <1 ms earlier and retry once; any
        # more transactions mean budget contention/retry or extra commits.
        with timing_lock:counts={k:v[0] for k,v in timings.items()}
        for side in ('client','server'):
            self.assertEqual((counts.get(side+'_hello_tx'),counts.get(side+'_hello_rx'),counts.get(side+'_wait_take')),(2,2,4),detail)
            self.assertLessEqual(counts.get(side+'_txn_total',0),counts[side+'_wait_take']+2,detail)
        return client,server,c,s

    def test_queued_app_and_mux_receive_preserve_cancel_and_deadline(self):
        import threading,time
        client,server,c,s=self.pair()
        for kind,send,receive in (
            ('APP',lambda raw:c.send(raw,'control'),s.receive),
            ('MUX_FRAGMENT',c.send_mux_fragment,s.receive_mux_fragment),
        ):
            with self.subTest(kind=kind):
                raw=b'queued-deadline-control'
                send(raw)
                with s.cv:
                    end=time.monotonic()+3
                    while not any(d.record_kind==kind for d in s.incoming):
                        remaining=end-time.monotonic()
                        self.assertGreater(remaining,0,'record was not queued')
                        s.cv.wait(min(.01,remaining))
                    before=list(s.incoming)
                    held=s.control_held
                    grants={k:v['grant'] for k,v in s.rx_streams.items()}
                cancel=threading.Event();cancel.set()
                with self.assertRaisesRegex(TransportError,'CANCELLED'):
                    receive(deadline=time.monotonic()+3,cancel=cancel)
                with self.assertRaisesRegex(TransportError,'DEADLINE'):
                    receive(deadline=time.monotonic()-1)
                with s.cv:
                    self.assertEqual(list(s.incoming),before)
                    self.assertEqual(s.control_held,held)
                    self.assertEqual({k:v['grant'] for k,v in s.rx_streams.items()},grants)
                self.assertEqual(receive(deadline=time.monotonic()+3).payload,raw)

    def test_send_admission_fence_after_memory_reservation(self):
        import threading,time
        from unittest.mock import patch
        client,server,c,s=self.pair()
        for kind,send in (
            ('APP',lambda raw,**kw:c.send(raw,'control',**kw)),
            ('MUX_FRAGMENT',c.send_mux_fragment),
        ):
            for reason in ('CANCELLED','DEADLINE'):
                with self.subTest(kind=kind,reason=reason):
                    raw=b'send-admission-fence';cancel=threading.Event()
                    take=client.memory.take
                    with c.cv:
                        before=(list(c.outgoing),c.queued_bytes,dict(c.tx_streams),client.memory.used)
                        deadline=time.monotonic()+.25
                        def reserve(size):
                            acquired=take(size)
                            if acquired:
                                if reason=='CANCELLED':cancel.set()
                                else:
                                    while time.monotonic()<deadline:
                                        time.sleep(.001)
                            return acquired
                        with patch.object(client.memory,'take',side_effect=reserve):
                            with self.assertRaisesRegex(TransportError,reason):
                                send(raw,deadline=deadline,cancel=cancel)
                        self.assertEqual((list(c.outgoing),c.queued_bytes,dict(c.tx_streams),client.memory.used),before)
        c.send(b'fresh-control','control')
        self.assertEqual(s.receive().payload,b'fresh-control')
        c.send_mux_fragment(b'fresh-mux')
        self.assertEqual(s.receive_mux_fragment().payload,b'fresh-mux')

    def test_negotiated_control_only_data_record_and_app_demux(self):
        import time
        client,server,c,s=self.pair();raw=b'x'*65536
        before=client.budget.counters()['tx'];c.send_mux_fragment(raw,deadline=time.monotonic()+3)
        with self.assertRaises(TransportError):s.receive(deadline=time.monotonic()+.03)
        self.assertEqual(s.receive_mux_fragment(deadline=time.monotonic()+2).payload,raw)
        self.assertGreater(client.budget.counters()['tx']-before,len(raw))
        c.send(b'legacy-control','control');self.assertEqual(s.receive().payload,b'legacy-control')
        with self.assertRaises(TransportError):c.send(b'x'*4097,'control')
        with self.assertRaises(TransportError):c.send(b'x','live')

    def test_legacy_session_rejects_new_record_without_fallback(self):
        client,server,c,s=self.pair('unified-lan-v1','unified-lan-v1')
        with self.assertRaisesRegex(TransportError,'MUX_NOT_NEGOTIATED'):c.send_mux_fragment(b'x')

    def test_mismatched_alpn_rejected(self):
        with self.assertRaises(TransportError):self.pair('unified-lan-mux-v1','unified-lan-v1')

    def channels(self):
        import time
        client,server,c,s=self.pair()
        binding=mux.MuxBinding(str(uuid.uuid4()),1,str(uuid.uuid4()),'a'*64)
        left=mux.LanMuxChannel.isolated(c,binding,allowed_send_kinds={1,2,3,4},expected_receive_kinds={1,2,3,4})
        right=mux.LanMuxChannel.isolated(s,binding,allowed_send_kinds={1,2,3,4},expected_receive_kinds={1,2,3,4})
        self.addCleanup(left.close);self.addCleanup(right.close)
        return client,server,c,s,left,right,binding

    def test_complete_large_messages_real_mtls_and_budget_overhead(self):
        import math,queue,re,threading,time
        from contextlib import contextmanager
        from unittest.mock import patch
        from unified_system import lan_transport
        client,server,c,s,left,right,binding=self.channels()
        def error_label(value):
            if value is None:return 'NONE'
            code=str(value)
            # Never include arbitrary exception text, payload or peer credentials.
            if re.fullmatch(r'[A-Z][A-Z0-9_]{0,80}',code):return code
            return type(value).__name__
        # Wall-clock bound: the module's own per-kind message deadline. Each
        # fragment record (HEADER+CHUNK_SIZE) is exactly one transport credit
        # WINDOW, so delivery is stop-and-wait: per fragment four serial durable
        # (synchronous=FULL) SQLite budget commits -- client tx, server rx,
        # server CREDIT tx, client CREDIT rx. A 2 MiB message is 33 fragments,
        # 132 commits; hosted windows-latest measured 15-37 ms per commit
        # (2.3-5.0+ s), so a fixed 5 s bound failed on disk latency alone.
        # Budget contention/retry regressions are caught deterministically by
        # the per-fragment transaction bound below instead of by wall clock.
        for kind,size in ((3,133128),(4,2097152)):
            payload=b'Z'*size;message_seconds=mux.MESSAGE_DEADLINES[kind];outcome=queue.Queue();beforetx=client.budget.counters()['tx'];beforerx=server.budget.counters()['rx']
            fragment_started=[];fragment_elapsed=[]
            budget_timings={};phase_timings={};budget_lock=threading.Lock()
            def record(target,key,elapsed):
                with budget_lock:
                    entry=target.setdefault(key,[0,0.,0.])
                    entry[0]+=1;entry[1]+=elapsed;entry[2]=max(entry[2],elapsed)
            def observe_budget(budget,label):
                original_wait=budget.wait_take
                def observed(direction,peer,traffic_class,size,**kwargs):
                    started=time.perf_counter()
                    try:return original_wait(direction,peer,traffic_class,size,**kwargs)
                    finally:record(budget_timings,label+'_'+direction,time.perf_counter()-started)
                return observed
            def observe_transaction(budget,label):
                original_transaction=budget.transaction
                @contextmanager
                def observed():
                    started=time.perf_counter();body_end=None
                    try:
                        with original_transaction() as con:
                            entered=time.perf_counter()
                            record(phase_timings,label+'_enter',entered-started)
                            try:yield con
                            finally:
                                body_end=time.perf_counter()
                                record(phase_timings,label+'_body',body_end-entered)
                    finally:
                        now=time.perf_counter()
                        record(phase_timings,label+'_total',now-started)
                        if body_end is not None:record(phase_timings,label+'_exit',now-body_end)
                    # enter includes lock/open/BEGIN; exit includes COMMIT or rollback/close.
                return observed
            def observe_emit(connection,label):
                original_emit=connection._emit
                def observed(kind,*args,**kwargs):
                    started=time.perf_counter()
                    try:return original_emit(kind,*args,**kwargs)
                    finally:record(phase_timings,label+'_emit_'+kind,time.perf_counter()-started)
                return observed
            original=c.send_mux_fragment
            def observed_fragment(*args,**kwargs):
                started=time.monotonic();fragment_started.append(started)
                try:return original(*args,**kwargs)
                finally:fragment_elapsed.append(time.monotonic()-started)
            def send():
                started=time.monotonic()
                try:result=left.send(kind,payload,deadline=started+message_seconds)
                except Exception as exc:result=exc
                outcome.put((result,time.monotonic()-started))
            receive_error=None;got=None
            with patch.object(c,'send_mux_fragment',new=observed_fragment), \
                 patch.object(client.budget,'wait_take',new=observe_budget(client.budget,'client')), \
                 patch.object(server.budget,'wait_take',new=observe_budget(server.budget,'server')), \
                 patch.object(client.budget,'transaction',new=observe_transaction(client.budget,'client')), \
                 patch.object(server.budget,'transaction',new=observe_transaction(server.budget,'server')), \
                 patch.object(c,'_emit',new=observe_emit(c,'client')), \
                 patch.object(s,'_emit',new=observe_emit(s,'server')):
                t=threading.Thread(target=send);t.start();started=time.monotonic()
                try:got=right.receive(deadline=started+message_seconds)
                except Exception as exc:receive_error=exc
                finally:receive_elapsed=time.monotonic()-started;t.join(message_seconds)
            try:result,send_elapsed=outcome.get_nowait()
            except queue.Empty:result=None;send_elapsed=None
            with budget_lock:
                budget_summary=','.join(f'{key}:{count}/{total:.6f}/{maximum:.6f}'
                    for key,(count,total,maximum) in sorted(budget_timings.items()))
                phase_summary=','.join(f'{key}:{count}/{total:.6f}/{maximum:.6f}'
                    for key,(count,total,maximum) in sorted(phase_timings.items()))
            detail=(f'kind={kind} bytes={size} receiver={error_label(receive_error)} '
                    f'receive_seconds={receive_elapsed:.6f} '
                    f'sender={error_label(result) if isinstance(result,Exception) else ("PENDING" if result is None else "OK")} '
                    f'send_seconds={send_elapsed} sender_alive={t.is_alive()} '
                    f'fragment_attempts={len(fragment_started)} fragment_returns={len(fragment_elapsed)} '
                    f'last_fragment_seconds={fragment_elapsed[-1] if fragment_elapsed else None} '
                    f'client_close={error_label(c.error)} server_close={error_label(s.error)} '
                    f'budget_calls_total_max_seconds={budget_summary} '
                    f'phase_calls_total_max_seconds={phase_summary}')
            print('MUX_TIMING '+detail,flush=True)
            if receive_error is not None:
                receive_error.add_note(detail);raise receive_error
            self.assertFalse(t.is_alive(),detail)
            self.assertIsNotNone(result,detail)
            if isinstance(result,Exception):
                result.add_note(detail);raise result
            self.assertEqual((got.kind,got.transfer_id,got.payload),(kind,result,payload))
            fragments=(size+mux.CHUNK_SIZE-1)//mux.CHUNK_SIZE
            self.assertEqual(len(fragment_started),fragments,detail)
            # One budget transaction per frame per side: a fragment and its
            # CREDIT, plus at most the stream OPEN and its CREDIT, plus a
            # PING/PONG pair per elapsed heartbeat interval. More means
            # wait_take retried (rate wait or store contention).
            heartbeats=2*math.ceil(max(receive_elapsed,send_elapsed)/lan_transport.HEARTBEAT_INTERVAL)
            for side in ('client','server'):
                with budget_lock:transactions=phase_timings.get(side+'_total',[0])[0]
                self.assertLessEqual(transactions,2*fragments+2+heartbeats,detail)
            minimum=size+mux.HEADER.size*fragments
            self.assertGreater(client.budget.counters()['tx']-beforetx,minimum)
            self.assertGreater(server.budget.counters()['rx']-beforerx,minimum)
        left.close();right.close();self.assertEqual((client.memory.used,server.memory.used),(0,0))

    def test_real_hash_failure_no_complete_payload_and_memory_cleanup(self):
        import time
        client,server,c,s,left,right,binding=self.channels();payload=b'x'*133128;transfer=str(uuid.uuid4())
        from unified_system import lan_transport,network_budget
        from lan_failure_diagnostics import FailureDiagnostics
        diagnostic=FailureDiagnostics(rx_details=True)
        diagnostic.register_connection(c);diagnostic.register_connection(s)
        # Match connection slot order even when _send refuses before wait_take.
        diagnostic.register_store(client.budget);diagnostic.register_store(server.budget)
        with diagnostic.observe(lan_transport,network_budget),diagnostic.failure_boundary():
            for i in range((len(payload)+mux.CHUNK_SIZE-1)//mux.CHUNK_SIZE):
                chunk=payload[i*mux.CHUNK_SIZE:(i+1)*mux.CHUNK_SIZE]
                c.send_mux_fragment(mux.encode_fragment(binding,c.nonce,transfer,3,len(payload),i,b'0'*32,chunk),deadline=time.monotonic()+3)
            with self.assertRaisesRegex(mux.MuxError,'HASH'):right.receive(deadline=time.monotonic()+3)
            self.assertEqual(server.memory.used,0)

    def test_real_partial_disconnect_discards_incomplete_transfer(self):
        import time
        client,server,c,s,left,right,binding=self.channels();payload=b'x'*133128
        raw=mux.encode_fragment(binding,c.nonce,str(uuid.uuid4()),3,len(payload),0,hashlib.sha256(payload).digest(),payload[:mux.CHUNK_SIZE])
        c.send_mux_fragment(raw,deadline=time.monotonic()+3);c.close('FAULT_TEST')
        with self.assertRaises(mux.MuxError):right.receive(deadline=time.monotonic()+3)
        self.assertEqual(server.memory.used,0)

    def test_cancel_after_first_actual_fragment_is_unknown_no_retry(self):
        import threading,time
        from unittest.mock import patch
        client,server,c,s,left,right,binding=self.channels();cancel=threading.Event();original=c.send_mux_fragment;calls=[];attempts=[]
        def send(*args,**kwargs):
            attempts.append(1)
            result=original(*args,**kwargs);calls.append(result);cancel.set();return result
        with patch.object(c,'send_mux_fragment',side_effect=send):
            with self.assertRaisesRegex(mux.MuxError,'UNKNOWN'):left.send(3,b'x'*133128,deadline=time.monotonic()+3,cancel=cancel)
        self.assertEqual(len(calls),1)
        self.assertEqual(len(attempts),1,'MUX wrapper attempted a second fragment after cancellation')
        with self.assertRaises(mux.MuxError):right.receive(deadline=time.monotonic()+3)
        self.assertEqual(server.memory.used,0)

    def test_completed_queue_backpressure_keeps_control_app_progress(self):
        import queue,threading,time
        client,server,c,s,left,right,binding=self.channels();one=b'A'*133128;two=b'B'*133128
        left.send(3,one,deadline=time.monotonic()+3)
        done=threading.Event();errors=[]
        def send():
            try:left.send(3,two,deadline=time.monotonic()+4)
            except Exception as exc:errors.append(exc)
            finally:done.set()
        t=threading.Thread(target=send);t.start()
        self.assertFalse(done.wait(.05),'second transfer must stop behind unconsumed complete message')
        c.send(b'control-progress','control');self.assertEqual(s.receive().payload,b'control-progress')
        self.assertEqual(right.receive().payload,one);self.assertEqual(right.receive().payload,two)
        t.join(4);self.assertFalse(t.is_alive());self.assertEqual(errors,[])

    def test_actual_node_budget_blocks_fragment_writes(self):
        import time
        client,server,c,s,left,right,binding=self.channels()
        left.send(3,b'warm');self.assertEqual(right.receive().payload,b'warm')
        with client.budget.transaction() as con:fixed=con.execute('SELECT last_ms FROM meta WHERE id=1').fetchone()[0]/1000
        client.budget.clock=lambda:fixed  # Explicit isolated-clock seam; actual debit/store/socket are real.
        for size in (1048576,65536,4096,256,16,1):
            while client.budget.try_take('tx','LS5','control',size):pass
        before=client.budget.counters()['tx']
        with self.assertRaisesRegex(mux.MuxError,'UNKNOWN'):left.send(3,b'no allowance',deadline=time.monotonic()+.1)
        self.assertEqual(client.budget.counters()['tx'],before)
        with self.assertRaises(mux.MuxError):right.receive(deadline=time.monotonic()+1)

    def test_new_transport_and_stream_attempt_reject_old_fragments(self):
        import time
        client,server,c,s,left,right,old_binding=self.channels();old_nonce=c.nonce
        left.close();right.close()
        for mode in ('old_session','old_attempt'):
            client,server,c,s,left,right,binding=self.channels()
            bad_binding=binding if mode=='old_session' else mux.MuxBinding(binding.connection_id,binding.epoch,old_binding.stream_attempt_id,binding.profile_sha256)
            nonce=old_nonce if mode=='old_session' else c.nonce
            raw=mux.encode_fragment(bad_binding,nonce,str(uuid.uuid4()),3,1,0,hashlib.sha256(b'x').digest(),b'x')
            c.send_mux_fragment(raw,deadline=time.monotonic()+2)
            with self.assertRaisesRegex(mux.MuxError,'BINDING'):right.receive(deadline=time.monotonic()+2)
            self.assertEqual(server.memory.used,0)


    def test_explicit_completed_transfer_replay_charged_without_transport_exactly_once(self):
        import time
        client,server,c,s,left,right,binding=self.channels()
        payload=b'explicit-replay';transfer=str(uuid.uuid4())
        raw=mux.encode_fragment(binding,c.nonce,transfer,3,len(payload),0,hashlib.sha256(payload).digest(),payload)
        for _ in range(2):
            beforetx=client.budget.counters()['tx'];beforerx=server.budget.counters()['rx']
            c.send_mux_fragment(raw,deadline=time.monotonic()+2)
            message=right.receive(deadline=time.monotonic()+2)
            self.assertEqual((message.transfer_id,message.payload),(transfer,payload))
            self.assertGreater(client.budget.counters()['tx']-beforetx,len(raw))
            self.assertGreater(server.budget.counters()['rx']-beforerx,len(raw))


    def test_hash_terminal_cause_survives_reader_receive_interleaving(self):
        import threading,time
        from unittest.mock import patch
        client,server,c,s,left,right,binding=self.channels()
        failed=threading.Event();resume=threading.Event();original=right._abort
        def pause_reader_abort(reason):
            if reason=='MUX_MESSAGE_HASH_REJECTED' and threading.current_thread() is right.thread:
                failed.set()
                if not resume.wait(3):raise AssertionError('test synchronization release missing')
            return original(reason)
        try:
            with patch.object(right,'_abort',side_effect=pause_reader_abort):
                payload=b'x'*133128;transfer=str(uuid.uuid4())
                for i in range((len(payload)+mux.CHUNK_SIZE-1)//mux.CHUNK_SIZE):
                    chunk=payload[i*mux.CHUNK_SIZE:(i+1)*mux.CHUNK_SIZE]
                    c.send_mux_fragment(mux.encode_fragment(binding,c.nonce,transfer,3,len(payload),i,b'0'*32,chunk),deadline=time.monotonic()+2)
                self.assertTrue(failed.wait(2),'reader must reach the actual hash failure')
                try:
                    with self.assertRaisesRegex(mux.MuxError,'MUX_MESSAGE_HASH_REJECTED'):
                        right.receive(deadline=time.monotonic()+1)
                finally:
                    resume.set();right.thread.join(2)
                self.assertEqual(right.error,'MUX_MESSAGE_HASH_REJECTED')
                self.assertEqual(server.memory.used,0)
        finally:resume.set()


if __name__=='__main__':unittest.main()
