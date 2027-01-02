"""Surges of news for the chart: the strongest of every candle, bounded, text only."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from grid import news_events
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)

T0 = datetime(2025, 1, 6, tzinfo=timezone.utc)
MS, H = int(T0.timestamp() * 1000), 3_600_000


def endpoint(pool):
    return news_events.build_router(lambda: pool, lambda token: None).routes[0].endpoint


def test_windows_are_bounded():
    app = FastAPI()
    app.include_router(news_events.build_router(lambda: None, lambda token: None))
    c = TestClient(app)
    for a, b, k in ((5, 5, H), (0, 1001 * H, H), (0, H, 59_999), (0, H, 90_000), (0, H, 2 * 86_400_000)):
        assert c.get("/market/v1/news", params={"start_ms": a, "end_ms": b, "bucket_ms": k}).status_code == 400


def test_the_route_wants_a_token():
    def refuse(token):
        raise HTTPException(401)
    app = FastAPI()
    app.include_router(news_events.build_router(lambda: None, refuse))
    assert TestClient(app).get("/market/v1/news", params={"start_ms": 0, "end_ms": H, "bucket_ms": H}).status_code == 401


def test_every_candle_shows_its_strongest_lines(env):  # noqa: F811
    loop, pool = env

    async def go():
        head = json.dumps([{"t": MS, "text": "x" * 500, "outlet": "a.com", "tone": 1, "url": "javascript:1"}] * 5)
        rows = [(T0 + timedelta(minutes=m), T0 + timedelta(minutes=m + 30), line, burst, None, 9, head) for m, line, burst in
                ((5, "WAR", 4.0), (35, "WAR", 8.0), (5, "FED", 5.0), (5, "CRYPTO", 6.0), (5, "RULES", 3.5), (65, "RULES", 3.2), (-5, "WAR", 9.0))]
        await pool.executemany("INSERT INTO news_events VALUES($1,$2,$3,$4,$5,$6,$7::jsonb)", rows)
        out = await endpoint(pool)(MS, MS + 2 * H, H, "")
        assert out["schema"] == "grid.news-events.v1" and out["trading_authorized"] is False and out["until_ms"] is None
        assert [(e["candle_ms"] - MS, e["line"], e["burst"]) for e in out["events"]] == [(0, "WAR", 8.0), (0, "CRYPTO", 6.0), (0, "FED", 5.0), (H, "RULES", 3.2)]
        told = out["events"][0]["headlines"]
        assert len(told) == 3 and len(told[0]["text"]) == 160 and set(told[0]) == {"t", "text", "outlet"}
    loop.run_until_complete(go())
