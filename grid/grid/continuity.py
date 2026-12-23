import time

class SequenceGuard:
    """Tracks exchange sequence continuity and forces resnapshot after a detected gap."""
    def __init__(self):
        self.last_seq=None
        self.last_update=None
        self.valid=False
        self.gaps=0

    def snapshot(self,seq=None,update_id=None):
        seq=_int(seq); update_id=_int(update_id)
        if seq is None or update_id is None or seq<0 or update_id<0:
            self.valid=False
            self.last_seq=None
            self.last_update=None
            return False
        # Replayed snapshots must not roll back an already valid book.
        # Bybit update_id=1 explicitly signals a book/service restart.
        if self.valid and update_id!=1 and (
            (self.last_seq is not None and seq<=self.last_seq)
            or (self.last_update is not None and update_id<=self.last_update)
        ):
            return False
        self.last_seq=seq
        self.last_update=update_id
        self.valid=True
        return True

    def is_stale_delta(self,seq=None,update_id=None):
        """True only when a complete, valid delta is an older replay."""
        seq=_int(seq); update_id=_int(update_id)
        return (
            self.valid
            and seq is not None and update_id is not None
            and seq>=0 and update_id>=0
            and self.last_seq is not None and self.last_update is not None
            and seq<=self.last_seq and update_id<=self.last_update
        )

    def delta(self,seq=None,update_id=None):
        seq=_int(seq); update_id=_int(update_id)
        if not self.valid:
            return False
        if seq is None or update_id is None or seq<0 or update_id<0:
            self.valid=False; self.gaps+=1
            return False
        # Bybit cross-sequence is global across orderbook levels and symbols:
        # it must increase, but consecutive values are not guaranteed here.
        # A jump alone does not prove a missing per-symbol delta.
        if seq is not None and self.last_seq is not None and seq<=self.last_seq:
            self.valid=False; self.gaps+=1
            return False
        if update_id is not None and self.last_update is not None and update_id<=self.last_update:
            self.valid=False; self.gaps+=1
            return False
        self.last_seq=seq if seq is not None else self.last_seq
        self.last_update=update_id if update_id is not None else self.last_update
        return True

def _int(v):
    # Sequence/update IDs are exact integers; truncating floats or accepting
    # booleans could silently advance the guard with fabricated metadata.
    if isinstance(v,bool):
        return None
    if isinstance(v,int):
        return v
    if isinstance(v,str) and v.isascii() and v.isdecimal():
        try:
            return int(v)
        except ValueError:
            return None
    return None

class TradeContinuity:
    """Public trades have no guaranteed contiguous sequence; track observability, not fake completeness."""
    def __init__(self,gap_ms=5000):
        self.gap_ms=int(gap_ms); self.last_ts=None; self.reconnects=0; self.suspect_gaps=0

    def reconnect(self):
        self.reconnects+=1

    def observe(self,ts_ms):
        ts=_int(ts_ms)
        if ts is None or ts<=0:
            # Invalid exchange timestamps must not advance the high-water mark
            # to local wall time and fabricate a missing-trades alert.
            return False
        # Late/out-of-order trades are not a new observation window.
        # Compare only advancing timestamps with the previous high-water mark.
        suspect=self.last_ts is not None and ts>self.last_ts and ts-self.last_ts>self.gap_ms
        if suspect: self.suspect_gaps+=1
        self.last_ts=ts if self.last_ts is None else max(ts,self.last_ts)
        return suspect


class TradeCapture:
    """Local capture continuity of one public-trade subscription.

    A capture *segment* starts once the subscription is confirmed and raw
    batches are persisted. Every persisted batch carries the segment id and a
    contiguous sequence number; ``public_trade_capture`` markers repeat the
    last number while the stream is quiet. A reader can therefore prove that no
    persisted batch of the segment is missing and that capture never went silent.
    Any locally dropped frame, late trade or reconnect ends the segment.

    This attests the collector's own capture, not that the exchange delivered
    every execution: the public trade feed has no per-symbol sequence.
    """
    HEARTBEAT_MS=5000

    def __init__(self,node_id):
        self.node_id=str(node_id or 'unknown');self.segment=None
        self.seq=0;self.opened_ms=None;self.last_marker_ms=None

    @property
    def open(self):return self.segment is not None

    def _marker(self,now_ms,state,reason=None):
        self.last_marker_ms=now_ms
        value={'segment':self.segment,'seq':self.seq,'opened_ms':self.opened_ms,
               'alive_ms':now_ms,'state':state,'node':self.node_id}
        if reason is not None:value['reason']=reason
        return value

    def start(self,now_ms):
        import uuid
        self.segment=uuid.uuid4().hex;self.seq=0;self.opened_ms=int(now_ms)
        return self._marker(int(now_ms),'OPEN')

    def due(self,now_ms):
        return self.open and now_ms-self.last_marker_ms>=self.HEARTBEAT_MS

    def heartbeat(self,now_ms):return self._marker(int(now_ms),'OPEN')

    def batch(self):
        """Capture fields for the next batch; ``commit`` only after it is stored."""
        return {'segment':self.segment,'seq':self.seq+1,'opened_ms':self.opened_ms}

    def commit(self):self.seq+=1

    def broken(self,now_ms,reason):
        marker=self._marker(int(now_ms),'BROKEN',reason)
        self.segment=None;self.opened_ms=None
        return marker

    def close(self):self.segment=None;self.opened_ms=None
