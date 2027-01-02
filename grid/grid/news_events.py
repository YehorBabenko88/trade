"""Surges of news for the chart (``news_events``, written by math/scripts/strategy_audit/news_live.py from GDELT 2.0).

Of every candle the strongest ``LINES_SHOWN`` lines. A surge is shown with its strongest value and the headlines of its first hours: a view
back, not something known at its beginning. Headlines are texts of strangers and are passed on as text only. Display only, never a signal.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Header, HTTPException

SCHEMA = "grid.news-events.v1"
MAX_CANDLES, LINES_SHOWN, HEADLINES_SHOWN = 1000, 3, 3
MIN_BUCKET, MAX_BUCKET, MAX_MS = 60_000, 86_400_000, 253_402_300_799_999
SOURCE = "The GDELT Project, https://www.gdeltproject.org"

NEWS_SQL = """SELECT * FROM (
  SELECT *,row_number() OVER (PARTITION BY candle ORDER BY burst DESC,line) AS place FROM (
    SELECT DISTINCT ON (candle,line) * FROM (
      SELECT (floor(extract(epoch FROM ts)*1000/$3::bigint)*$3::bigint)::bigint AS candle,ts,until_ts,line,burst,tone,articles,headlines
      FROM news_events WHERE ts>=to_timestamp($1::float8/1000) AND ts<to_timestamp($2::float8/1000)) a
    ORDER BY candle,line,burst DESC) b) c
  WHERE place<=$4 ORDER BY candle,place"""


def shape(rows):
    ms = lambda v: int(v.timestamp() * 1000)                     # noqa: E731
    out = []
    for r in rows:
        told = json.loads(r["headlines"]) if isinstance(r["headlines"], str) else r["headlines"]
        out.append({"candle_ms": r["candle"], "t": ms(r["ts"]), "until_ms": ms(r["until_ts"]), "line": r["line"], "burst": round(r["burst"], 1),
                    "tone": None if r["tone"] is None else round(r["tone"], 1), "articles": r["articles"],
                    "headlines": [{"t": int(h["t"]), "text": str(h["text"])[:160], "outlet": str(h["outlet"])[:80]} for h in told[:HEADLINES_SHOWN]]})
    return out


def build_router(get_pool, read_auth):
    router = APIRouter()

    @router.get("/market/v1/news")
    async def news(start_ms: int, end_ms: int, bucket_ms: int, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        if not MIN_BUCKET <= bucket_ms <= MAX_BUCKET or bucket_ms % MIN_BUCKET:
            raise HTTPException(400, "invalid bucket_ms")
        if not 0 <= start_ms < end_ms <= MAX_MS or end_ms - start_ms > MAX_CANDLES * bucket_ms:
            raise HTTPException(400, "invalid window")
        pool = get_pool()
        rows = await pool.fetch(NEWS_SQL, start_ms, end_ms, bucket_ms, LINES_SHOWN)
        last = await pool.fetchrow("SELECT until_ts,read_at FROM news_reading WHERE id=1")
        return {"schema": SCHEMA, "events": shape(rows), "until_ms": int(last["until_ts"].timestamp() * 1000) if last else None,
                "read_ms": int(last["read_at"].timestamp() * 1000) if last else None, "source": SOURCE, "trading_authorized": False}

    return router
