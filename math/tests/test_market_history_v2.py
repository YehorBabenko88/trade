"""market-history v2: per-candle quality (Grid grid.minute_source), v1 still accepted."""
import pytest

from math_backtest.market_store import MarketHistoryError, load_market_history, roll_up

T0 = 1_700_000_040_000 // 300_000 * 300_000


def doc(schema="v2", qualities=("GOOD", "ARCHIVE_VERIFIED", "QUIET", "KLINE", "DEGRADED")):
    rows = []
    for i, q in enumerate(qualities):
        price = "100" if q == "QUIET" else str(100 + i)
        row = {"open_time": T0 + i * 60_000, "open": price, "high": price, "low": price, "close": price,
               "volume": "0" if q == "QUIET" else "1"}
        if q == "QUIET":
            row["quiet"] = True
        if schema == "v2":
            row["quality"] = q
        rows.append(row)
    return {"schema": f"math.backtest.market-history.{schema}", "symbol": "X", "start_ms": T0,
            "end_ms": T0 + 4 * 60_000, "candles_1m": rows, "trade_aggregates_1m": [], "derivatives": []}


def test_v2_quality_is_loaded_and_degraded_is_skipped_for_signals_but_covered():
    store = load_market_history(doc())
    signal = [c.quality for c in store.iter_candles("X")]
    assert signal == ["GOOD", "ARCHIVE_VERIFIED", "QUIET", "KLINE"]
    assert [c.quality for c in store.iter_candles("X", include_degraded=True)][-1] == "DEGRADED"
    assert store.coverage("X").count == 5  # DEGRADED counts as present
    # A bucket carries its worst minute: the 5m bucket is DEGRADED, so no 5m signal.
    [bucket] = roll_up(list(store.iter_candles("X", include_degraded=True)), "5m")
    assert bucket.quality == "DEGRADED" and bucket.complete
    assert list(store.iter_candles("X", "5m")) == []
    assert [c["open_time"] for c in store.frozen_rows("X", "candles", "1m", T0, T0 + 240_000)] == \
        [T0 + i * 60_000 for i in range(4)]


def test_v1_is_still_accepted_without_quality():
    store = load_market_history(doc("v1"))
    assert all(c.quality is None for c in store.iter_candles("X"))
    assert len(list(store.iter_candles("X"))) == 5
    assert "quality" not in store.frozen_rows("X", "candles", "1m", T0, T0)[0]
    bad = doc("v1")
    bad["candles_1m"][0]["quality"] = "GOOD"
    with pytest.raises(MarketHistoryError) as e:
        load_market_history(bad)
    assert e.value.code == "UNKNOWN_FIELD"


@pytest.mark.parametrize("mutate", [
    lambda r: r[0].__setitem__("quality", "PERFECT"),
    lambda r: r[0].__setitem__("quality", None),
    lambda r: r[0].__setitem__("quality", "QUIET"),       # QUIET without quiet flag
    lambda r: r[2].__setitem__("quality", "GOOD"),        # quiet flag with another quality
])
def test_v2_quality_is_validated(mutate):
    d = doc()
    mutate(d["candles_1m"])
    with pytest.raises(MarketHistoryError) as e:
        load_market_history(d)
    assert e.value.code in ("INVALID_QUALITY", "INVALID_QUIET")
