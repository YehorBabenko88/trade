"""Long-term storage of live market events in compressed blocks.

``market_events`` holds every live micro event: order book snapshots (every
``microstructure_snapshot_ms``, top 50 levels per side), walls, the 250 ms
trade tape, public trade batches, tickers. Retention deletes it after
``retention_market_events_days`` (7), so the live order book history used to be
one week long. This module keeps it far longer:

1. **Blocks** (``market_event_blocks``): one row per symbol and block window
   (``market_event_block_seconds``, 5 minutes by default) holding every event of
   the window, delta-coded and compressed (``CODEC``). Order book snapshots are
   stored as differences from the previous snapshot of the block (changed and
   removed levels, changed fields); everything else as JSON. Decoding gives back
   exactly the stored events (time to the microsecond, type, source, payload).
   Blocks are kept as long as the disk budget allows: ``prune_blocks`` deletes
   whole oldest UTC days first when the blocks exceed
   ``market_event_block_budget_gb`` or the data disk is at HARD/EMERGENCY.
2. **Minute aggregates** (``orderbook_minute_1m``, ``grid.orderbook_aggregates``):
   depth, spread, imbalance at 0.1/0.5/1 %, depth by price bucket, top 20 levels
   at the close and walls with their outcome. Small; kept
   ``orderbook_aggregate_retention_days`` (10 years).

Deletion of the live rows depends on packing. The packer is a required
``market_events`` consumer (``CONSUMER``); its watermark moves to the end of a
window in the same transaction that writes the window's block and aggregates,
so retention never deletes a row of a window that is not packed. Rows that
arrive late (worker WAL replay) for an already packed window are found by
``ingest_ts`` (BRIN index) and merged into the block; until the late scan has
covered them retention keeps them (``retention_v2.KEEP_SQL``). An interrupted
pass loses nothing: each window is one transaction, and a window that already
has a block is merged (union of events), never duplicated.

``iter_market_events`` / ``iter_orderbook_snapshots`` read a time range back for
Math and backtests: blocks first, then the live rows past the watermark.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import multiprocessing
import os
import time
import zlib
from datetime import datetime, timedelta, timezone

from .control_state import set_consumer_watermarks
from .orderbook_aggregates import infer_tick, minute_aggregates
from .retention_v2 import register_consumer
from .runtime_gate import market_work_allowed

log = logging.getLogger("market_event_blocks")

DATASET = "market_events"
CONSUMER = "event_block_pack"
LOCK_KEY = 0x4D45424B  # one packing pass at a time across the fleet ("MEBK")
CODEC = "mevb1+zlib9"
BOOK_TYPE = "orderbook_snapshot"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
US = timedelta(microseconds=1)
# Inserting transactions are short (30 s command timeout); a row whose
# transaction started up to this long before a pass began is still rescanned.
LATE_MARGIN = timedelta(minutes=10)
PASS_WINDOWS = 2000  # windows per pass; a full pass is followed by the next at once
LATE_WINDOWS = 5000
PAUSED_POLL_SECONDS = 60
WINDOW_TIMEOUT = 300
DISK_PRESSURE = ("HARD", "EMERGENCY")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS market_event_blocks(
    symbol text NOT NULL, block_start timestamptz NOT NULL, block_seconds integer NOT NULL,
    first_ts timestamptz NOT NULL, last_ts timestamptz NOT NULL,
    events integer NOT NULL, orderbook_snapshots integer NOT NULL,
    codec text NOT NULL, raw_bytes bigint NOT NULL, packed_bytes integer NOT NULL,
    sha256 text NOT NULL, payload bytea NOT NULL,
    packed_at timestamptz NOT NULL DEFAULT now(), merges integer NOT NULL DEFAULT 0,
    PRIMARY KEY(symbol,block_start))""",
    # Already compressed: no second compression attempt, stored out of line.
    "ALTER TABLE market_event_blocks ALTER COLUMN payload SET STORAGE EXTERNAL",
    "CREATE INDEX IF NOT EXISTS market_event_blocks_start_brin ON market_event_blocks USING brin(block_start)",
    # Budget ledger: one row per (day, symbol), updated with every block write.
    """CREATE TABLE IF NOT EXISTS market_event_block_days(
    day date NOT NULL, symbol text NOT NULL, blocks integer NOT NULL, events bigint NOT NULL,
    raw_bytes bigint NOT NULL, packed_bytes bigint NOT NULL,
    PRIMARY KEY(day,symbol))""",
    """CREATE TABLE IF NOT EXISTS market_event_pack_state(
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    late_scan_from timestamptz, pruned_through date,
    updated_at timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS orderbook_minute_1m(
    symbol text NOT NULL, ts timestamptz NOT NULL, snapshots integer NOT NULL,
    bucket_size double precision,
    best_bid_close double precision, best_ask_close double precision,
    spread_avg double precision, spread_max double precision, spread_close double precision,
    bid_depth_open double precision, bid_depth_close double precision,
    bid_depth_max double precision, bid_depth_avg double precision,
    ask_depth_open double precision, ask_depth_close double precision,
    ask_depth_max double precision, ask_depth_avg double precision,
    imb_01_avg double precision, imb_01_close double precision,
    imb_05_avg double precision, imb_05_close double precision,
    imb_10_avg double precision, imb_10_close double precision,
    depth_buckets jsonb NOT NULL, top_levels jsonb NOT NULL, walls jsonb NOT NULL,
    PRIMARY KEY(symbol,ts))""",
    "CREATE INDEX IF NOT EXISTS orderbook_minute_1m_ts_brin ON orderbook_minute_1m USING brin(ts)",
    # Late-row scan by arrival time; ingest_ts only grows, so BRIN stays tiny.
    "CREATE INDEX IF NOT EXISTS market_events_ingest_brin ON market_events USING brin(ingest_ts)",
    # No "SET COMPRESSION lz4" on market_events.payload: measured on a day of
    # depth-50 book snapshots lz4 stores 16 % more than the default pglz
    # (docs/DATA-PIPELINE.md); size, not CPU, is what this table is short of.
]

