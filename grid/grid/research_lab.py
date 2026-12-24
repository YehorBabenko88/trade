"""Storage of research-lab items: regions, hypotheses and their test results.

Grid owns the database; Terminan reads with the read token and writes with
the operator token. Items are research only: a body that claims execution,
trading or qualification authority is refused, and nothing here is read by
trading, paper, readiness or acceptance code.

Bounded: at most ``MAX_BODY_BYTES`` per item, ``settings.research_lab_keep_per_symbol``
newest items per (symbol, kind) and ``MAX_ITEMS`` overall.
"""
import hashlib
import json
import re

from fastapi import APIRouter, Header, HTTPException

from .config import settings

SCHEMA = ['''CREATE TABLE IF NOT EXISTS research_lab_items(
 item_id text PRIMARY KEY,
 kind text NOT NULL CHECK (kind IN ('region','hypothesis','test_result')),
 symbol text NOT NULL,
 title text NOT NULL DEFAULT '',
 body jsonb NOT NULL,
 body_sha256 text NOT NULL,
 body_bytes integer NOT NULL CHECK (body_bytes > 0),
 tested_count integer NOT NULL DEFAULT 0 CHECK (tested_count >= 0),
 created_at timestamptz NOT NULL DEFAULT now())''',
          '''CREATE INDEX IF NOT EXISTS research_lab_items_symbol_kind_idx
 ON research_lab_items(symbol,kind,created_at DESC)''']
ITEMS_SCHEMA = "grid.research-lab.items.v1"
KINDS = ("region", "hypothesis", "test_result")
SYMBOL = re.compile(r"^[A-Z0-9]{2,30}$")
ITEM_ID = re.compile(r"^[0-9a-f]{32}$")
MAX_BODY_BYTES = 256 * 1024
MAX_TITLE = 200
MAX_LIST = 200
MAX_ITEMS = 20000
LABELS = {"research_only": True, "execution_authority": False, "trading_authorized": False,
          "qualified": False}
AUTHORITY_KEYS = ("execution_authority", "trading_authorized", "qualified", "readiness_input")


def _claims_authority(value, depth=0):
    if depth > 8:
        return False
    if type(value) is dict:
        if any(value.get(k) is True for k in AUTHORITY_KEYS):
            return True
        return any(_claims_authority(v, depth + 1) for v in value.values())
    if type(value) is list:
        return any(_claims_authority(v, depth + 1) for v in value[:512])
    return False


def validate_item(payload):
    """(kind, symbol, title, body, canonical bytes, tested_count) or HTTP 400."""
    if type(payload) is not dict or set(payload) - {"kind", "symbol", "title", "body"}:
        raise HTTPException(400, "kind, symbol, title, body")
    kind, symbol = payload.get("kind"), payload.get("symbol")
    title, body = payload.get("title", ""), payload.get("body")
    if kind not in KINDS:
        raise HTTPException(400, "unknown kind")
    if type(symbol) is not str or not SYMBOL.match(symbol):
        raise HTTPException(400, "invalid symbol")
    if type(title) is not str or len(title) > MAX_TITLE:
        raise HTTPException(400, f"title: at most {MAX_TITLE} characters")
    if type(body) is not dict:
        raise HTTPException(400, "body must be an object")
    try:
        raw = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise HTTPException(400, "body must be finite JSON") from None
    if len(raw.encode()) > MAX_BODY_BYTES:
        raise HTTPException(413, f"body: at most {MAX_BODY_BYTES} bytes")
    if _claims_authority(body):
        raise HTTPException(400, "research items carry no execution, trading or qualification authority")
    tested = 0
    if kind == "test_result":
        results = body.get("results")
        tested = len(results) if type(results) is list else 0
        trials = body.get("planned_hypotheses")
        if type(trials) is int and trials > tested:
            tested = trials
    return kind, symbol, title, body, raw, min(tested, 100_000)


def _ms(ts):
    return int(ts.timestamp() * 1000)


async def _ready(con):
    return bool(await con.fetchval("SELECT to_regclass('research_lab_items')"))


