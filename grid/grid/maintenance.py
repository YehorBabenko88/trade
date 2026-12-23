import asyncio
import json
import logging
import os
import pathlib
import time

from .ml_reservations import purge_expired
from .runtime_gate import market_work_allowed
from .disk_guard import DiskWatermarks,disk_state
from .ml_artifact_store import LocalArtifactStore
from .ml_artifact_gc import drain_owned_artifacts
from .schema_audit import schema_type_audit
from .update_manager import cleanup_release_storage

log=logging.getLogger("maintenance")


def cleanup_owned_temp_files(root,older_than_seconds=86400):
    root=pathlib.Path(root)
    if not root.exists():return 0
    cutoff=time.time()-max(3600,int(older_than_seconds));removed=0
    patterns=("*.tmp","*.part")
    for pattern in patterns:
        for p in root.rglob(pattern):
            try:
                if p.is_file() and p.stat().st_mtime<cutoff:
                    p.unlink();removed+=1
            except OSError:
                pass
    return removed


def cleanup_strategy_cache(root,older_than_seconds=7*86400):
    """Strategy cache is reproducible from DB source_code; remove only old materialized files."""
    root=pathlib.Path(root)
    if not root.exists():return 0
    cutoff=time.time()-max(86400,int(older_than_seconds));removed=0
    for p in root.rglob("strategy.py"):
        try:
            if p.is_file() and p.stat().st_mtime<cutoff:
                p.unlink();removed+=1
        except OSError:pass
    # Remove empty hash/version/name directories bottom-up.
    for p in sorted((x for x in root.rglob("*") if x.is_dir()),key=lambda x:len(x.parts),reverse=True):
        try:p.rmdir()
        except OSError:pass
    return removed


def cleanup_orphan_archive_files(root,older_than_seconds=86400):
    """Remove completed raw downloads left by failed processing; active .part files use temp cleanup."""
    root=pathlib.Path(root)
    if not root.exists():return 0
    cutoff=time.time()-max(3600,int(older_than_seconds));removed=0
    for p in root.glob("grid-archive-*"):
        try:
            if p.is_file() and not p.name.endswith(".part") and p.stat().st_mtime<cutoff:
                p.unlink();removed+=1
        except OSError:pass
    return removed


def cleanup_owned_postgres_logs(data_root,older_than_seconds=14*86400):
    """Bound logs only for the PostgreSQL instance explicitly owned by this Grid."""
    data_root=pathlib.Path(data_root)
    manifest=data_root/"postgres-owned.json"
    if not manifest.exists():return 0
    try:
        meta=json.loads(manifest.read_text(encoding="utf-8-sig"))
        pg_root=pathlib.Path(meta["root"]).resolve()
        pg_data=pathlib.Path(meta["data"]).resolve()
        safe=data_root.resolve()
        if (meta.get("owned_by_grid") is not True
                or meta.get("service_name")!="BybitClusterGridPostgres"
                or int(meta.get("port",0))!=55432
                or safe not in pg_root.parents
                or safe not in pg_data.parents):
            return 0
    except (OSError,ValueError,TypeError,KeyError,json.JSONDecodeError):
        return 0
    log_root=pg_data/"log"
    if not log_root.exists():return 0
    cutoff=time.time()-max(86400,int(older_than_seconds));removed=0
    for p in log_root.glob("*.log"):
        try:
            if p.is_file() and p.stat().st_mtime<cutoff:
                p.unlink();removed+=1
        except OSError:pass
    return removed


async def cleanup_control_metadata(pool):
    # Reservations are advisory capacity locks and are invalid after expiry.
    reservations=await purge_expired(pool)
    # Keep recent operational history. DataFirst terminal rows are permanent
    # semantic-id tombstones: deleting them would authorize the same work again.
    jobs=await pool.execute("""DELETE FROM ml_jobs j
      WHERE j.job_type<>'stratt_data_first_v1' AND j.status IN ('done','failed','cancelled') AND j.finished_at<now()-interval '30 days'
      AND NOT EXISTS(SELECT 1 FROM ml_artifacts a WHERE a.owner_job=j.id AND a.status<>'DELETED')""")
    # Failed/incomplete snapshots are not immutable training inputs. READY snapshots
    # are deliberately retained because models/audits may reference them.
    datasets=await pool.execute("""DELETE FROM dataset_snapshots d
      WHERE d.status IN ('FAILED','BUILDING') AND d.created_at<now()-interval '7 days'
      AND NOT EXISTS(SELECT 1 FROM model_registry m WHERE m.dataset_id=d.id)""")
    orphan_ready=await pool.execute("""DELETE FROM dataset_snapshots d
      WHERE d.status='READY' AND d.created_at<now()-interval '30 days'
      AND NOT EXISTS(SELECT 1 FROM model_registry m WHERE m.dataset_id=d.id)
      AND NOT EXISTS(SELECT 1 FROM model_evaluations e WHERE e.dataset_id=d.id)
      AND NOT EXISTS(SELECT 1 FROM markov_transition_edges x WHERE x.dataset_id=d.id)
      AND NOT EXISTS(SELECT 1 FROM strategy_comparison_results x WHERE x.dataset_id=d.id)
      AND NOT EXISTS(SELECT 1 FROM historical_experiment_runs x WHERE x.dataset_id=d.id)
      AND NOT EXISTS(SELECT 1 FROM ml_jobs j
        WHERE j.payload->>'dataset_id'=d.id::text)""")
    artifacts=await pool.execute("""UPDATE ml_artifacts a SET status='DELETING'
      WHERE a.status='ACTIVE' AND a.reusable=false AND a.expires_at IS NOT NULL AND a.expires_at<now()
      AND NOT EXISTS(SELECT 1 FROM model_registry m WHERE m.artifact_id=a.id)""")
    retention_runs=await pool.execute("""DELETE FROM retention_runs
      WHERE finished_at IS NOT NULL AND finished_at<now()-interval '90 days'""")
    return {"reservations":reservations,"jobs":jobs,"datasets":datasets,
            "orphan_ready_datasets":orphan_ready,"artifacts_marked":artifacts,
            "retention_runs":retention_runs}