AGG_COLUMNS = (
    "snapshots", "bucket_size", "best_bid_close", "best_ask_close",
    "spread_avg", "spread_max", "spread_close",
    "bid_depth_open", "bid_depth_close", "bid_depth_max", "bid_depth_avg",
    "ask_depth_open", "ask_depth_close", "ask_depth_max", "ask_depth_avg",
    "imb_01_avg", "imb_01_close", "imb_05_avg", "imb_05_close", "imb_10_avg", "imb_10_close",
)
AGG_JSON = ("depth_buckets", "top_levels", "walls")


# ---------------------------------------------------------------- codec
#
# Codec "mevb1" (frozen: a change needs a new version, old blocks must decode):
# events sorted by (time, type, payload), times as microsecond deltas. A book
# snapshot is first made compact: fields that the frozen ``_analyze`` below
# recomputes bit for bit from its own stored levels (best prices, spread, depths,
# imbalance, wall ratios) are dropped and walls keep only their tracker state
# (birth time instead of a growing lifetime). Then it is stored as the change from
# the previous compact snapshot of the block. The whole block is decoded and
# compared before it is stored; when it differs, the block is encoded without the
# compact form, then without deltas (``encode_block``).

DERIVED = ("best_bid", "best_ask", "spread", "bid_depth", "ask_depth", "imbalance")
ELIDED, WALLS = "~e", "~w"  # reserved keys of the compact form
WALL_MULT = 4.0
WALL_KEYS = ("side", "price", "qty", "ratio", "lifetime_ms", "peak_qty", "replenished_qty",
             "depleted_qty", "replenishment_ratio")


