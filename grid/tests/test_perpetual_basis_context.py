"""Bybit leaves basisRate empty for perpetuals; the research context must still form."""
import asyncio
import datetime

import pytest

from grid.scientific_orchestrator import ScientificResearchOrchestrator
from grid.unified_features import UnifiedFeatureBuilder

START = datetime.datetime(2026, 12, 25, 14, tzinfo=datetime.timezone.utc)
BOOK = {"imbalance": 0.1, "spread": 0.1, "bid_depth": 5, "ask_depth": 6}


def ticker(**changes):
    return {"open_interest": "71370.09", "funding_rate": "0.00004678", "mark_price": "49250.30",
            "index_price": "49271.55", "basis_rate": None, **changes}


def build(payload, minutes=1):
    class Pool:
        async def fetchrow(self, sql, *args):
            return {"event_ts": args[1], "payload": BOOK if "orderbook_snapshot" in sql else payload}

    async def run():
        builder, out = UnifiedFeatureBuilder(), []
        for i in range(minutes):
            price = 49250.0 + i % 5
            out.append(await builder.build(Pool(), {
                "symbol": "BTCUSDT", "ts": START + datetime.timedelta(minutes=i), "open": price, "high": price + 2,
                "low": price - 2, "close": price + 1, "buy_volume": 3.0 + i % 3, "sell_volume": 2.0, "delta": 1.0 + i % 3,
                "trade_count": 10, "poc_price": price, "quality_status": "GOOD", "quality_reasons": []}))
        return out
    return asyncio.run(run())


def test_basis_rate_is_derived_from_mark_and_index_when_the_exchange_omits_it():
    value = build(ticker())[0]["features"]["basis_rate"]
    assert value == pytest.approx((49250.30 - 49271.55) / 49271.55)


def test_exchange_basis_rate_wins_and_missing_prices_stay_missing():
    assert build(ticker(basis_rate="0.002"))[0]["features"]["basis_rate"] == 0.002
    for broken in ({"mark_price": None}, {"index_price": None}, {"index_price": "0"}, {"index_price": "nan"}):
        assert build(ticker(**broken))[0]["features"]["basis_rate"] is None


def test_perpetual_minutes_build_a_scientific_context():
    orchestrator = ScientificResearchOrchestrator()
    accepted = [orchestrator.ingest_feature_row("BTCUSDT", int(b["ts"].timestamp() * 1000), b["features"],
                                                b["quality_status"])["accepted"] for b in build(ticker(), 40) if b["eligible"]]
    assert accepted and accepted[-1]
    assert orchestrator.latest_context["BTCUSDT"]["ts_ms"] == int((START + datetime.timedelta(minutes=39)).timestamp() * 1000)
