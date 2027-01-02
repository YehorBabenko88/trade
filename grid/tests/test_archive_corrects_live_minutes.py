"""The exchange's daily file completes live minutes that missed trades, even those features were made from."""
import asyncio
import json
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from grid import archive_materializer as am

TS = datetime(2026, 12, 29, 15, 22, tzinfo=timezone.utc)
TABLES = """
CREATE TABLE candles_1m(symbol text, ts timestamptz, open numeric, high numeric, low numeric, close numeric,
  buy_volume numeric, sell_volume numeric, delta numeric, trade_count integer, poc_price numeric,
  quality_status text, quality_reasons jsonb, PRIMARY KEY(symbol,ts));
CREATE TABLE footprint_1m(symbol text, ts timestamptz, price numeric, buy_volume numeric, sell_volume numeric,
  delta numeric, volume numeric, buy_count integer, sell_count integer, PRIMARY KEY(symbol,ts,price));
CREATE TABLE market_features_1m(symbol text, ts timestamptz, eligible boolean, quality_status text, features jsonb,
  PRIMARY KEY(symbol,ts));
"""


def archived(trades, buy, sell):
    return {"symbol": "BTCUSDT", "ts": TS, "open": D(100), "high": D(102), "low": D(99), "close": D(101),
            "buy_volume": D(buy), "sell_volume": D(sell), "delta": D(buy) - D(sell), "trade_count": trades, "poc_price": D(100),
            "levels": {D(100): {"buy": D(buy), "sell": D(sell), "buy_count": trades, "sell_count": 0}}}


def after(row, *, live=(1, 1), monkeypatch):
    """(candle, footprint volume, features) after ``row`` met a consumed live minute of (trades, volume)."""
    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        pytest.skip("POSTGRES_DSN required")
    import asyncpg

    async def nothing(*args):
        return False
    for name in ("lock_day", "raw_day_pruned", "mark_stale"):
        monkeypatch.setattr(am, name, nothing)

    async def go():
        c = await asyncpg.connect(dsn)
        name = "heal_" + uuid.uuid4().hex[:10]
        try:
            await c.execute(f"CREATE SCHEMA {name}; SET search_path TO {name}")
            await c.execute(TABLES)
            await c.execute("INSERT INTO candles_1m VALUES('BTCUSDT',$1,100,100,100,100,$3,0,$3,$2,100,'GOOD','[]')", TS, live[0], D(live[1]))
            await c.execute("INSERT INTO footprint_1m VALUES('BTCUSDT',$1,100,$3,0,$3,$3,$2,0)", TS, live[0], D(live[1]))
            await c.execute("INSERT INTO market_features_1m VALUES('BTCUSDT',$1,true,'GOOD','{\"eligible\":true,\"x\":1}')", TS)
            assert await am.store_derived_minute(c, row)
            f = await c.fetchrow("SELECT * FROM market_features_1m")
            return (dict(await c.fetchrow("SELECT * FROM candles_1m")), await c.fetchval("SELECT sum(volume) FROM footprint_1m"),
                    (f["eligible"], f["quality_status"], json.loads(f["features"])))
        finally:
            await c.execute(f"DROP SCHEMA {name} CASCADE")
            await c.close()
    return asyncio.run(go())


def test_missed_trades_come_back_and_the_features_are_unfit(monkeypatch):
    candle, volume, (eligible, quality, features) = after(archived(900, 700, 508), monkeypatch=monkeypatch)
    assert candle["trade_count"] == 900 and candle["quality_status"] == "ARCHIVE" and candle["high"] == 102
    assert volume == 1208
    assert not eligible and quality == "DEGRADED" and features["x"] == 1 and features["corrected_by_archive"]


def test_a_trifle_is_corrected_without_giving_up_the_features(monkeypatch):
    candle, _, (eligible, quality, _) = after(archived(1001, 1000, 1), live=(1000, 1000), monkeypatch=monkeypatch)
    assert candle["trade_count"] == 1001 and eligible and quality == "GOOD"


def test_a_complete_live_minute_stays(monkeypatch):
    candle, volume, (eligible, _, _) = after(archived(1, 5, 5), monkeypatch=monkeypatch)
    assert candle["quality_status"] == "GOOD" and volume == 1 and eligible
