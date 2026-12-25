"""Whole-cluster diagnostics for Terminan: PCs, capacity, load, storage, queues.

``summarize`` is pure (heartbeats in, summary out); ``queue_stats`` reads the
work queues and the database size. The coordinator serves both at
``GET /cluster/summary``. A PC is online when it sent a heartbeat within three
heartbeat periods, as everywhere else in the coordinator.
"""
import math
import time

from asyncpg import UndefinedTableError

GB = 1024 ** 3
_NODE_FIELDS = ("hostname", "node_role", "platform", "agent_version", "cpu_count", "cpu_pct",
                "load_1m", "ram_total", "ram_available", "ram_pct", "disk_total", "disk_free",
                "disk_pressure_state", "pressure_state", "process_rss", "uptime_s",
                "grid_local_data_bytes", "process_cpu_pct", "system_process_rss",
                "system_process_cpu_pct", "system_process_count", "host_uptime_s")


def _num(value):
    if type(value) is bool:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def summarize(nodes, assignments, heartbeat_seconds, now=None, capacity=None):
    """``capacity`` maps a heartbeat to a non-negative score (resources.capacity_score)."""
    now = time.time() if now is None else now
    out_nodes, totals = [], {"cpu_count": 0, "ram_total": 0.0, "ram_used": 0.0,
                             "disk_total": 0.0, "disk_free": 0.0, "grid_local_data_bytes": 0.0}
    cpu_weighted = 0.0
    for node_id, hb in sorted((nodes or {}).items()):
        if not isinstance(hb, dict):
            continue
        age = _num(hb.get("last_seen"))
        age = None if age is None else max(0.0, now - age)
        online = age is not None and age < heartbeat_seconds * 3
        row = {"node_id": str(node_id), "online": online,
               "age_seconds": None if age is None else round(age, 1),
               "assigned_symbols": len((assignments or {}).get(node_id) or []),
               "math_ready": bool((hb.get("math_runtime") or {}).get("ready"))
               if isinstance(hb.get("math_runtime"), dict) else False}
        for key in _NODE_FIELDS:
            value = hb.get(key)
            row[key] = value if type(value) is str else _num(value)
        score = 0.0
        if capacity is not None and online:
            try:
                score = max(0.0, float(capacity(hb)))
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                score = 0.0
        row["capacity_score"] = round(score, 3)
        out_nodes.append(row)
        if online:
            cores = int(row["cpu_count"] or 0)
            totals["cpu_count"] += cores
            cpu_weighted += cores * (row["cpu_pct"] or 0.0)
            if row["ram_total"]:
                totals["ram_total"] += row["ram_total"]
                totals["ram_used"] += row["ram_total"] - (row["ram_available"] or 0.0)
            totals["disk_total"] += row["disk_total"] or 0.0
            totals["disk_free"] += row["disk_free"] or 0.0
            totals["grid_local_data_bytes"] += row["grid_local_data_bytes"] or 0.0
    online = [n for n in out_nodes if n["online"]]
    total_score = sum(n["capacity_score"] for n in online)
    for n in out_nodes:
        n["capacity_share"] = round(n["capacity_score"] / total_score, 4) if total_score else 0.0
    return {
        "nodes": out_nodes,
        "nodes_total": len(out_nodes), "nodes_online": len(online),
        "cpu_count": totals["cpu_count"],
        "cpu_pct": round(cpu_weighted / totals["cpu_count"], 1) if totals["cpu_count"] else None,
        "ram_total_bytes": int(totals["ram_total"]), "ram_used_bytes": int(totals["ram_used"]),
        "ram_pct": round(100 * totals["ram_used"] / totals["ram_total"], 1) if totals["ram_total"] else None,
        "disk_total_bytes": int(totals["disk_total"]), "disk_free_bytes": int(totals["disk_free"]),
        "local_data_bytes": int(totals["grid_local_data_bytes"]),
        "assigned_symbols": sum(n["assigned_symbols"] for n in out_nodes),
    }


async def _counts(c, sql):
    try:
        return {str(r[0]): int(r[1]) for r in await c.fetch(sql)}
    except Exception:  # a table absent on this schema version
        return None


TRADE_ARCHIVE_PROGRESS_SQL = """
SELECT symbol,count(*) AS planned,count(*) FILTER (WHERE status='done') AS saved,
       count(*) FILTER (WHERE status='running') AS running,
       count(*) FILTER (WHERE status='retry') AS retry,
       count(*) FILTER (WHERE status='failed') AS failed
FROM trade_archive_backfill GROUP BY symbol ORDER BY symbol
"""

ORDERBOOK_PROGRESS_SQL = """
WITH plan AS (
    SELECT symbol,day,status FROM orderbook_archive_days WHERE strategy_id=$1 AND strategy_version=$2
)
SELECT symbol,count(*) AS planned,count(f.day) AS saved,
       count(*) FILTER (WHERE p.status='running' AND f.day IS NULL) AS running,
       count(*) FILTER (WHERE p.status='unavailable' AND f.day IS NULL) AS unavailable,
       count(*) FILTER (WHERE p.status='failed' AND f.day IS NULL) AS failed,
       coalesce(sum(f.bytes),0)::bigint AS zip_bytes
FROM plan p FULL JOIN orderbook_archive_files f USING (symbol,day)
GROUP BY symbol ORDER BY symbol
"""


async def _archive_progress(c, sql, *args):
    try:
        return [dict(row) for row in await c.fetch(sql, *args)]
    except UndefinedTableError:
        return None


async def queue_stats(pool):
    """Database size and work queues by state (missing tables are ``None``)."""
    from .strategy_journal import DENSITY

    async with pool.acquire() as c:
        size = await c.fetchval("SELECT pg_database_size(current_database())")
        return {
            "database_bytes": int(size or 0),
            "compute_jobs": await _counts(c, "SELECT status,count(*) FROM ml_jobs GROUP BY status"),
            "archive_days": await _counts(c, "SELECT status,count(*) FROM trade_archive_backfill GROUP BY status"),
            "trade_archive_progress": await _archive_progress(c, TRADE_ARCHIVE_PROGRESS_SQL),
            "orderbook_progress": await _archive_progress(c, ORDERBOOK_PROGRESS_SQL, *DENSITY),
            "ohlcv_backfill": await _counts(c, "SELECT status,count(*) FROM market_backfill_state GROUP BY status"),
            "compute_by_node": await _counts(c, """SELECT lease_owner,count(*) FROM ml_jobs
              WHERE status IN ('assigned','running') AND lease_owner IS NOT NULL GROUP BY lease_owner"""),
        }
