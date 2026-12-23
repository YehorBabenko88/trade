"""Causality, fill realism and data-quality guards for historical research simulation."""
import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from grid import historical_experiment_runner as runner
from grid.barrier_simulator import (IncompleteCandleWindow, load_forward_candles,
                                    simulate_barrier)
from grid.historical_signal_source import load_signals
from grid.strategy_executor import strategy_child_env

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _bar(minute, open=100.0, high=100.1, low=99.9, close=100.0):
    return {"ts": T0 + timedelta(minutes=minute), "open": open, "high": high,
            "low": low, "close": close}


def _sig(direction="LONG", entry_ref=100.0, event_minute=0):
    return {"symbol": "BTC", "direction": direction, "entry_ref": entry_ref,
            "event_ts": T0 + timedelta(minutes=event_minute)}


def _sim(sig, bars, **kw):
    kw.setdefault("fee_bps", 0)
    kw.setdefault("slippage_bps", 0)
    kw.setdefault("horizon_bars", len(bars) or 1)
    return simulate_barrier(sig, bars, **kw)


# --- look-ahead -------------------------------------------------------------

def test_signal_bar_itself_is_rejected():
    with pytest.raises(ValueError, match="strictly after"):
        _sim(_sig(), [_bar(0, high=101)])


def test_entry_is_next_bar_open_not_the_touched_level():
    # Level touched at 100 on the signal bar; next minute opens at 100.3.
    r = _sim(_sig(entry_ref=100.0), [_bar(1, open=100.3, high=100.35, low=100.25, close=100.3)],
             tp_bps=40, sl_bps=25)
    assert r["entry"] == pytest.approx(100.3)
    assert r["entry_ref"] == pytest.approx(100.0)
    assert r["entry_basis"] == "NEXT_BAR_OPEN"
    assert r["initial_tp"] == pytest.approx(100.3 * 1.004)
    assert r["exit_reason"] == "HORIZON"


def test_level_signal_profit_only_on_signal_bar_is_not_credited():
    # The old ts>=event_ts query would have scored this as a TP on the signal bar.
    bars = [_bar(1, open=100.0, high=100.05, low=99.95, close=100.0)]
    r = _sim(_sig(), bars, tp_bps=40, sl_bps=25)
    assert r["exit_reason"] == "HORIZON" and r["pnl"] == pytest.approx(0)


def test_load_forward_candles_excludes_signal_minute_and_bounds_time():
    seen = {}

    class Pool:
        async def fetch(self, sql, *args):
            seen["sql"], seen["args"] = sql, args
            return []

    asyncio.run(load_forward_candles(Pool(), "BTC", T0, 15))
    assert "ts>$2" in seen["sql"] and "ts>=$2" not in seen["sql"]
    assert "make_interval(mins=>$3)" in seen["sql"]
    assert seen["args"] == ("BTC", T0, 15)


# --- gap fills --------------------------------------------------------------

def test_long_stop_gapped_through_fills_at_open():
    bars = [_bar(1), _bar(2, open=99.0, high=99.2, low=98.8, close=99.1)]
    r = _sim(_sig(), bars, tp_bps=40, sl_bps=25)
    assert r["exit_reason"] == "SL_GAP"
    assert r["exit"] == pytest.approx(99.0)  # worse than sl=99.75
    assert r["pnl"] == pytest.approx(-1.0)


def test_short_stop_gapped_through_fills_at_open():
    bars = [_bar(1), _bar(2, open=101.0, high=101.2, low=100.9, close=101.0)]
    r = _sim(_sig("SHORT"), bars, tp_bps=40, sl_bps=25)
    assert r["exit_reason"] == "SL_GAP"
    assert r["exit"] == pytest.approx(101.0)
    assert r["pnl"] == pytest.approx(-1.0)


def test_stop_touched_intrabar_fills_at_stop():
    bars = [_bar(1), _bar(2, open=99.9, high=99.95, low=99.7, close=99.8)]
    r = _sim(_sig(), bars, tp_bps=40, sl_bps=25)
    assert r["exit_reason"] == "SL" and r["exit"] == pytest.approx(99.75)


@pytest.mark.parametrize("direction,open_,expected", [
    ("LONG", 102.0, 100.4), ("SHORT", 98.0, 99.6)])
def test_favourable_gap_fills_at_target_not_better(direction, open_, expected):
    bars = [_bar(1), _bar(2, open=open_, high=open_ + 0.1, low=open_ - 0.1, close=open_)]
    r = _sim(_sig(direction), bars, tp_bps=40, sl_bps=25)
    assert r["exit_reason"] == "TP" and r["exit"] == pytest.approx(expected)


