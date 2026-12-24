"""Grid -> Math history documents (math.backtest.market-history.v1)."""
import asyncio
import json
from decimal import Decimal

import pytest

import grid.compute_history as ch
from _compute_job_support import T0, sample_rows, ts


def _doc(minutes=3, **kw):
    o, t, d = sample_rows(minutes=minutes)
    return ch.history_from_rows("BTCUSDT", T0, T0 + (minutes - 1) * 60_000, o, t, d)


def test_document_maps_grid_tables_like_load_from_grid():
    doc = _doc()
    assert set(doc) == {"schema", "symbol", "start_ms", "end_ms", "candles_1m",
                        "trade_aggregates_1m", "derivatives"}
    assert doc["schema"] == "math.backtest.market-history.v2"  # v1 on request, see below
    assert doc["candles_1m"][0] == {"open_time": T0, "open": "100.5", "high": "101.25",
                                    "low": "99.75", "close": "100.75", "volume": "12.5",
                                    "turnover": "1259.375"}
    # NULL turnover is omitted (Math reads a missing value as None).
    assert "turnover" not in doc["candles_1m"][1]
    assert doc["trade_aggregates_1m"][2] == {"open_time": T0 + 120_000, "buy_volume": "7.5",
                                             "sell_volume": "5", "trade_count": 12}
    # derivatives_metrics columns + the three extra keys; NULL index_price and
    # unrelated extra keys are not emitted; off-minute timestamps are allowed.
    assert doc["derivatives"] == [{"open_time": T0 + 30_000, "open_interest": "1000",
                                   "funding_rate": "0.0001", "mark_price": "100.6",
                                   "premium_index": 0.0002, "long_short_buy_ratio": 0.6,
                                   "long_short_sell_ratio": 0.4}]


def test_document_bytes_are_deterministic_and_canonical():
    o, t, d = sample_rows(minutes=5)
    a = ch.canonical_json(ch.history_from_rows("BTCUSDT", T0, T0 + 240_000, o, t, d))
    b = ch.canonical_json(ch.history_from_rows("BTCUSDT", T0, T0 + 240_000,
                                               list(reversed(o)), list(reversed(t)), d))
    assert a == b
    assert a == json.dumps(json.loads(a), sort_keys=True, separators=(",", ":")).encode()
    assert ch.sha256_hex(a) == ch.sha256_hex(b)


@pytest.mark.parametrize("mutate,code", [
    (lambda o, t, d: o.append(dict(o[0])), "DUPLICATE_OPEN_TIME"),
    (lambda o, t, d: o.append(dict(o[0], ts=ts(T0 + 10 * 60_000))), "ROW_OUTSIDE_WINDOW"),
    (lambda o, t, d: o.__setitem__(0, dict(o[0], ts=ts(T0 + 1))), "OFF_GRID_OPEN_TIME"),
    (lambda o, t, d: o.__setitem__(0, dict(o[0], close=Decimal("NaN"))), "NONFINITE_NUMBER"),
    (lambda o, t, d: o.__setitem__(0, dict(o[0], close=None)), "MISSING_VALUE"),
    (lambda o, t, d: t.__setitem__(0, dict(t[0], trade_count=-1)), "INVALID_NUMBER"),
    (lambda o, t, d: d.__setitem__(0, dict(d[0], extra='{"premium_index": true}')), "INVALID_NUMBER"),
])
def test_bad_stored_rows_are_refused(mutate, code):
    o, t, d = sample_rows()
    mutate(o, t, d)
    with pytest.raises(ch.HistoryError) as e:
        ch.history_from_rows("BTCUSDT", T0, T0 + 120_000, o, t, d)
    assert e.value.code == code


def test_row_limit_and_window_are_refused(monkeypatch):
    monkeypatch.setattr(ch, "MAX_ROWS", 2)
    o, t, d = sample_rows()
    with pytest.raises(ch.HistoryError) as e:
        ch.history_from_rows("BTCUSDT", T0, T0 + 120_000, o, t, d)
    assert e.value.code == "ROW_LIMIT"
    for sym, lo, hi in (("BTC/USDT", T0, T0), ("BTCUSDT", T0, T0 - 1), ("BTCUSDT", -1, T0)):
        with pytest.raises(ch.HistoryError):
            ch.history_from_rows(sym, lo, hi, [], [], [])


def test_build_reads_same_tables_with_inclusive_window_and_overflow_probe():
    calls = []

    class Con:
        async def fetch(self, sql, *args):
            calls.append((sql, args))
            o, t, d = sample_rows()
            if "FROM ohlcv_1m" in sql:
                return o
            if "FROM candles_1m" in sql:
                return t
            if "FROM derivatives_metrics" in sql:
                return d
            raise AssertionError(sql)

    data, sha = asyncio.run(ch.market_history_bytes(Con(), "BTCUSDT", T0, T0 + 120_000))
    assert sha == ch.sha256_hex(data)
    assert [c[1] for c in calls] == [("BTCUSDT", ts(T0), ts(T0 + 120_000), ch.MAX_ROWS + 1)] * 3
    assert all("ts >= $2 AND ts <= $3" in c[0] or "ts>=$2 AND c.ts<=$3" in c[0] for c in calls)
    assert "ts>=$2 AND ts<=$3" in calls[0][0]  # the kline side of the merged minutes


def test_v1_document_has_no_quality_and_v2_validates_it():
    o, t, d = sample_rows()
    o = [dict(r, quality="KLINE") for r in o]
    v2 = ch.history_from_rows("BTCUSDT", T0, T0 + 120_000, o, t, d)
    v1 = ch.history_from_rows("BTCUSDT", T0, T0 + 120_000, o, t, d, schema="v1")
    assert v2["schema"].endswith(".v2") and v1["schema"].endswith(".v1")
    assert all(c["quality"] == "KLINE" for c in v2["candles_1m"])
    assert v1["candles_1m"] == [{k: x for k, x in c.items() if k != "quality"} for c in v2["candles_1m"]]
    with pytest.raises(ch.HistoryError) as e:
        ch.history_from_rows("BTCUSDT", T0, T0 + 120_000, [dict(o[0], quality="BAD")], t, d)
    assert e.value.code == "INVALID_QUALITY"
    with pytest.raises(ch.HistoryError):
        ch.history_schema("v3")


def test_env_flag_selects_v1_for_old_math(monkeypatch):
    monkeypatch.setenv(ch.SCHEMA_ENV, "v1")
    assert _doc()["schema"] == "math.backtest.market-history.v1"
