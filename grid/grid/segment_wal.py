import asyncio, collections, json, os, pathlib, re, time, zlib

_SEGMENT_NAME=re.compile(r"^wal-(\d+)\.seg$")

class SegmentWAL:
    """Bounded append-only crash-recovery WAL for pending DB writes."""
    def __init__(self,root,max_bytes=2*1024**3,segment_bytes=16*1024**2):
        self.root=pathlib.Path(root); self.root.mkdir(parents=True,exist_ok=True)
        self.max_bytes=int(max_bytes); self.segment_bytes=int(segment_bytes)
        self.checkpoint=self.root/"checkpoint"
        self.checkpoint_backup=self.root/"checkpoint.bak"
        self._lock=asyncio.Lock()
        self._append_faulted=False
        self._repair_trailing_partial()
        self._cleanup_staging_files()
        self._parsed_records=0
        self._load_index()

    def _segments(self):
        return sorted(self.root.glob("wal-*.seg"))

    def _repair_trailing_partial(self):
        # A power loss can leave the active segment without its final newline.
        # Appending to those torn bytes would corrupt the next valid record too.
        segs=self._segments()
        if not segs:return
        p=segs[-1]
        try:
            with open(p,"rb+") as f:
                # Only the final line can be torn. Avoid loading an entire
                # multi-megabyte segment into RAM during startup.
                f.seek(0,os.SEEK_END)
                end=f.tell()
                if not end:return
                f.seek(end-1)
                if f.read(1)==b"\n":return
                block_size=65536
                cursor=end
                cut=-1
                while cursor>0:
                    start=max(0,cursor-block_size)
                    f.seek(start)
                    block=f.read(cursor-start)
                    idx=block.rfind(b"\n")
                    if idx>=0:
                        cut=start+idx
                        break
                    cursor=start
                f.seek(cut+1)
                tail=f.read(end-cut-1)
                # A complete final JSON record is valid even without a newline
                # (tests/import tools may create one). Only truncate a tail that
                # cannot be parsed and CRC-validated as a full WAL record.
                try:
                    obj=json.loads(tail)
                    body=json.dumps(obj["payload"],separators=(",",":"),ensure_ascii=False).encode("utf-8")
                    valid=(type(obj["crc32"]) is int and type(obj["id"]) is int
                           and obj["id"]>=0 and (zlib.crc32(body)&0xffffffff)==obj["crc32"])
                except (ValueError,KeyError,TypeError,json.JSONDecodeError):
                    valid=False
                if valid:
                    # Normalize a valid unterminated record before the next
                    # append; otherwise two JSON objects would share one line.
                    f.seek(0,os.SEEK_END)
                    f.write(bytes([10]))
                    f.flush();os.fsync(f.fileno())
                    return
                f.truncate(0 if cut<0 else cut+1)
                f.flush();os.fsync(f.fileno())
        except OSError as exc:
            # Startup must not continue if a damaged active segment cannot
            # be inspected or repaired: appending would risk losing WAL data.
            raise RuntimeError(f"cannot inspect or repair WAL tail in {p}") from exc

    def _cleanup_staging_files(self):
        for name in ("checkpoint.next","checkpoint.backup.next"):
            try:(self.root/name).unlink()
            except FileNotFoundError:pass
            except OSError:pass

    def _load_index(self):
        """Build the in-memory index with one validated scan at open time.

        ACK and append then work from this index in O(1) amortized time
        instead of re-parsing (and CRC-checking) the whole backlog. Files are
        still fully validated here, so a corrupt or unreadable segment blocks
        startup exactly as before.
        """
        checkpoint=self._checkpoint_id()
        segments={}
        for p in self._segments():
            try:size=p.stat().st_size
            except OSError as exc:
                raise RuntimeError(f"cannot read WAL segment {p}") from exc
            segments[p]=[p,0,size]
        high=checkpoint
        # Pending IDs in file order as contiguous [first,last] runs. Normally a
        # single run; a lost record splits it, which ACK must never cross.
        runs=collections.deque()
        for p,rid,_ in self._iter_records():
            entry=segments.setdefault(p,[p,0,0])
            if rid>entry[1]:entry[1]=rid
            high=max(high,rid)
            if rid<=checkpoint:continue
            if runs and runs[-1][1]+1==rid:runs[-1][1]=rid
            else:runs.append([rid,rid])
        self._checkpoint_value=checkpoint
        self._pending_runs=runs
        self._segment_index=collections.deque(segments[p] for p in sorted(segments))
        self._bytes=sum(entry[2] for entry in self._segment_index)
        self._next_id=high+1

    def _read_checkpoint(self,path):
        try:
            raw=path.read_text(encoding="ascii").strip()
            # A torn write can leave a valid-looking integer prefix. A
            # checkpoint is accepted only if the whole file is a single
            # canonical decimal number, with no leading/trailing junk.
            if not raw or not raw.isascii() or not raw.isdecimal():
                return None
            value=int(raw)
            return value if value>=0 else None
        except (OSError,ValueError,UnicodeError):
            return None

    def _checkpoint_id(self):
        # Keep a second durable generation. A torn/corrupt primary checkpoint
        # must not force replay of the entire historical WAL after a power loss.
        primary=self._read_checkpoint(self.checkpoint)
        backup=self._read_checkpoint(self.checkpoint_backup)
        values=[x for x in (primary,backup) if x is not None]
        return max(values) if values else 0

    def bytes_used(self):
        return int(self._bytes)

    def ratio(self):
        return min(1.0,self.bytes_used()/max(1,self.max_bytes))

    def _active(self):
        """Return the index entry of the segment the next record goes to."""
        if self._segment_index:
            entry=self._segment_index[-1]
            if entry[2]<self.segment_bytes:return entry
            match=_SEGMENT_NAME.match(entry[0].name)
            floor=int(match.group(1))+1 if match else 0
        else:
            floor=0
        # Names must keep sorting after existing segments even if the wall
        # clock steps backwards; recovery order is lexicographic.
        p=self.root/f"wal-{max(time.time_ns(),floor):020d}.seg"
        return [p,0,0]

    async def append(self,payload):
        async with self._lock:
            if self._append_faulted:
                raise RuntimeError("WAL append outcome uncertain; fresh owner recovery required")
            body=json.dumps(payload,separators=(",",":"),ensure_ascii=False).encode("utf-8")
            rid=self._next_id
            record=json.dumps({"id":rid,"crc32":zlib.crc32(body)&0xffffffff,"payload":payload},
                              separators=(",",":"),ensure_ascii=False).encode("utf-8")+b"\n"
            if self.bytes_used()+len(record)>self.max_bytes:
                raise BufferError("Grid WAL capacity exceeded")
            entry=self._active()
            p=entry[0]
            is_new=not self._segment_index or self._segment_index[-1] is not entry
            try:
                with open(p,"ab") as f:
                    written=f.write(record)
                    if type(written) is not int or written!=len(record):
                        raise OSError("short WAL append")
                    f.flush(); os.fsync(f.fileno())
            except BaseException:
                # Bytes may already exist even when write/flush/fsync/close
                # reports failure. Never reuse this ID in the same owner.
                # Only fresh recovery may inspect/repair the uncertain tail.
                self._append_faulted=True
                # Keep capacity accounting honest for whatever reached disk.
                try:
                    size=p.stat().st_size
                    if is_new:
                        entry[1]=rid
                        self._segment_index.append(entry)
                    self._bytes+=max(0,size-entry[2]); entry[2]=size
                except OSError:
                    pass
                raise
            if is_new:self._segment_index.append(entry)
            entry[1]=rid; entry[2]+=len(record); self._bytes+=len(record)
            runs=self._pending_runs
            if runs and runs[-1][1]+1==rid:runs[-1][1]=rid
            else:runs.append([rid,rid])
            self._next_id+=1
            return rid

    def _iter_records(self):
        for p in self._segments():
            try:
                with open(p,"rb") as f:
                    for raw in f:
                        self._parsed_records+=1
                        try:
                            obj=json.loads(raw)
                            body=json.dumps(obj["payload"],separators=(",",":"),ensure_ascii=False).encode("utf-8")
                            crc=obj["crc32"]
                            rid=obj["id"]
                            if type(crc) is not int or not 0<=crc<=0xffffffff:
                                raise ValueError("invalid WAL CRC field")
                            if type(rid) is not int or rid<0:
                                raise ValueError("invalid WAL record id")
                            if (zlib.crc32(body)&0xffffffff)!=crc:
                                raise ValueError("WAL CRC mismatch")
                            yield p,rid,obj["payload"]
                        except (ValueError,KeyError,TypeError,UnicodeError) as exc:
                            # Silently skipping a corrupted middle record lets
                            # a later ACK advance past permanently lost data.
                            raise RuntimeError(f"corrupt WAL record in {p}") from exc
            except OSError as exc:
                # An unreadable segment is not an empty segment. Skipping it
                # can let recovery ACK records after a missing WAL range.
                raise RuntimeError(f"cannot read WAL segment {p}") from exc

    def iter_recover(self):
        """Stream pending records so a large outage backlog is never materialized in RAM."""
        checkpoint=self._checkpoint_id()
        for _,rid,payload in self._iter_records():
            if rid>checkpoint:
                yield rid,payload

    def recover(self):
        # Compatibility helper for small callers/tests. Runtime replay must use iter_recover().
        return list(self.iter_recover())

    async def ack(self,record_id):
        await self.ack_batch((record_id,))

    async def ack_batch(self,record_ids):
        """Publish a checkpoint for a durably written, contiguous oldest prefix."""
        async with self._lock:
            # A checkpoint beyond the last allocated record would cause future
            # WAL entries to be skipped during crash recovery.
            if not record_ids or any(not isinstance(rid,int) or isinstance(rid,bool)
                                     or rid<0 or rid>=self._next_id for rid in record_ids):
                raise ValueError("WAL ACK id is outside the allocated record range")
            first,record_id=record_ids[0],record_ids[-1]
            if any(rid!=first+offset for offset,rid in enumerate(record_ids)):
                raise ValueError("WAL ACK cannot cross a missing record id")
            current=self._checkpoint_value
            if record_id<=current: return
            # Missing IDs after the checkpoint indicate a lost WAL record.
            # Refuse to checkpoint across that gap even if later rows exist.
            if first>current+1:
                raise ValueError("WAL ACK cannot cross a missing record id")
            # A caller must not ACK past an earlier pending record: doing so
            # would make that earlier write unrecoverable after a crash.
            runs=self._pending_runs
            if not runs or runs[0][0]!=current+1:
                raise ValueError("WAL ACK must target the oldest pending record")
            if record_id>runs[0][1]:
                raise ValueError("WAL ACK cannot cross a missing record id")
            tmp=self.root/"checkpoint.next"
            with open(tmp,"w",encoding="ascii") as f:
                f.write(str(record_id)); f.flush(); os.fsync(f.fileno())
            # Preserve the previous known-good generation before publishing the
            # new primary. Recovery chooses the highest valid generation.
            previous=self._read_checkpoint(self.checkpoint)
            if previous is not None:
                backup_tmp=self.root/"checkpoint.backup.next"
                try:
                    with open(backup_tmp,"w",encoding="ascii") as f:
                        f.write(str(previous)); f.flush(); os.fsync(f.fileno())
                    os.replace(backup_tmp,self.checkpoint_backup)
                except OSError:
                    try: backup_tmp.unlink()
                    except OSError: pass
            os.replace(tmp,self.checkpoint)
            self._checkpoint_value=record_id
            # Drop the acknowledged id (and any stale duplicates of it).
            while runs and runs[0][0]<=record_id:
                if runs[0][1]<=record_id:runs.popleft()
                else:runs[0][0]=record_id+1
            # Durable complete-prefix ACKs remain safe, but do not inspect or
            # compact an uncertain append tail until a fresh owner recovers it.
            if not self._append_faulted:self._compact(record_id)

    def _compact(self,checkpoint):
        # Only whole, fully acknowledged, non-active segments are removed, and
        # only from the front: IDs grow monotonically across segments.
        index=self._segment_index
        while len(index)>1 and index[0][1]<=checkpoint:
            p,_,size=index[0]
            try:p.unlink()
            except FileNotFoundError:pass
            except OSError:
                # e.g. a reader still holds it open on Windows; retry on a
                # later ACK rather than forgetting the file.
                return
            index.popleft()
            self._bytes-=size