# --- missing minutes --------------------------------------------------------

def test_missing_minute_before_exit_rejects_window():
    bars = [_bar(1), _bar(2), _bar(3000)]  # days of missing data
    with pytest.raises(IncompleteCandleWindow) as exc:
        _sim(_sig(), bars, horizon_bars=3)
    assert exc.value.reason == "MISSING_MINUTE"


def test_missing_first_post_signal_minute_rejects_window():
    with pytest.raises(IncompleteCandleWindow):
        _sim(_sig(), [_bar(2), _bar(3)], horizon_bars=2)


def test_short_window_without_exit_rejects():
    with pytest.raises(IncompleteCandleWindow) as exc:
        _sim(_sig(), [_bar(1), _bar(2)], horizon_bars=5)
    assert exc.value.reason == "SHORT_WINDOW"


def test_exit_before_gap_is_valid():
    bars = [_bar(1), _bar(2, high=100.5), _bar(500)]
    r = _sim(_sig(), bars, horizon_bars=3, tp_bps=40, sl_bps=25)
    assert r["exit_reason"] == "TP" and r["bars"] == 2


def test_runner_reports_incomplete_windows_instead_of_trading_them(monkeypatch):
    async def fake_load(pool, symbol, event_ts, horizon):
        if event_ts == T0:
            return [_bar(1), _bar(9)]
        return []

    monkeypatch.setattr(runner, "load_forward_candles", fake_load)
    sigs = [{"symbol": "BTC", "setup_type": "POC", "event_ts": T0, "direction": "LONG"},
            {"symbol": "BTC", "setup_type": "POC", "event_ts": T0 + timedelta(hours=1),
             "direction": "LONG"}]
    rejected = []
    out = asyncio.run(runner._simulate(None, sigs, 0, {"horizon_bars": 2}, rejected))
    assert out == []
    assert [r["reason"] for r in rejected] == ["MISSING_MINUTE", "NO_CANDLES"]


# --- signal quality ---------------------------------------------------------

DSN = os.environ.get("POSTGRES_DSN")

SCHEMA_SQL = """
CREATE TABLE market_features_1m(symbol text NOT NULL, ts timestamptz NOT NULL, eligible boolean NOT NULL,
  quality_status text NOT NULL, features jsonb NOT NULL DEFAULT '{}', regime text NOT NULL DEFAULT 'QUIET',
  PRIMARY KEY(symbol,ts));
CREATE TABLE poc_lifecycle(symbol text, first_touch_ts timestamptz, poc_price numeric,
  source_regime text, source_ts timestamptz, first_touch_kind text);
CREATE TABLE level_events(symbol text, event_ts timestamptz, level_price numeric, timeframe text,
  level_kind text, direction text, event_type text);
"""


@pytest.mark.skipif(not DSN, reason="POSTGRES_DSN not set")
def test_signals_require_good_eligible_feature_minute():
    import asyncpg

    async def scenario():
        schema = "sig_" + uuid.uuid4().hex[:8]
        admin = await asyncpg.connect(DSN)
        await admin.execute(f"CREATE SCHEMA {schema}")
        try:
            pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2,
                                             server_settings={"search_path": schema})
            try:
                async with pool.acquire() as c:
                    await c.execute(SCHEMA_SQL)
                    m = lambda i: T0 + timedelta(minutes=i)
                    # minute: (eligible, quality, regime)
                    feats = {0: (True, "GOOD", "QUIET"), 1: (True, "GOOD", "EXPANDING"),
                             2: (True, "ARCHIVE", "QUIET"), 3: (True, "ARCHIVE", "VOLATILE"),
                             4: (False, "GOOD", "QUIET"), 5: (True, "GOOD", "VOLATILE"),
                             10: (True, "GOOD", "QUIET"), 20: (True, "GOOD", "EXPANDING")}
                    for i, (el, q, rg) in feats.items():
                        await c.execute("INSERT INTO market_features_1m(symbol,ts,eligible,quality_status,regime)"
                                        " VALUES('BTC',$1,$2,$3,$4)", m(i), el, q, rg)
                    for i in (0, 2, 4, 7):  # GOOD, ARCHIVE, ineligible, gap minute
                        await c.execute("INSERT INTO poc_lifecycle VALUES('BTC',$1,100,'QUIET',$1,'UP')", m(i))
                        await c.execute("INSERT INTO level_events VALUES('BTC',$1,100,'1h','HIGH','UP',"
                                        "'ACCEPTED_BREAK')", m(i))
                poc = await load_signals(pool, "BTC", "POC")
                lvl = await load_signals(pool, "BTC", "BREAKOUT")
                vol = await load_signals(pool, "BTC", "VOLATILITY_CAPTURE")
                assert [r["event_ts"] for r in poc] == [m(0)]
                assert [r["event_ts"] for r in lvl] == [m(0)]
                # m1: verified QUIET->EXPANDING transition.  m3 is ARCHIVE, m5
                # follows an ineligible minute, m20 follows a gap.
                assert [r["event_ts"] for r in vol] == [m(1)]
                # A window starting at the transition still sees the prior minute.
                vol2 = await load_signals(pool, "BTC", "VOLATILITY_CAPTURE", m(1), m(30))
                assert [r["event_ts"] for r in vol2] == [m(1)]
            finally:
                await pool.close()
        finally:
            await admin.execute(f"DROP SCHEMA {schema} CASCADE")
            await admin.close()

    asyncio.run(scenario())


