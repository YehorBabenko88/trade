"""One wall-clock budget for headers and the entire bounded response body."""
import socket
import threading

def exchange(conn,method,target,*,timeout,max_bytes,body=None,headers=None):
    expired=threading.Event()
    transport=[None]
    def abort():
        expired.set()
        peer=transport[0] if transport[0] is not None else conn.sock
        if peer is not None:
            try:peer.shutdown(socket.SHUT_RDWR)
            except OSError:pass
    timer=threading.Timer(timeout,abort);timer.daemon=True;timer.start()
    try:
        conn.request(method,target,body=body,headers=headers or {})
        # getresponse may detach a Connection: close socket; retain its owner
        # so the deadline can interrupt a blocked body read as well as headers.
        transport[0]=conn.sock
        response=conn.getresponse()
        raw=response.read(max_bytes+1)
        if expired.is_set():raise TimeoutError('overall HTTP deadline exceeded')
        return response,raw
    finally:timer.cancel()