def build_router(get_pool, read_auth, operator_auth):
    router = APIRouter(prefix="/research-lab")

    @router.get("/items")
    async def items(symbol: str, kind: str | None = None, limit: int = 50, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        if not SYMBOL.match(symbol):
            raise HTTPException(400, "invalid symbol")
        if kind is not None and kind not in KINDS:
            raise HTTPException(400, "unknown kind")
        if not 1 <= limit <= MAX_LIST:
            raise HTTPException(400, f"limit must be 1..{MAX_LIST}")
        async with get_pool().acquire() as con:
            if not await _ready(con):
                rows = []
            else:
                rows = await con.fetch('''SELECT item_id,kind,symbol,title,body,tested_count,created_at
                  FROM research_lab_items WHERE symbol=$1 AND ($2::text IS NULL OR kind=$2)
                  ORDER BY created_at DESC, item_id LIMIT $3''', symbol, kind, limit)
        return {"schema": ITEMS_SCHEMA, **LABELS, "symbol": symbol, "items": [
            {"item_id": r["item_id"], "kind": r["kind"], "symbol": r["symbol"], "title": r["title"],
             "tested_count": r["tested_count"], "created_ms": _ms(r["created_at"]),
             "body": json.loads(r["body"]) if isinstance(r["body"], str) else r["body"]} for r in rows]}

    @router.get("/stats")
    async def stats(symbol: str, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        if not SYMBOL.match(symbol):
            raise HTTPException(400, "invalid symbol")
        counts = {k: 0 for k in KINDS}
        tested = 0
        async with get_pool().acquire() as con:
            if await _ready(con):
                for r in await con.fetch('''SELECT kind,count(*) n,coalesce(sum(tested_count),0) t
                  FROM research_lab_items WHERE symbol=$1 GROUP BY kind''', symbol):
                    counts[r["kind"]] = int(r["n"])
                    tested += int(r["t"])
        return {"schema": "grid.research-lab.stats.v1", **LABELS, "symbol": symbol, "counts": counts,
                "tested_hypotheses": tested}

    @router.post("/items")
    async def save(payload: dict, x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        kind, symbol, title, body, raw, tested = validate_item(payload)
        digest = hashlib.sha256(f"{kind}\n{symbol}\n{raw}".encode()).hexdigest()
        keep = max(1, min(int(settings.research_lab_keep_per_symbol), 10_000))
        async with get_pool().acquire() as con:
            async with con.transaction():
                inserted = await con.fetchval('''INSERT INTO research_lab_items
                  (item_id,kind,symbol,title,body,body_sha256,body_bytes,tested_count)
                  VALUES($1,$2,$3,$4,$5::jsonb,$6,$7,$8) ON CONFLICT (item_id) DO NOTHING RETURNING item_id''',
                                              digest[:32], kind, symbol, title, raw, digest, len(raw.encode()), tested)
                # Retention: newest ``keep`` per symbol and kind, and a global cap.
                await con.execute('''DELETE FROM research_lab_items WHERE item_id IN (
                  SELECT item_id FROM research_lab_items WHERE symbol=$1 AND kind=$2
                  ORDER BY created_at DESC, item_id OFFSET $3)''', symbol, kind, keep)
                await con.execute('''DELETE FROM research_lab_items WHERE item_id IN (
                  SELECT item_id FROM research_lab_items ORDER BY created_at DESC, item_id OFFSET $1)''', MAX_ITEMS)
        return {"schema": ITEMS_SCHEMA, **LABELS, "item_id": digest[:32], "created": inserted is not None}

    @router.post("/items/delete")
    async def delete(payload: dict, x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        item_id = payload.get("item_id") if type(payload) is dict else None
        if type(payload) is not dict or set(payload) != {"item_id"} or type(item_id) is not str or not ITEM_ID.match(item_id):
            raise HTTPException(400, "item_id")
        async with get_pool().acquire() as con:
            deleted = await con.fetchval("DELETE FROM research_lab_items WHERE item_id=$1 RETURNING item_id", item_id)
        return {"schema": ITEMS_SCHEMA, **LABELS, "item_id": item_id, "deleted": deleted is not None}

    return router
