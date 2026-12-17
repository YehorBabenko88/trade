"""Descriptor retirement after a deferred close (UNI E r100, integrated r101).

A close that cannot take a channel's writer lock in time, or that finds the
channel reader not started yet, must keep the descriptor open AND remain
retryable: a later external close, or transport shutdown, must retire it
exactly once. Before E r100 the first close set ``closed`` and every later
close returned immediately, leaving the descriptor open; an unstarted reader
made close raise ``RuntimeError: cannot join thread before it is started``.

Uses the original close-only fixture shape (object.__new__ Connection) with
real socket pairs, and fails on any unhandled worker-thread exception.
"""
import socket
import threading
import unittest

from unified_system.lan_transport import Connection, LanTransport, TransportError
from test_lan_transport_close_fd_reuse import _BlockingSocket, _connection


class _ThreadErrors:
    def __enter__(self):
        self.errors = []
        self.previous = threading.excepthook

        def hook(args):
            self.errors.append(args.exc_value)
            self.previous(args)
        threading.excepthook = hook
        return self

    def __exit__(self, *exc):
        threading.excepthook = self.previous
        return False


class DeferredDescriptorRetryTests(unittest.TestCase):
    def pair(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        return a, b

    def test_writer_lock_timeout_keeps_descriptor_then_external_retry_retires_it(self):
        a, _ = self.pair()
        c = _connection({'control': a})
        with _ThreadErrors() as guard:
            c.locks['control'].acquire()
            try:
                c.close()
                self.assertTrue(c.closed)
                self.assertNotEqual(a.fileno(), -1)   # deferred, not freed under a writer
            finally:
                c.locks['control'].release()
            c.close()
            self.assertEqual(a.fileno(), -1)
        self.assertEqual(guard.errors, [])

    def test_unstarted_reader_is_not_joined_and_descriptor_is_retired_later(self):
        a, _ = self.pair()
        c = _connection({'control': a})
        reader = threading.Thread(target=lambda: None, daemon=True)
        c.readers = {'control': reader}
        with _ThreadErrors() as guard:
            c.close()                                  # must not raise RuntimeError
            self.assertNotEqual(a.fileno(), -1)
            reader.start()
            reader.join(5)
            c.close()
            self.assertEqual(a.fileno(), -1)
        self.assertEqual(guard.errors, [])

    def test_transport_shutdown_reports_pending_descriptor_then_retires_it(self):
        a, _ = self.pair()
        c = _connection({'control': a})
        c.threads = []
        t = object.__new__(LanTransport)
        t.listener = None
        t.connections = {'peer': c}
        with _ThreadErrors() as guard:
            c.locks['control'].acquire()
            try:
                with self.assertRaisesRegex(TransportError, 'SHUTDOWN_DEADLINE'):
                    t.close()
                self.assertNotEqual(a.fileno(), -1)
            finally:
                c.locks['control'].release()
            t.close()
            self.assertEqual(a.fileno(), -1)
        self.assertEqual(guard.errors, [])

    def test_concurrent_external_closes_shut_down_and_close_once(self):
        events = []
        sock = _BlockingSocket(events, threading.Event(), threading.Event())
        c = _connection({'control': sock})
        start = threading.Barrier(8)
        failures = []

        def closer():
            try:
                start.wait(5)
                c.close()
            except BaseException as exc:
                failures.append(exc)
        with _ThreadErrors() as guard:
            workers = [threading.Thread(target=closer) for _ in range(8)]
            for w in workers:
                w.start()
            for w in workers:
                w.join(10)
            self.assertFalse(any(w.is_alive() for w in workers))
        self.assertEqual(failures, [])
        self.assertEqual(guard.errors, [])
        self.assertEqual(events.count('shutdown'), 1)
        self.assertEqual(events.count('close'), 1)


if __name__ == '__main__':
    unittest.main()
