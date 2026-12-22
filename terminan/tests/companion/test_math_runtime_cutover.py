"""Math is the real calculation owner for Meta runtime callers, via its service.

Terminan reaches Math only through terminan.math_client (the versioned Math
service API, served here by the real Math service peer in its own process).
Expected values are pinned literals; Math's own suite pins its kernels. These
tests reject reintroduction of independent local mathematical implementations.
They do not claim real market provenance or a released Unified deployment.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from importlib import metadata
import json
from types import SimpleNamespace

import pytest

from terminan.companion import core, footprint, orderflow_aggregation, orderflow_metrics
from terminan.companion import tape_velocity, wall_tracker


def test_runtime_calls_math_only_through_the_service_client():
    import ast
    import pathlib
    import terminan
    from terminan import math_client as client
    assert core.price_bucket is client.price_bucket
    assert core.volume_profile_poc is client.volume_profile_poc
    assert core.untouched_decimal_levels is client.untouched_decimal_levels
    assert core.flow_window_metrics is client.flow_window_metrics
    assert core.wall_turnover_ratios is client.wall_turnover_ratios
    assert footprint.price_bucket is client.price_bucket
    assert footprint.volume_profile_poc is client.volume_profile_poc
    assert footprint.executed_volume_delta is client.executed_volume_delta
    assert orderflow_metrics.orderflow_volume_metrics is client.orderflow_volume_metrics
    assert orderflow_aggregation.STREAM_ABI == "math.market.orderflow.stream.v1"
    assert orderflow_aggregation.aggregate_orderflow_stream is client.aggregate_orderflow_stream
    assert tape_velocity.tape_velocity_metrics is client.tape_velocity_metrics
    assert wall_tracker.wall_notional is client.wall_notional
    math_modules = {"market_profile_math", "market_compute_api", "math_paper", "math_service",
                    "market_math", "math_backtest", "math_research"}
    for path in pathlib.Path(terminan.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            assert not {name.split(".")[0] for name in names} & math_modules, path
    assert client.health()["execution_authority"] is False


def test_real_minute_and_footprint_call_math_preserving_distinct_poc_ties():
    base = datetime(2026, 10, 19, tzinfo=timezone.utc)
    first = core.Trade("BTCUSDT", base, D("99"), D("2"), "Buy")
    second = core.Trade("BTCUSDT", base + timedelta(seconds=1), D("101"), D("2"), "Sell")
    minute = core.new_minute(first, D("1"))
    minute.add(second)
    assert minute.poc == D("101")  # equal volumes: closest to latest close

    view = footprint.Footprint("BTCUSDT", 0, 60_000, D("1"))
    view.add(SimpleNamespace(symbol="BTCUSDT", timestamp_ms=1_000,
                             price=D("99"), quantity=D("2"), taker_side="Buy"),
             contiguous=True)
    view.add(SimpleNamespace(symbol="BTCUSDT", timestamp_ms=2_000,
                             price=D("101"), quantity=D("2"), taker_side="Sell"),
             contiguous=True)
    assert view.poc == D("99")  # footprint resolves equal volumes to lower price
    assert view.delta == D("0")
    assert view.trusted is True
    view.add(SimpleNamespace(symbol="BTCUSDT", timestamp_ms=3_000,
                             price=D("101"), quantity=D("1"), taker_side="Buy"),
             contiguous=False)
    assert view.trusted is False  # Math never manufactures gap continuity


def test_orderflow_actual_adapter_preserves_unknown_volume_and_delta():
    trade = orderflow_metrics.Trade
    rows = [trade(1000, D("100"), D("2"), "buy"),
            trade(2000, D("100"), D("1"), "sell"),
            trade(3000, D("100"), D("7"), "unknown")]
    result = orderflow_metrics.calculate(rows, initial_delta=D("4"))
    assert result.delta == D("1")
    assert result.cumulative_delta == D("5")
    assert result.unknown_volume == D("7")
    assert result.imbalance == D("1") / D("3")
    buckets = orderflow_aggregation.aggregate_by_time(rows, 1000, initial_delta=D("4"))
    assert sum(item.trade_count for _, item in buckets) == 3
    assert buckets[-1][1].cumulative_delta == D("5")


def test_math_import_is_required_and_fail_closed_for_nonpositive_market_inputs():
    import pytest
    with pytest.raises(ValueError):
        core.price_bucket(D("0"), D("1"))
    with pytest.raises(ValueError):
        core.volume_profile_poc({D("100"): D("-1")}, close=D("100"))


def test_legacy_runtime_paper_consumer_is_terminan_owner():
    from terminan.companion.runtime import Runtime, PaperEngine as RuntimePaper
    from terminan.paper import PaperEngine as TerminanPaper, ExecutionTrade

    assert RuntimePaper is TerminanPaper
    runtime = Runtime(None, None)
    assert type(runtime.paper) is TerminanPaper
    assert runtime.paper.enabled is False
    assert not hasattr(runtime.paper, "submit_order")
    assert not hasattr(runtime.paper, "place_order")

    # Parity with the original Meta engine is pinned by
    # tests/check_paper_source_parity.py; here the Runtime drives Terminan's engine.
    base = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
    runtime.paper.enabled = True
    runtime.symbols = ["BTCUSDT"]

    def packet(seconds, price):
        stamp = base + timedelta(seconds=seconds)
        return {"Type": "trade_update", "Data": {
            "ticker": "BTCUSDT",
            "trades": [{"price": str(price), "size": "1", "side": "Buy",
                        "time": stamp.isoformat()}],
        }}

    assert runtime.receive(packet(0, "100")) == []
    assert runtime.receive(packet(60, "102"))[0][0] == "closed_minute"
    assert runtime.paper.positions["BTCUSDT"].side == "short"
    events = runtime.receive(packet(61, "100"))
    assert events == [("paper_fill", "BTCUSDT", runtime.paper.fills[0])]
    actual = runtime.paper.fills[0]
    assert (actual.symbol, actual.side, actual.reason) == ("BTCUSDT", "short", "target")
    assert actual.exit_time == base + timedelta(seconds=61)

    assert runtime.receive(packet(190, "103"))[0][0] == "closed_minute"
    assert runtime.receive(packet(191, "103")) == []  # gap fenced the entry
    assert runtime.paper.positions == {}


def test_legacy_runtime_cannot_write_market_or_paper_rows_after_owner_cutover():
    """Grid owns market writes; Terminan owns durable paper receipts.

    This is a negative test with a deliberately hostile legacy storage object.
    It does not claim Terminan persistence or a qualified Grid data source.
    """
    from terminan.companion.runtime import Runtime

    class NoLegacyWrites:
        def profile(self, *_args, **_kwargs):
            raise AssertionError("Meta market profile writer must not run")

        def paper_fill(self, *_args, **_kwargs):
            raise AssertionError("Meta paper-fill writer must not run")

        def candle_batch(self, *_args, **_kwargs):
            raise AssertionError("Meta candle writer must not run")

        def initialize(self):
            raise AssertionError("Meta PostgreSQL initializer must not run")

    runtime = Runtime(None, None, store=NoLegacyWrites(), tick_size=D("1"))
    runtime.paper.enabled = True
    runtime.symbols = ["BTCUSDT"]
    start = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)

    def msg(seconds, price):
        return {"Type": "trade_update", "Data": {"ticker": "BTCUSDT",
                "trades": [{"time": (start + timedelta(seconds=seconds)).isoformat(),
                            "side": "Buy", "size": "1", "price": price}]}}

    import pytest

    # Old persistent stores cannot substitute for the sole Grid writer or
    # Terminan's durable receipt ledger, regardless of paper enablement.
    for enabled in (True, False):
        runtime.paper.enabled = enabled
        with pytest.raises(RuntimeError, match="GRID_TERMINAN_DURABLE_SINKS_REQUIRED"):
            runtime.receive(msg(0, "100"))
        assert runtime.minutes == {}
        assert runtime.paper.positions == {}
        assert runtime.paper.fills == []
        assert runtime.paper.math_session_open is False

    # Without persistence, the legacy migration fixture can still process
    # bounded offline observations; it may not claim durable results.
    offline = Runtime(None, None, store=None, tick_size=D("1"))
    offline.symbols = ["BTCUSDT"]
    offline.paper.enabled = False
    assert offline.receive(msg(0, "100")) == []
    events = offline.receive(msg(60, "102"))
    assert [event[0] for event in events] == ["closed_minute"]
    assert offline.paper.positions == {}
    assert offline.paper.fills == []


@pytest.mark.asyncio
@pytest.mark.parametrize("store,enabled", [(object(), False), (None, True)])
async def test_live_monitor_refuses_before_opening_a_feed(store, enabled):
    from terminan.companion.runtime import Runtime

    class NoFeed:
        async def discover(self):
            pytest.fail("live feed opened before persistence admission")

    runtime = Runtime(NoFeed(), None, store=store)
    runtime.paper.enabled = enabled

    with pytest.raises(RuntimeError, match="GRID_TERMINAN_DURABLE_SINKS_REQUIRED"):
        await runtime.run()

    assert not runtime.running
    assert runtime.minutes == {}
    assert runtime.paper.fills == []


def test_paper_activation_during_live_monitor_refuses_before_mutation():
    from terminan.companion.runtime import Runtime

    runtime = Runtime(None, None)
    runtime.symbols = ["BTCUSDT"]
    runtime.running = True
    runtime.paper.enabled = True

    with pytest.raises(RuntimeError, match="GRID_TERMINAN_DURABLE_SINKS_REQUIRED"):
        runtime.receive({"Type": "trade_update", "Data": {"ticker": "BTCUSDT",
            "trades": [{"time": "2026-11-19T12:00:00Z", "side": "Buy",
                        "size": "1", "price": "100"}]}})

    assert runtime.minutes == runtime.flow == {}
    assert runtime.paper.math_session_open is False
    assert runtime.paper.positions == {}
    assert runtime.paper.fills == []


@pytest.mark.asyncio
async def test_packet_delivered_during_shutdown_cannot_reach_paper_engine(monkeypatch):
    from terminan.companion import runtime as monitor

    class Feed:
        base = "http://127.0.0.1:1234"

        async def discover(self):
            pass

        async def connections(self):
            return [{"exchange": "bybit", "state": 2, "id": "fixture"}]

        async def top_volatile(self, _n):
            return ["BTCUSDT"]

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def send(self, _message):
            pass

        async def recv(self):
            runtime.stop()
            runtime.paper.enabled = True
            return json.dumps({"Type": "trade_update", "Data": {"ticker": "BTCUSDT",
                "trades": [{"time": "2026-11-19T12:00:00Z", "side": "Buy",
                            "size": "1", "price": "100"}]}})

    feed = Feed()
    runtime = monitor.Runtime(feed, feed)
    monkeypatch.setattr(monitor.websockets, "connect", lambda *_args, **_kwargs: Socket())
    await runtime.run()
    assert not runtime.running
    assert runtime.minutes == {}
    assert runtime.paper.math_session_open is False
    assert runtime.paper.fills == []