# --- plugin subprocess environment ------------------------------------------

def test_strategy_child_env_is_allowlisted_and_excludes_secrets():
    parent = {"PATH": "/usr/bin", "SystemRoot": "C:\\Windows", "TEMP": "/tmp/x",
              "PYTHONPATH": "/srv/grid",
              "GRID_SHARED_TOKEN": "s3cret", "POSTGRES_DSN": "postgresql://rw:pw@db/x",
              "GRID_READONLY_DSN": "postgresql://ro:pw@db/x", "PGPASSWORD": "pw",
              "BYBIT_API_SECRET": "k", "AWS_SECRET_ACCESS_KEY": "k", "TAILSCALE_AUTHKEY": "k"}
    env = strategy_child_env("/p/strategy.py", "job-1", "postgresql://strategy@db/x",
                             parent_env=parent)
    assert env["GRID_STRATEGY_PLUGIN"] == "/p/strategy.py"
    assert env["GRID_STRATEGY_JOB_ID"] == "job-1"
    assert env["PATH"] == "/usr/bin" and env["SystemRoot"] == "C:\\Windows"
    assert env["TEMP"] == "/tmp/x" and env["PYTHONPATH"] == "/srv/grid"
    for secret in ("GRID_SHARED_TOKEN", "GRID_READONLY_DSN", "PGPASSWORD",
                   "BYBIT_API_SECRET", "AWS_SECRET_ACCESS_KEY", "TAILSCALE_AUTHKEY"):
        assert secret not in env
    assert "s3cret" not in env.values() and "postgresql://rw:pw@db/x" not in env.values()
    assert set(env) <= {"PATH", "SystemRoot", "TEMP", "PYTHONPATH", "POSTGRES_DSN",
                        "GRID_STRATEGY_PLUGIN", "GRID_STRATEGY_JOB_ID"}


def test_execute_job_subprocess_passes_only_allowlisted_env(monkeypatch, tmp_path):
    from grid import strategy_executor as se
    captured = {}
    plugin = tmp_path / "strategy.py"
    plugin.write_text("async def run(ctx): pass\n")

    async def fake_materialize(pool, name, version):
        return plugin

    async def fake_run(argv, **kw):
        captured.update(kw)
        return b"ok"

    monkeypatch.setattr(se, "materialize_plugin", fake_materialize)
    monkeypatch.setattr(se, "run_supervised_process", fake_run)
    monkeypatch.setenv("GRID_SHARED_TOKEN", "s3cret-token")
    monkeypatch.setenv("SOME_API_KEY", "abc")

    class Db:
        pool = None

    out = asyncio.run(se.execute_job_subprocess(Db(), {"id": "j1", "strategy_name": "s",
                                                      "strategy_version": "1"}))
    assert out == "ok"
    env = captured["env"]
    assert "GRID_SHARED_TOKEN" not in env and "SOME_API_KEY" not in env
    assert "s3cret-token" not in env.values()
    assert env["GRID_STRATEGY_JOB_ID"] == "j1"


def test_strategy_runtime_drops_dsn_from_environ_before_loading_plugin():
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("grid/strategy_runtime.py").read_text()
    assert 'os.environ.pop("POSTGRES_DSN")' in src
    assert src.index('os.environ.pop("POSTGRES_DSN")') < src.index("spec.loader.exec_module")