def _canon(value):
    """Type-strict, key-order-free text of a JSON value (1 and 1.0 differ)."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False, sort_keys=True)


def _event_key(event):
    return (event["ts_us"], event["event_type"], _canon(event["payload"]))


def _same(a, b):
    return type(a) is type(b) and a == b


def _key(p):
    return (type(p).__name__, p)


NUMBER = (int, float)


def _levels(side):
    if type(side) is not list:
        return False
    for x in side:
        if type(x) is not list or len(x) != 2 or type(x[0]) not in NUMBER or type(x[1]) not in NUMBER:
            return False
    return True


def _analyze(bids, asks):
    """``orderbook.analyze_book`` as of codec mevb1, on already sorted top levels."""
    bid_depth = sum(q for _, q in bids)
    ask_depth = sum(q for _, q in asks)
    total = bid_depth + ask_depth
    best_bid = bids[0][0] if bids else None
    best_ask = asks[0][0] if asks else None
    qs = [q for _, q in bids + asks]
    avg = (sum(qs) / len(qs)) if qs else 0.0
    walls = []
    if avg:
        walls += [("bid", p, q, q / avg) for p, q in bids if q >= avg * WALL_MULT]
        walls += [("ask", p, q, q / avg) for p, q in asks if q >= avg * WALL_MULT]
    return {"best_bid": best_bid, "best_ask": best_ask,
            "spread": (best_ask - best_bid) if best_bid is not None and best_ask is not None else None,
            "bid_depth": bid_depth, "ask_depth": ask_depth,
            "imbalance": (bid_depth - ask_depth) / total if total else 0.0}, walls


def _compact(payload, ts_ms):
    book = payload.get("book")
    if (any(k.startswith("~") for k in payload) or not isinstance(book, dict)
            or set(book) != {"bids", "asks"} or not _levels(book["bids"]) or not _levels(book["asks"])):
        return payload, False
    derived, walls = _analyze(book["bids"], book["asks"])
    out = dict(payload)
    elided = [k for k in DERIVED if k in payload and _same(payload[k], derived[k])]
    for k in elided:
        del out[k]
    if elided:
        out[ELIDED] = elided
    stored = payload.get("walls")
    if (isinstance(stored, list) and len(stored) == len(walls)
            and all(isinstance(w, dict) and tuple(w) == WALL_KEYS for w in stored)):
        compact = []
        for w, (side, p, q, ratio) in zip(stored, walls):
            if not (w["side"] == side and _same(w["price"], p) and _same(w["qty"], q) and _same(w["ratio"], ratio)
                    and type(w["lifetime_ms"]) is int
                    and _same(w["replenishment_ratio"], w["replenished_qty"] / max(float(w["peak_qty"]), 1e-12))):
                break
            compact.append([ts_ms - w["lifetime_ms"], w["peak_qty"], w["replenished_qty"], w["depleted_qty"]])
        else:
            del out["walls"]
            out[WALLS] = compact
    return out, (ELIDED in out or WALLS in out)


def _expand(compact, ts_ms):
    book = compact["book"]
    derived, walls = _analyze(book["bids"], book["asks"])
    out = {k: v for k, v in compact.items() if k not in (ELIDED, WALLS)}
    for k in compact.get(ELIDED, ()):
        out[k] = derived[k]
    if WALLS in compact:
        out["walls"] = [{"side": side, "price": p, "qty": q, "ratio": ratio, "lifetime_ms": ts_ms - born,
                         "peak_qty": peak, "replenished_qty": rep, "depleted_qty": dep,
                         "replenishment_ratio": rep / max(float(peak), 1e-12)}
                        for (side, p, q, ratio), (born, peak, rep, dep) in zip(walls, compact[WALLS])]
    return out


def _side_delta(prev, cur, descending):
    """Changed/removed levels, or None for a side that is not a list of unique levels."""
    if type(prev) is not list or type(cur) is not list:
        return None
    # Shapes are not checked level by level: the block check (and the unhashable
    # or unpacking errors it falls back on) catches anything this cannot rebuild.
    old = {_key(p): q for p, q in prev}
    new = {_key(p): q for p, q in cur}
    if len(old) != len(prev) or len(new) != len(cur):
        return None
    upd = [[p, q] for p, q in cur if _key(p) not in old or not _same(old[_key(p)], q)]
    rem = [p for p, _ in prev if _key(p) not in new]
    return {"u": upd, "r": rem}


def _apply_side(prev, delta, descending):
    levels = {_key(p): [p, q] for p, q in prev}
    for p in delta["r"]:
        levels.pop(_key(p), None)
    for p, q in delta["u"]:
        levels[_key(p)] = [p, q]
    return sorted(levels.values(), key=lambda x: x[0], reverse=descending)


def _book_delta(prev, cur):
    """Delta of one (compact) book payload against the previous one, or None."""
    if not isinstance(prev, dict) or not isinstance(cur, dict):
        return None
    out = {}
    sets = {k: v for k, v in cur.items() if k != "book" and (k not in prev or _canon(prev[k]) != _canon(v))}
    dels = [k for k in prev if k != "book" and k not in cur]
    if sets:
        out["s"] = sets
    if dels:
        out["x"] = dels
    pb, cb = prev.get("book"), cur.get("book")
    if "book" not in cur:
        if "book" in prev:
            out.setdefault("x", []).append("book")
        return out
    if not isinstance(cb, dict) or not isinstance(pb, dict) or set(cb) != {"bids", "asks"} or set(pb) != {"bids", "asks"}:
        out.setdefault("s", {})["book"] = cb
        return out
    for name, key, desc in (("bids", "b", True), ("asks", "a", False)):
        d = _side_delta(pb[name], cb[name], desc)
        out[key] = d if d is not None else {"f": cb[name]}
    return out


def _apply_book(prev, delta):
    cur = {k: v for k, v in prev.items() if k != "book"}
    for k in delta.get("x", ()):
        cur.pop(k, None)
    cur.update(delta.get("s", {}))
    if "b" in delta:
        cur["book"] = {name: (delta[key]["f"] if "f" in delta[key] else _apply_side(prev["book"][name], delta[key], desc))
                       for name, key, desc in (("bids", "b", True), ("asks", "a", False))}
    elif "book" in prev and "book" not in delta.get("s", {}) and "book" not in delta.get("x", ()):
        cur["book"] = prev["book"]
    return cur


def encode_block(start_us, events):
    """``events``: dicts with ts_us, event_type, source, payload.

    Events are deduplicated by (time, type, payload), as the ``market_events``
    identity index does, and sorted. Returns ``(blob, events)``; decoding the
    blob gives exactly those events. The whole block is verified; when the
    compact or delta form does not reproduce it, the block is encoded again
    without them, and a block that still differs raises ValueError."""
    unique = {}
    for e in events:
        unique.setdefault(_event_key(e), e)
    keys = sorted(unique)
    ordered = [unique[k] for k in keys]
    expected = [k + (unique[k].get("source") or "bybit",) for k in keys]
    for compact, delta in ((True, True), (False, True), (False, False)):
        try:
            blob = _encode(start_us, ordered, compact, delta)
            decoded = decode_block(blob)
            if [_event_key(e) + (e["source"],) for e in decoded] == expected:
                return blob, ordered
        except (TypeError, KeyError, ValueError, AttributeError, IndexError):
            pass
        log.warning("block form not reproducible; simpler form used",
                    extra={"event": "event_block_codec_fallback", "component": f"{compact} {delta}"})
    raise ValueError("block round trip mismatch; nothing packed")


def _encode(start_us, ordered, compact, delta):
    types, sources, rows = [], [], []
    last_ts, prev_book = int(start_us), None
    for e in ordered:
        if e["event_type"] not in types:
            types.append(e["event_type"])
        source = e.get("source") or "bybit"
        if source not in sources:
            sources.append(source)
        # kind: bit 0 = delta of the previous book form, bit 1 = compact form.
        body, kind = e["payload"], 0
        if e["event_type"] == BOOK_TYPE and isinstance(body, dict):
            if compact:
                body, compacted = _compact(body, int(e["ts_us"]) // 1000)
                kind |= 2 if compacted else 0
            current = body
            if delta and prev_book is not None:
                d = _book_delta(prev_book, body)
                if d is not None:
                    body, kind = d, kind | 1
            prev_book = current
        rows.append([int(e["ts_us"]) - last_ts, types.index(e["event_type"]), sources.index(source), kind, body])
        last_ts = int(e["ts_us"])
    doc = {"v": 1, "start_us": int(start_us), "types": types, "sources": sources, "events": rows}
    return zlib.compress(json.dumps(doc, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"), 9)


def decode_block(blob):
    doc = json.loads(zlib.decompress(blob).decode("utf-8"))
    if doc.get("v") != 1:
        raise ValueError("unknown block version")
    out, ts, prev_book = [], int(doc["start_us"]), None
    for dt, ti, si, kind, body in doc["events"]:
        ts += int(dt)
        event_type = doc["types"][ti]
        payload = body
        if event_type == BOOK_TYPE and isinstance(body, dict):
            form = _apply_book(prev_book, body) if kind & 1 else body
            prev_book = form
            payload = _expand(form, ts // 1000) if kind & 2 else form
        out.append({"ts_us": ts, "event_type": event_type, "source": doc["sources"][si], "payload": payload})
    return out


# ---------------------------------------------------------------- time helpers

def to_us(ts):
    delta = ts - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def from_us(us):
    return EPOCH + timedelta(microseconds=int(us))


def window_start(ts, seconds):
    us = to_us(ts)
    return from_us(us - us % (seconds * 1_000_000))


def _check_block_seconds(seconds):
    if type(seconds) is not int or seconds < 60 or seconds % 60 or 86400 % seconds:
        raise ValueError("block seconds must be whole minutes dividing a day")
    return seconds


# ---------------------------------------------------------------- database

async def ensure_schema(pool):
    async with pool.acquire() as c:
        for sql in SCHEMA:
            await c.execute(sql)


EVENTS_SQL = """SELECT (extract(epoch FROM event_ts)*1000000)::bigint AS ts_us, event_type,
  source, payload::text AS payload FROM market_events
  WHERE symbol=$1 AND event_ts>=$2 AND event_ts<$3"""


async def _live_rows(c, symbol, start, end):
    rows = await c.fetch(EVENTS_SQL, symbol, start, end, timeout=WINDOW_TIMEOUT)
    return [(int(r["ts_us"]), r["event_type"], r["source"], r["payload"]) for r in rows]


def _parse_rows(rows):
    return [{"ts_us": t, "event_type": kind, "source": source, "payload": json.loads(payload)}
            for t, kind, source, payload in rows]


async def _live_events(c, symbol, start, end):
    return _parse_rows(await _live_rows(c, symbol, start, end))


# Encoding and checking one window takes seconds of CPU. In the coordinator's own
# process that stopped heartbeats and assignments (a thread shares its interpreter
# lock), so one low-priority process does it.
_encoder = None


def _low_priority():
    import psutil
    psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)


async def _in_encoder(*args):
    global _encoder
    if _encoder is None:
        _encoder = concurrent.futures.ProcessPoolExecutor(
            1, mp_context=multiprocessing.get_context("spawn"), initializer=_low_priority)
    try:
        return await asyncio.get_running_loop().run_in_executor(_encoder, _window_block, *args)
    except concurrent.futures.BrokenExecutor:
        _encoder = None                      # the window fails and is retried in a new process
        raise


def _window_block(start_us, stored, rows, bucket_ticks):
    """The CPU part of ``pack_window``: ``"current"``, ``"empty"`` or the block and its aggregates."""
    events = _parse_rows(rows)
    if stored is not None:
        old = decode_block(stored)
        known = {_event_key(e) for e in old}
        fresh = [e for e in events if _event_key(e) not in known]
        if not fresh:
            return "current"
        events = old + fresh
    if not events:
        return "empty"
    blob, ordered = encode_block(start_us, events)
    books = [(e["ts_us"], e["payload"]) for e in ordered if e["event_type"] == BOOK_TYPE]
    minutes = minute_aggregates(books, bucket_ticks=bucket_ticks, tick=infer_tick(p for _, p in books)) if books else []
    return {"blob": blob, "sha256": hashlib.sha256(blob).hexdigest(), "events": len(ordered), "books": len(books),
            "raw": sum(len(_canon(e["payload"]).encode("utf-8")) for e in ordered),
            "first_us": ordered[0]["ts_us"], "last_us": ordered[-1]["ts_us"],
            "minutes": [(r["ts_us"],) + tuple(r[k] for k in AGG_COLUMNS) + tuple(_canon(r[k]) for k in AGG_JSON)
                        for r in minutes]}


def _day(ts):
    return ts.astimezone(timezone.utc).date()


async def pack_window(c, symbol, start, seconds, *, bucket_ticks=10):
    """Pack (or merge into) the block of one window. Runs in the caller's transaction.

    Returns ``"packed"``, ``"merged"``, ``"current"`` (block already has every
    live row) or ``"empty"``."""
    end = start + timedelta(seconds=seconds)
    existing = await c.fetchrow("""SELECT payload,events,raw_bytes,packed_bytes FROM market_event_blocks
      WHERE symbol=$1 AND block_start=$2 FOR UPDATE""", symbol, start)
    rows = await _live_rows(c, symbol, start, end)
    if not rows:
        return "empty" if existing is None else "current"
    block = await _in_encoder(to_us(start), None if existing is None else bytes(existing["payload"]), rows, bucket_ticks)
    if isinstance(block, str):
        return block
    blob, raw, events, sha = block["blob"], block["raw"], block["events"], block["sha256"]
    first, last = from_us(block["first_us"]), from_us(block["last_us"])
    if existing is None:
        await c.execute("""INSERT INTO market_event_blocks(symbol,block_start,block_seconds,first_ts,last_ts,
          events,orderbook_snapshots,codec,raw_bytes,packed_bytes,sha256,payload)
          VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)""",
                        symbol, start, seconds, first, last, events, block["books"], CODEC, raw, len(blob), sha, blob)
        d_blocks, d_events, d_raw, d_packed = 1, events, raw, len(blob)
    else:
        await c.execute("""UPDATE market_event_blocks SET first_ts=$3,last_ts=$4,events=$5,
          orderbook_snapshots=$6,codec=$7,raw_bytes=$8,packed_bytes=$9,sha256=$10,payload=$11,
          packed_at=now(),merges=merges+1 WHERE symbol=$1 AND block_start=$2""",
                        symbol, start, first, last, events, block["books"], CODEC, raw, len(blob), sha, blob)
        d_blocks, d_events = 0, events - int(existing["events"])
        d_raw, d_packed = raw - int(existing["raw_bytes"]), len(blob) - int(existing["packed_bytes"])
    await c.execute("""INSERT INTO market_event_block_days(day,symbol,blocks,events,raw_bytes,packed_bytes)
      VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT(day,symbol) DO UPDATE SET
      blocks=market_event_block_days.blocks+EXCLUDED.blocks, events=market_event_block_days.events+EXCLUDED.events,
      raw_bytes=market_event_block_days.raw_bytes+EXCLUDED.raw_bytes,
      packed_bytes=market_event_block_days.packed_bytes+EXCLUDED.packed_bytes""",
                    _day(start), symbol, d_blocks, d_events, d_raw, d_packed)
    if block["minutes"]:
        await _write_aggregates(c, symbol, block["minutes"])
    return "packed" if existing is None else "merged"


async def _write_aggregates(c, symbol, rows):
    cols = ("symbol", "ts") + AGG_COLUMNS + AGG_JSON
    placeholders = ",".join(f"${i + 1}" + ("::jsonb" if name in AGG_JSON else "") for i, name in enumerate(cols))
    updates = ",".join(f"{name}=EXCLUDED.{name}" for name in cols[2:])
    await c.executemany(
        f"INSERT INTO orderbook_minute_1m({','.join(cols)}) VALUES({placeholders}) "
        f"ON CONFLICT(symbol,ts) DO UPDATE SET {updates}",
        [(symbol, from_us(r[0])) + tuple(r[1:]) for r in rows])


SYMBOLS_SQL = """WITH RECURSIVE s AS (
  SELECT min(symbol) AS symbol FROM market_events
  UNION ALL
  SELECT (SELECT min(symbol) FROM market_events WHERE symbol>s.symbol) FROM s WHERE s.symbol IS NOT NULL)