async def maintain_postgres_statistics(pool):
    # ANALYZE is online and helps the planner after large retention batches.
    # VACUUM FULL is intentionally forbidden here because it takes exclusive locks.
    tables=("market_events","orderbook_snapshots","footprint_1m","candles_1m",
            "derivatives_metrics","ml_jobs","dataset_snapshots")
    async with pool.acquire() as c:
        for table in tables:
            try:await c.execute(f"ANALYZE {table}")
            except Exception:
                log.debug("analyze skipped",extra={"event":"analyze_skipped","component":table},exc_info=True)
        rows=await c.fetch("""SELECT s.relname,s.n_live_tup,s.n_dead_tup,
          s.last_autovacuum,s.last_autoanalyze,
          pg_total_relation_size(s.relid) AS total_bytes
          FROM pg_stat_user_tables s
          WHERE s.relname=ANY($1::text[])""",list(tables))
    out=[]
    for row in rows:
        item=dict(row)
        live=max(0,int(item.get("n_live_tup") or 0))
        dead=max(0,int(item.get("n_dead_tup") or 0))
        item["dead_ratio"]=round(dead/max(1,live+dead),4)
        out.append(item)
    return out


PAUSED_POLL_SECONDS=60  # gate re-check interval while the fleet is not ACTIVE

async def maintenance_scheduler(pool,settings):
    root=pathlib.Path(os.environ.get("ProgramData",r"C:\ProgramData"))/"BybitClusterGrid"
    while True:
        try:
            # Fleet pause/stop: no control-side cleanup/VACUUM work until ACTIVE.
            if not await market_work_allowed(pool):
                await asyncio.sleep(PAUSED_POLL_SECONDS)
                continue
            policy=DiskWatermarks(
                soft_free_gb=float(settings.disk_soft_free_gb),
                hard_free_gb=float(settings.disk_hard_free_gb),
                emergency_free_gb=float(settings.disk_emergency_free_gb))
            disk=disk_state(root,policy)
            aggressive=disk["state"]!="NORMAL"
            meta=await cleanup_control_metadata(pool)
            artifact_gc=await drain_owned_artifacts(pool,LocalArtifactStore(settings.ml_artifact_root))
            temps=cleanup_owned_temp_files(root,3600 if aggressive else 86400)
            strategy=cleanup_strategy_cache(pathlib.Path(settings.strategy_cache_dir),
                                            86400 if aggressive else 7*86400)
            archive=cleanup_orphan_archive_files(pathlib.Path(settings.archive_root),
                                                 3600 if aggressive else 86400)
            install_root=pathlib.Path(os.environ.get("ProgramFiles",r"C:\\Program Files"))/"BybitClusterGrid"
            # Keep current + rollback target protected; bound reproducible release/update debris.
            releases=cleanup_release_storage(install_root,root,keep_recent=2,
                                             older_than_seconds=3600 if aggressive else 86400)
            pglogs=cleanup_owned_postgres_logs(root,3*86400 if aggressive else 14*86400)
            if not await market_work_allowed(pool):
                continue
            pgstats=await maintain_postgres_statistics(pool)
            bloated=[{"table":x["relname"],"dead_ratio":x["dead_ratio"],
                      "total_bytes":int(x["total_bytes"])}
                     for x in pgstats
                     if x["dead_ratio"]>=0.20 and int(x["n_dead_tup"] or 0)>=10000]
            if bloated:
                log.warning("postgres table bloat pressure detected",extra={
                    "event":"postgres_bloat_pressure","component":str(bloated)})
            schema=await schema_type_audit(pool)
            if not schema["ok"]:
                log.error("database schema type drift detected",extra={
                    "event":"schema_type_drift","component":str(schema)})
            log.info("maintenance completed",extra={
                "event":"maintenance_complete",
                "component":str({"metadata":meta,"temp_files":temps,"strategy_cache":strategy,
                                 "archive_orphans":archive,"release_cleanup":releases,"postgres_logs":pglogs,
                                 "pg_tables":len(pgstats),"pg_bloat_alerts":len(bloated),
                                 "disk":disk["state"],"disk_free_gb":round(disk["free_gb"],2),
                                 "schema_ok":schema["ok"]}),
            })
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("maintenance failed",extra={"event":"maintenance_failed"})
        await asyncio.sleep(3600)
