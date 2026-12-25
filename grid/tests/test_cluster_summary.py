"""Cluster diagnostics served to Terminan at GET /cluster/summary."""
import asyncio
import os
from datetime import date, timedelta

import pytest

from grid.cluster_summary import queue_stats, summarize
from grid.resources import capacity_score
from grid.strategy_journal import DENSITY, SCALP
from tests.test_history_analysis import env  # noqa: F401

GB = 1024 ** 3
NOW = 1_000_000.0


def hb(cores, cpu, ram_gb, free_gb, age=1.0, **extra):
    return {"hostname": "h", "cpu_count": cores, "cpu_pct": cpu, "ram_total": ram_gb * GB,
            "ram_available": free_gb * GB, "ram_pct": 100 * (1 - free_gb / ram_gb),
            "disk_total": 1000 * GB, "disk_free": 500 * GB, "last_seen": NOW - age,
            "math_runtime": {"ready": True}, "node_credential": "secret", **extra}


def test_totals_count_only_online_pcs_and_shares_follow_capacity():
    nodes = {"big": hb(16, 20.0, 64, 48), "small": hb(4, 20.0, 16, 12),
             "gone": hb(32, 0.0, 128, 128, age=600)}
    out = summarize(nodes, {"big": ["BTCUSDT", "ETHUSDT"], "small": ["SOLUSDT"]}, 10, now=NOW,
                    capacity=capacity_score)
    assert (out["nodes_total"], out["nodes_online"], out["cpu_count"]) == (3, 2, 20)
    assert out["cpu_pct"] == 20.0 and out["ram_total_bytes"] == 80 * GB
    assert out["ram_used_bytes"] == 20 * GB and out["assigned_symbols"] == 3
    by = {n["node_id"]: n for n in out["nodes"]}
    assert by["big"]["capacity_share"] > by["small"]["capacity_share"] > 0
    assert by["gone"]["online"] is False and by["gone"]["capacity_share"] == 0
    assert round(by["big"]["capacity_share"] + by["small"]["capacity_share"], 3) == 1
    assert all("node_credential" not in n for n in out["nodes"])  # no secrets leave


def test_bad_heartbeat_values_do_not_break_the_summary():
    nodes = {"x": {"last_seen": "nope", "cpu_count": "many", "cpu_pct": float("nan")}, "y": None}
    out = summarize(nodes, {}, 10, now=NOW, capacity=capacity_score)
    assert out["nodes_online"] == 0 and out["cpu_pct"] is None and out["ram_pct"] is None


@pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"), reason="POSTGRES_DSN not set")
def test_queue_stats_on_real_postgres():
    async def run():
        import asyncpg
        pool = await asyncpg.create_pool(os.environ["POSTGRES_DSN"], min_size=1, max_size=2)
        try:
            out = await queue_stats(pool)
        finally:
            await pool.close()
        assert out["database_bytes"] > 0
        assert set(out) == {"database_bytes", "compute_jobs", "archive_days", "ohlcv_backfill",
                            "compute_by_node", "trade_archive_progress", "orderbook_progress"}
    asyncio.run(run())


def test_archive_progress_counts_unique_zips_and_separate_instrument_plans(env):
    loop, pool = env
    day = date(2024, 3, 1)

    async def run():
        await pool.executemany("""INSERT INTO orderbook_archive_days
          (strategy_id,strategy_version,symbol,day,status,priority) VALUES($1,$2,$3,$4,$5,1)""", [
            (*DENSITY, "BTCUSDT", day, "done"),
            (*DENSITY, "BTCUSDT", day + timedelta(days=1), "running"),
            (*DENSITY, "BTCUSDT", day + timedelta(days=2), "unavailable"),
            (*SCALP, "BTCUSDT", day, "done"),
            (*DENSITY, "ETHUSDT", day, "failed"),
        ])
        await pool.execute("INSERT INTO orderbook_archive_files(symbol,day,bytes,sha256) VALUES('BTCUSDT',$1,512,'receipt')", day)
        await pool.executemany("INSERT INTO trade_archive_backfill(symbol,archive_date,status) VALUES($1,$2,$3)", [
            ("BTCUSDT", day, "done"), ("BTCUSDT", day + timedelta(days=1), "retry"), ("ETHUSDT", day, "queued"),
        ])
        out = await queue_stats(pool)
        assert out["orderbook_progress"] == [
            dict(symbol="BTCUSDT", planned=3, saved=1, running=1, unavailable=1, failed=0, zip_bytes=512),
            dict(symbol="ETHUSDT", planned=1, saved=0, running=0, unavailable=0, failed=1, zip_bytes=0),
        ]
        assert out["trade_archive_progress"] == [
            dict(symbol="BTCUSDT", planned=2, saved=1, running=0, retry=1, failed=0),
            dict(symbol="ETHUSDT", planned=1, saved=0, running=0, retry=0, failed=0),
        ]

    loop.run_until_complete(run())


def test_coordinator_serves_the_summary_route():
    import inspect
    from grid import coordinator
    paths = {getattr(r, "path", None) for r in coordinator.app.routes}
    assert "/cluster/summary" in paths
    assert "auth(x_grid_token)" in inspect.getsource(coordinator.cluster_summary)
