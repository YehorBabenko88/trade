from datetime import datetime, timedelta, timezone

import pytest

from math_research.online_features import FeatureEngine
from math_research.rolling_event_features import RollingEventFeatures
from math_research.volatility_regime import VolatilityRegimeDetector, QUIET, EXPANDING


def candle(close, *, symbol="BTC", quality="GOOD"):
    return {"symbol": symbol, "close": close, "high": close + 1, "low": close - 1,
            "buy_volume": 8, "sell_volume": 2, "delta": 6,
            "poc_price": close, "quality_status": quality}


def test_feature_prior_only_and_symbol_isolation():
    e = FeatureEngine(lookback=3)
    assert e.on_candle(candle(100))["realized_volatility"] == 0
    assert e.on_candle(candle(110))["realized_volatility"] == 0
    out = e.on_candle(candle(121))
    assert out["realized_volatility"] == pytest.approx(.1)
    assert out["return_1m"] == pytest.approx(.1)
    assert out["volume_ratio"] == 1
    assert out["breakout_up"] is True
    assert e.on_candle(candle(10, symbol="ETH"))["return_1m"] == 0


def test_ineligible_candle_does_not_train_history():
    e = FeatureEngine()
    e.on_candle(candle(100))
    assert e.on_candle(candle(999, quality="DEGRADED"))["eligible"] is False
    assert len(e.hist["BTC"]) == 1
    assert e.on_candle(candle(101))["return_1m"] == pytest.approx(.01)


def test_rolling_strict_prefix_and_null_vs_zero():
    r = RollingEventFeatures()
    t = datetime(2026, 1, 1, tzinfo=timezone.utc)
    r.push("BTC", t, {"delta_ratio": 1, "open_interest": None})
    r.push("BTC", t + timedelta(minutes=1), {"delta_ratio": 2, "open_interest": 0})
    r.push("BTC", t + timedelta(minutes=2), {"delta_ratio": 999, "open_interest": 999})
    r.push("ETH", t, {"delta_ratio": 999})
    out = r.snapshot("BTC", t + timedelta(minutes=2))
    assert out["pre_1m_delta_ratio_last"] == 2
    assert out["pre_3m_samples"] == 2
    assert out["pre_3m_delta_ratio_mean"] == 1.5
    assert out["pre_3m_open_interest_last"] == 0
    assert "pre_3m_funding_rate_last" not in out
    assert r.snapshot("UNKNOWN", t)["pre_3m_samples"] == 0


def test_regime_confirmation_reset_and_symbol_isolation():
    d = VolatilityRegimeDetector(lookback=20, min_history=2, confirm=2, min_dwell=0)
    base = {"realized_volatility": .01, "range_pct": .01, "volume_ratio": 1}
    high = {"realized_volatility": .04, "range_pct": .04, "volume_ratio": 4}
    d.update("BTC", base)
    d.update("BTC", base)
    assert d.update("BTC", high)["regime"] == QUIET
    assert d.update("BTC", high, eligible=False)["regime"] == QUIET
    assert d.pending_n["BTC"] == 0
    assert len(d.hist["BTC"]) == 3
    assert d.update("BTC", high)["regime"] == QUIET
    assert d.update("BTC", high)["regime"] == EXPANDING
    assert d.update("ETH", high)["regime_ready"] is False