SELECT symbol FROM s WHERE symbol IS NOT NULL"""


async def _watermark(c, symbol):
    return await c.fetchval("""SELECT consumed_through FROM consumer_watermarks
      WHERE dataset=$1 AND consumer=$2 AND symbol=$3""", DATASET, CONSUMER, symbol)


async def pack_once(pool, now=None, *, block_seconds=300, lag=timedelta(minutes=10), bucket_ticks=10,
                    max_windows=PASS_WINDOWS, gate=None):
    """One packing pass: late rows of packed windows first, then new windows.

    Returns counts; ``out["paused"]`` when ``gate`` closed the pass early and
    ``out["busy"]`` when another pass holds the lock."""
    seconds = _check_block_seconds(block_seconds)
    out = {"packed": 0, "merged": 0, "current": 0, "empty": 0, "failed": 0, "late_windows": 0}
    if gate is not None and not await gate(pool):
        out["paused"] = True
        return out
    await register_consumer(pool, DATASET, CONSUMER, required=True, active=True)
    async with pool.acquire() as c:
        if not await c.fetchval("SELECT pg_try_advisory_lock($1)", LOCK_KEY):
            out["busy"] = True
            return out
        try:
            pass_start = now or await c.fetchval("SELECT clock_timestamp()")
            if not await _late_pass(c, pass_start, seconds, bucket_ticks, out, gate):
                return out
            limit = window_start(pass_start - lag, seconds)
            for symbol in [r["symbol"] for r in await c.fetch(SYMBOLS_SQL)]:
                if not await _pack_symbol(c, symbol, limit, seconds, bucket_ticks, out, max_windows, gate):
                    break
        finally:
            await c.execute("SELECT pg_advisory_unlock($1)", LOCK_KEY)
    return out


async def _late_pass(c, pass_start, seconds, bucket_ticks, out, gate):
    scan_from = await c.fetchval("SELECT late_scan_from FROM market_event_pack_state WHERE singleton")
    if scan_from is not None:
        late = await c.fetch("""SELECT DISTINCT e.symbol,
            date_bin(make_interval(secs=>$3::int), e.event_ts, TIMESTAMPTZ '1970-01-01 00:00:00+00') AS block_start
          FROM market_events e JOIN consumer_watermarks w
            ON w.dataset=$4 AND w.consumer=$5 AND w.symbol=e.symbol
          WHERE e.ingest_ts>=$1 AND e.ingest_ts<$2 AND e.event_ts<=w.consumed_through
          ORDER BY 1,2 LIMIT $6""", scan_from, pass_start, seconds, DATASET, CONSUMER, LATE_WINDOWS,
                             timeout=WINDOW_TIMEOUT)
        for row in late:
            if gate is not None and not await gate(c):
                out["paused"] = True
                return False
            async with c.transaction():
                result = await pack_window(c, row["symbol"], row["block_start"], seconds, bucket_ticks=bucket_ticks)
            out[result] += 1
            out["late_windows"] += 1
        if len(late) >= LATE_WINDOWS:
            return True  # more late windows: keep the scan start, continue next pass
    await c.execute("""INSERT INTO market_event_pack_state(singleton,late_scan_from) VALUES(true,$1)
      ON CONFLICT(singleton) DO UPDATE SET late_scan_from=GREATEST(market_event_pack_state.late_scan_from,EXCLUDED.late_scan_from),
      updated_at=now()""", pass_start - LATE_MARGIN)
    return True


async def _pack_symbol(c, symbol, limit, seconds, bucket_ticks, out, max_windows, gate):
    wm = await _watermark(c, symbol)
    cursor = wm + US if wm is not None else datetime(1970, 1, 1, tzinfo=timezone.utc)
    while cursor < limit:
        if out["packed"] + out["merged"] + out["current"] >= max_windows:
            return False
        if gate is not None and not await gate(c):
            out["paused"] = True
            return False
        nxt = await c.fetchval("""SELECT min(event_ts) FROM market_events
          WHERE symbol=$1 AND event_ts>=$2 AND event_ts<$3""", symbol, cursor, limit)
        if nxt is None:
            # Nothing stored before the limit: the watermark may pass the quiet span.
            await set_consumer_watermarks(c, [(DATASET, CONSUMER, symbol, limit - US, True)])
            return True
        start = window_start(nxt, seconds)
        try:
            async with c.transaction():
                result = await pack_window(c, symbol, start, seconds, bucket_ticks=bucket_ticks)
                end = start + timedelta(seconds=seconds)
                await set_consumer_watermarks(c, [(DATASET, CONSUMER, symbol, end - US, True)])
        except asyncio.CancelledError:
            raise
        except Exception:
            # Fail closed: the watermark stays before this window, so retention
            # keeps it; later windows of the symbol wait for the next pass.
            out["failed"] += 1
            log.exception("market event window packing failed", extra={
                "event": "event_block_pack_failed", "component": f"{symbol} {start.isoformat()}"})
            return True
        out[result] += 1
        cursor = start + timedelta(seconds=seconds)
    return True


# ---------------------------------------------------------------- budget pruning

async def prune_blocks(pool, budget_bytes, *, disk_state=None, min_keep_days=1, now=None, gate=None, max_days=50):
    """Delete whole oldest UTC days of blocks while over budget or disk pressure.

    ``disk_state``: optional callable returning the data disk state
    (``disk_guard.disk_state(...)["state"]``); HARD/EMERGENCY frees one more
    day per pass even under budget. Days newer than ``min_keep_days`` stay.
    Returns ``{"days": [...], "blocks": n, "bytes": n}``."""
    now = now or datetime.now(timezone.utc)
    keep_from = _day(now) - timedelta(days=int(min_keep_days))
    out = {"days": [], "blocks": 0, "bytes": 0}
    pressure_left = 1 if disk_state is not None and disk_state() in DISK_PRESSURE else 0
    async with pool.acquire() as c:
        for _ in range(int(max_days)):
            if gate is not None and not await gate(c):
                break
            total = int(await c.fetchval("SELECT COALESCE(sum(packed_bytes),0) FROM market_event_block_days"))
            if total <= budget_bytes and not pressure_left:
                break
            day = await c.fetchval("SELECT min(day) FROM market_event_block_days")
            if day is None or day >= keep_from:
                break
            start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
            async with c.transaction():
                gone = await c.fetchrow("""WITH gone AS (DELETE FROM market_event_blocks
                    WHERE block_start>=$1 AND block_start<$2 RETURNING packed_bytes)
                  SELECT count(*) AS n, COALESCE(sum(packed_bytes),0) AS bytes FROM gone""",
                                        start, start + timedelta(days=1), timeout=WINDOW_TIMEOUT)
                await c.execute("DELETE FROM market_event_block_days WHERE day=$1", day)
                await c.execute("""INSERT INTO market_event_pack_state(singleton,pruned_through) VALUES(true,$1)
                  ON CONFLICT(singleton) DO UPDATE SET pruned_through=GREATEST(market_event_pack_state.pruned_through,
                  EXCLUDED.pruned_through),updated_at=now()""", day)
            out["days"].append(day)
            out["blocks"] += int(gone["n"])
            out["bytes"] += int(gone["bytes"])
            pressure_left = max(0, pressure_left - 1)
    if out["days"]:
        log.warning("oldest market event blocks pruned for the disk budget", extra={
            "event": "event_blocks_pruned", "component": str({k: str(v) for k, v in out.items()})})
    return out


async def prune_aggregates(pool, retention_days, *, batch=50000):
    r = await pool.execute("""DELETE FROM orderbook_minute_1m WHERE ctid IN (
      SELECT ctid FROM orderbook_minute_1m WHERE ts<now()-($1::int*interval '1 day') LIMIT $2)""",
                           int(retention_days), int(batch))
    return int(r.split()[-1])


# ---------------------------------------------------------------- reader

async def iter_market_events(pool, symbol, start, end, event_types=None):
    """Yield stored events of ``symbol`` in ``[start, end)`` in time order.

    Packed windows come from blocks, the rest from ``market_events`` past the
    packing watermark. Each item: ``{"ts": datetime, "event_type", "source",
    "payload"}``. Days pruned for the disk budget are simply absent."""
    if start >= end:
        return
    types = set(event_types) if event_types is not None else None
    lo, hi = to_us(start), to_us(end)
    async with pool.acquire() as c:
        wm = await _watermark(c, symbol)
        packed_end = min(end, wm + US) if wm is not None else start
        seconds = await c.fetchval("SELECT max(block_seconds) FROM market_event_blocks WHERE symbol=$1", symbol)
        if seconds is not None and packed_end > start:
            cursor = start - timedelta(seconds=int(seconds))
            while True:
                rows = await c.fetch("""SELECT block_start,payload FROM market_event_blocks
                  WHERE symbol=$1 AND block_start>$2 AND block_start<$3 ORDER BY block_start LIMIT 32""",
                                     symbol, cursor, packed_end)
                if not rows:
                    break
                for r in rows:
                    for e in decode_block(bytes(r["payload"])):
                        if lo <= e["ts_us"] < hi and to_us(packed_end) > e["ts_us"] and (types is None or e["event_type"] in types):
                            yield {"ts": from_us(e["ts_us"]), "event_type": e["event_type"],
                                   "source": e["source"], "payload": e["payload"]}
                cursor = rows[-1]["block_start"]
        live_from = max(start, packed_end)
        if live_from < end:
            for e in sorted(await _live_events(c, symbol, live_from, end), key=_event_key):
                if types is None or e["event_type"] in types:
                    yield {"ts": from_us(e["ts_us"]), "event_type": e["event_type"],
                           "source": e["source"], "payload": e["payload"]}


async def iter_orderbook_snapshots(pool, symbol, start, end):
    """Order book snapshots of ``symbol`` in ``[start, end)``: ``(ts, payload)``."""
    async for e in iter_market_events(pool, symbol, start, end, (BOOK_TYPE,)):
        yield e["ts"], e["payload"]


# ---------------------------------------------------------------- scheduler

CPU_PATIENCE, CPU_TURN = 55.0, 60.0
_turn: dict = {}  # since when packing waits for the processor
DISK_REASONS = {"disk_soft", "disk_hard", "disk_emergency"}


async def pack_allowed(pool):
    """Runtime gate, operator stop/pause and RAM/DB load (``background_guard``); CPU load only slows packing down.

    Disk pressure does not stop packing: packing is what lets retention delete
    live rows and what pruning frees; stopping it on a full disk would only
    keep the disk full."""
    from .background_guard import background_work_allowed
    if not await market_work_allowed(pool):
        return False
    ok, reasons = await background_work_allowed(pool)
    if ok or set(reasons) <= DISK_REASONS:
        _turn.clear()
        return True
    if not set(reasons) <= DISK_REASONS | {"cpu"}:
        _turn.clear()
        return False
    # Other programs may keep the processor busy for days. Waiting for them without an
    # end leaves the minutes of the order book unbuilt and the live rows undeletable:
    # after CPU_PATIENCE seconds packing gets a turn of CPU_TURN seconds.
    now = time.monotonic()
    if "until" in _turn:
        if now < _turn["until"]:
            return True
        _turn.clear()
    if now - _turn.setdefault("since", now) < CPU_PATIENCE:
        return False
    _turn["until"] = now + CPU_TURN  # begins when it is used, not by the clock
    return True


def data_disk_state(settings):
    from .disk_guard import DiskWatermarks, disk_state
    path = os.environ.get("GRID_DATA_PATH", os.environ.get("ProgramData", os.getcwd()))
    return disk_state(path, DiskWatermarks(soft_free_gb=settings.disk_soft_free_gb,
                                           hard_free_gb=settings.disk_hard_free_gb,
                                           emergency_free_gb=settings.disk_emergency_free_gb))["state"]


async def pack_scheduler(pool, settings, *, interval=300):
    if not getattr(settings, "market_event_pack_enabled", True):
        # A disabled packer must not hold market_events retention forever.
        try:
            await register_consumer(pool, DATASET, CONSUMER, required=True, active=False)
        except Exception:
            log.exception("could not deactivate the packing consumer", extra={"event": "event_block_pack_failed"})
        log.info("market event packing disabled", extra={"event": "event_block_pack_disabled"})
        return
    schema_ready = False
    while True:
        try:
            if not await market_work_allowed(pool):
                await asyncio.sleep(min(interval, PAUSED_POLL_SECONDS))
                continue
            if not schema_ready:
                await ensure_schema(pool)
                schema_ready = True
            result = await pack_once(
                pool, block_seconds=settings.market_event_block_seconds,
                lag=timedelta(minutes=settings.market_event_pack_lag_minutes),
                bucket_ticks=settings.orderbook_aggregate_bucket_ticks, gate=pack_allowed)
            if not result.get("paused"):
                await prune_blocks(pool, int(settings.market_event_block_budget_gb * 1024 ** 3),
                                   disk_state=lambda: data_disk_state(settings),
                                   min_keep_days=settings.market_event_block_min_keep_days,
                                   gate=market_work_allowed)
                await prune_aggregates(pool, settings.orderbook_aggregate_retention_days)
            if result["packed"] or result["merged"] or result["failed"]:
                log.info("market event packing pass", extra={"event": "event_block_pack", "component": str(result)})
            if result.get("paused"):
                await asyncio.sleep(min(interval, PAUSED_POLL_SECONDS))
                continue
            if result["packed"] + result["merged"] + result["current"] >= PASS_WINDOWS:
                await asyncio.sleep(1)
                continue
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("market event packing failed", extra={"event": "event_block_pack_failed"})
        await asyncio.sleep(interval)
