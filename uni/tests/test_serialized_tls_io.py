import importlib.util,socket,threading,time,unittest

def adapter():
    assert importlib.util.find_spec('unified_system.tls_io') is not None,'missing serialized duplex I/O'
    from unified_system.tls_io import SerializedDuplexSocket
    return SerializedDuplexSocket

class SerializedIOTests(unittest.TestCase):
    def test_sendall_handles_short_writes_through_the_serialized_path(self):
        class ShortWriter:
            def __init__(self):self.received=bytearray()
            def setblocking(self,value):pass
            def send(self,value):self.received.extend(value[:2]);return min(2,len(value))
        raw=ShortWriter();wrapped=adapter()(raw)
        wrapped.sendall(b'abcdef')
        self.assertEqual(raw.received,b'abcdef')
    def test_waiting_reader_does_not_block_writer_or_extend_timeout(self):
        left,right=socket.socketpair();wrapped=adapter()(left);wrapped.settimeout(.15)
        received=[]
        def reader():
            try:wrapped.recv(1)
            except socket.timeout:received.append('timeout')
        thread=threading.Thread(target=reader);thread.start()
        try:
            self.assertEqual(wrapped.send(b'x'),1)
            self.assertEqual(right.recv(1),b'x')
            thread.join(1);self.assertFalse(thread.is_alive());self.assertEqual(received,['timeout'])
        finally:wrapped.close();right.close();thread.join(1)
    def test_ssl_object_operations_never_overlap(self):
        class Instrumented:
            def __init__(self):self.active=0;self.peak=0
            def setblocking(self,value):pass
            def operation(self,value):
                self.active+=1;self.peak=max(self.peak,self.active)
                time.sleep(.01);self.active-=1;return value
            def recv(self,n):return self.operation(b'x')
            def send(self,b):return self.operation(len(b))
        raw=Instrumented();wrapped=adapter()(raw)
        threads=[threading.Thread(target=lambda:wrapped.recv(1)),threading.Thread(target=lambda:wrapped.send(b'x'))]
        for t in threads:t.start()
        for t in threads:t.join(1)
        self.assertEqual(raw.peak,1)
