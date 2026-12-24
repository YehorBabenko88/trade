"""Post-handshake duplex I/O with one serialized SSL-object owner.

OpenSSL objects must not be used concurrently without locking:
https://docs.openssl.org/3.0/man7/openssl-threads/
Readiness waits occur outside the lock; a waiting reader cannot prevent writes.
Certificate validation, peer admission, framing and budgets remain with callers.
"""
import select
import socket
import ssl
import threading
import time

class SerializedDuplexSocket:
    def __init__(self,raw):
        self.raw=raw;self.lock=threading.Lock();self.local=threading.local();self.closed=False
        raw.setblocking(False)
    def settimeout(self,value):self.local.timeout=value
    def gettimeout(self):return getattr(self.local,'timeout',.25)
    def _call(self,operation,value):
        timeout=self.gettimeout()
        deadline=time.monotonic()+(.25 if timeout is None else timeout)
        while True:
            want_read=operation=='recv'
            try:
                with self.lock:
                    if self.closed:raise OSError('socket closed')
                    return getattr(self.raw,operation)(value)
            except ssl.SSLWantReadError:want_read=True
            except ssl.SSLWantWriteError:want_read=False
            except (BlockingIOError,InterruptedError):pass
            remaining=deadline-time.monotonic()
            if remaining<=0:raise socket.timeout('duplex I/O deadline')
            try:
                readable,writable,_=select.select([self.raw] if want_read else [],[] if want_read else [self.raw],[],remaining)
            except ValueError as exc:raise OSError('socket closed') from exc
            if not readable and not writable:raise socket.timeout('duplex I/O deadline')
    def recv(self,n):return self._call('recv',n)
    def send(self,value):return self._call('send',value)
    def sendall(self,value):
        previous=self.gettimeout();deadline=time.monotonic()+(.25 if previous is None else previous)
        view=memoryview(value);offset=0
        try:
            while offset<len(view):
                left=deadline-time.monotonic()
                if left<=0:raise socket.timeout('duplex I/O deadline')
                self.settimeout(left);sent=self.send(view[offset:])
                if sent<=0:raise OSError('socket disconnected')
                offset+=sent
        finally:self.settimeout(previous)
    def shutdown(self,how):
        with self.lock:self.raw.shutdown(how)
    def close(self):
        with self.lock:
            self.closed=True;self.raw.close()
    def __getattr__(self,key):return getattr(self.raw,key)
