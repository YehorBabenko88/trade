"""Connection.close must not release a socket descriptor under an active writer.

OpenSSL keeps the raw descriptor number. If close() frees it while a writer is
inside sock.send, the operating system can hand the same number to a new file
and the pending TLS record is written into that file (observed in CI: a TLS
application-data record inside a node budget SQLite file).
"""
import threading
import unittest
from collections import deque

from unified_system.lan_transport import Connection


class _Memory:
    def release(self, size):
        pass


class _Owner:
    memory = _Memory()


class _BlockingSocket:
    def __init__(self, events, in_send, release):
        self.events, self.in_send, self.release = events, in_send, release

    def send(self, data):
        self.events.append('send-start')
        self.in_send.set()
        self.release.wait(5)
        self.events.append('send-end')
        return len(data)

    def shutdown(self, how):
        self.events.append('shutdown')

    def close(self):
        self.events.append('close')


def _connection(channels):
    c = object.__new__(Connection)
    c.owner = _Owner()
    c.channels = channels
    c.locks = {k: threading.Lock() for k in channels}
    c.cv = threading.Condition(threading.RLock())
    c.closed = False
    c.error = None
    c.closed_event = threading.Event()
    c.outgoing = deque()
    c.incoming = deque()
    c.queued_bytes = c.reserved = c.control_held = 0
    return c


class CloseDuringSendTests(unittest.TestCase):
    def test_descriptor_is_not_closed_while_writer_is_inside_send(self):
        events = []
        in_send, release = threading.Event(), threading.Event()
        sock = _BlockingSocket(events, in_send, release)
        c = _connection({'control': sock})

        def writer():
            with c.locks['control']:
                sock.send(b'tls-record')

        w = threading.Thread(target=writer)
        w.start()
        self.assertTrue(in_send.wait(5))
        closer = threading.Thread(target=c.close)
        closer.start()
        closer.join(0.3)
        # shutdown is immediate; the descriptor must still be open mid-send.
        self.assertIn('shutdown', events)
        self.assertNotIn('close', events)
        release.set()
        w.join(5)
        closer.join(5)
        self.assertFalse(closer.is_alive())
        self.assertLess(events.index('send-end'), events.index('close'))
        self.assertTrue(c.closed)

    def test_descriptor_is_not_closed_while_reader_is_inside_recv(self):
        events = []
        in_recv, release = threading.Event(), threading.Event()
        sock = _BlockingSocket(events, threading.Event(), threading.Event())
        c = _connection({'control': sock})

        def reader():
            events.append('recv-start')
            in_recv.set()
            release.wait(5)
            events.append('recv-end')

        r = threading.Thread(target=reader)
        c.readers = {'control': r}
        r.start()
        self.assertTrue(in_recv.wait(5))
        closer = threading.Thread(target=c.close)
        closer.start()
        closer.join(0.3)
        self.assertIn('shutdown', events)
        self.assertNotIn('close', events)
        release.set()
        r.join(5)
        closer.join(5)
        self.assertFalse(closer.is_alive())
        self.assertLess(events.index('recv-end'), events.index('close'))

    def test_close_from_the_reader_itself_does_not_wait_for_itself(self):
        events = []
        sock = _BlockingSocket(events, threading.Event(), threading.Event())
        c = _connection({'control': sock})
        done = threading.Event()

        def reader():
            c.close()
            done.set()

        r = threading.Thread(target=reader)
        c.readers = {'control': r}
        r.start()
        self.assertTrue(done.wait(2))
        self.assertEqual(events.count('close'), 1)

    def test_close_without_active_writer_closes_every_channel(self):
        events = []
        socks = {name: _BlockingSocket(events, threading.Event(), threading.Event())
                 for name in ('control', 'data')}
        c = _connection(socks)
        c.close()
        self.assertEqual(events.count('shutdown'), 2)
        self.assertEqual(events.count('close'), 2)
        c.close()
        self.assertEqual(events.count('close'), 2)


if __name__ == '__main__':
    unittest.main()
