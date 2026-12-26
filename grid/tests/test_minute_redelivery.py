"""A minute delivered twice (WAL retry after a lost response, replay after a
restart) is not a gap: its stored features stay and the rolling state continues."""
import json
from datetime import datetime, timedelta, timezone

from grid.derived_pipeline import DerivedPipeline
from grid.storage import Storage
from grid.unified_features import UnifiedFeatureBuilder
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)

T0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)


def minute(i, volume=10):
    close = 100 + i
    return dict(symbol="BTCUSDT", start_ms=int((T0 + timedelta(minutes=i)).timestamp() * 1000),
                open=close - 0.5, high=close + 1, low=close - 1, close=close,
                buy_volume=volume, sell_volume=volume / 2, delta=volume / 2, trade_count=20 + i,
                poc_price=close, quality_status="GOOD", quality_reasons=[],
                levels=[dict(price=close, buy_volume=volume, sell_volume=volume / 2, delta=volume / 2,
                             volume=volume * 1.5, buy_count=3, sell_count=2)])


def test_redelivered_minute_keeps_its_features_and_the_rolling_state(env):
    loop, pool = env

    async def go():
        storage = Storage.__new__(Storage)
        storage.pool, storage.scientific = pool, None
        storage.feature_builder = UnifiedFeatureBuilder()
        await storage.feature_builder.start(pool)
        storage.derived = DerivedPipeline(pool)
        await storage.derived.start()
        for i in range(4):
            await storage._save_direct(minute(i))
        before = await pool.fetchrow("SELECT eligible,quality_status,features FROM market_features_1m "
                                     "WHERE ts=$1", T0 + timedelta(minutes=3))
        await storage._save_direct(minute(3))  # the same minute again
        after = await pool.fetchrow("SELECT eligible,quality_status,features FROM market_features_1m "
                                    "WHERE ts=$1", T0 + timedelta(minutes=3))
        await storage._save_direct(minute(4, volume=20))
        nxt = await pool.fetchrow("SELECT quality_status,features FROM market_features_1m WHERE ts=$1",
                                  T0 + timedelta(minutes=4))
        return dict(before), dict(after), nxt["quality_status"], json.loads(nxt["features"])

    before, after, quality, features = loop.run_until_complete(go())
    assert after == before and before["quality_status"] == "GOOD"
    assert quality == "GOOD"
    # Minute 4 still sees minutes 0..3: twice their average volume.
    assert abs(features["volume_ratio"] - 2.0) < 1e-9
