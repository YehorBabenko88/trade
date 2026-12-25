import asyncio, logging, os
from datetime import timedelta
from .retention_v2 import cleanup_dataset_safe,retention_backlog,bound_historical_levels,LEVELS_MAX_PER_SERIES
from .runtime_gate import market_work_allowed
log=logging.getLogger("retention")

# While the fleet is not ACTIVE, re-check the gate this often.
PAUSED_POLL_SECONDS=60

RETENTION_DEFAULTS={
    "market_events": 7,
    "orderbook_snapshots": 14,
    "footprint_1m": 30,
    "candles_1m": 3650,
    # Funding, open interest and ratios are inputs of the whole-history strategy
    # journal: they live as long as the candles.
    "derivatives_metrics": 3650,
    # D-2: derived tables live as long as the trade candles they come from.
    "market_features_1m": 3650,
    "level_events": 3650,
    "poc_lifecycle": 3650,
}

async def ensure_retention_schema(pool):
    async with pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS analysis_watermarks(
          dataset text NOT NULL,
          symbol text NOT NULL,
          analyzed_through timestamptz NOT NULL,
          updated_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(dataset,symbol)
        );
        CREATE TABLE IF NOT EXISTS retention_runs(
          id bigserial PRIMARY KEY,
          started_at timestamptz NOT NULL DEFAULT now(),
          finished_at timestamptz,
          dataset text NOT NULL,
          deleted_rows bigint NOT NULL DEFAULT 0,
          cutoff timestamptz,
          status text NOT NULL,
          details jsonb NOT NULL DEFAULT '{}'::jsonb
        );
        """)

async def set_watermark(pool,dataset,symbol,analyzed_through):
    async with pool.acquire() as c:
        await c.execute("""
        INSERT INTO analysis_watermarks(dataset,symbol,analyzed_through)
        VALUES($1,$2,$3)
        ON CONFLICT(dataset,symbol) DO UPDATE SET
          analyzed_through=GREATEST(analysis_watermarks.analyzed_through,EXCLUDED.analyzed_through),
          updated_at=now()
        """,dataset,symbol,analyzed_through)

async def cleanup_dataset(pool,dataset,retention_days,batch_size=10000,*,gate=None):
    """Compatibility entry point. All deletion is consumer-safe and hold-aware."""
    if dataset not in RETENTION_DEFAULTS:
        raise ValueError(f"unsupported dataset {dataset}")
    if gate is None:
        return await cleanup_dataset_safe(pool,dataset,retention_days,batch_size)
    return await cleanup_dataset_safe(pool,dataset,retention_days,batch_size,gate=gate)

async def cleanup_all(pool,overrides=None,*,batch_size=10000,gate=None):
    """``gate`` (``async gate(executor) -> bool``) is checked before each dataset
    and between delete batches/days; a pause ends the pass with partial counts."""
    cfg=dict(RETENTION_DEFAULTS)
    if overrides: cfg.update(overrides)
    out={}
    for dataset,days in cfg.items():
        if gate is not None and not await gate(pool):
            break
        out[dataset]=await cleanup_dataset(pool,dataset,days,batch_size=batch_size,gate=gate)
    return out


async def cleanup_bounded(pool,settings,*,gate=None):
    """Count bound of historical_levels and terminal paper-order retention, both gated."""
    from .paper_trading import prune_terminal_orders
    out={}
    if gate is not None and not await gate(pool):
        return out
    if await pool.fetchval("SELECT to_regclass('historical_levels')") is not None:
        out["historical_levels"]=await bound_historical_levels(
            pool,getattr(settings,"retention_levels_max_per_series",LEVELS_MAX_PER_SERIES),
            getattr(settings,"retention_batch_size",10000),gate=gate)
    if gate is not None and not await gate(pool):
        return out
    from .paper_trading import PAPER_ORDER_RETENTION_DAYS
    out["paper_orders"]=await prune_terminal_orders(
        pool,getattr(settings,"retention_paper_orders_days",PAPER_ORDER_RETENTION_DAYS),gate=gate)
    return out


async def retention_scheduler(pool,settings):
    if not settings.retention_enabled:
        log.info("retention disabled",extra={"event":"retention_disabled"})
        return
    overrides={
        "market_events":settings.retention_market_events_days,
        "orderbook_snapshots":settings.retention_orderbook_snapshots_days,
        "footprint_1m":settings.retention_footprint_days,
        "derivatives_metrics":settings.retention_derivatives_days,
        "market_features_1m":getattr(settings,"retention_features_days",RETENTION_DEFAULTS["market_features_1m"]),
        "level_events":getattr(settings,"retention_level_events_days",RETENTION_DEFAULTS["level_events"]),
        "poc_lifecycle":getattr(settings,"retention_poc_lifecycle_days",RETENTION_DEFAULTS["poc_lifecycle"]),
    }
    while True:
        try:
            # Fleet pause/stop: control-side deletion waits for ACTIVE like archive work.
            if not await market_work_allowed(pool):
                await asyncio.sleep(PAUSED_POLL_SECONDS)
                continue
            result=await cleanup_all(pool,overrides,batch_size=settings.retention_batch_size,
                                     gate=market_work_allowed)
            result.update(await cleanup_bounded(pool,settings,gate=market_work_allowed))
            backlog={}
            for dataset,days in dict(RETENTION_DEFAULTS,**overrides).items():
                if not await market_work_allowed(pool):
                    break
                backlog[dataset]=await retention_backlog(pool,dataset,days)
            blocked={k:v for k,v in backlog.items() if v>0}
            if blocked:
                log.warning("retention backlog remains past policy age",extra={
                    "event":"retention_backlog","component":str(blocked)})
            log.info("automatic retention completed",extra={
                "event":"retention_complete",
                "component":str({"deleted":result,"backlog":backlog})
            })
        except Exception:
            log.exception("automatic retention failed",extra={"event":"retention_failed"})
        await asyncio.sleep(max(5,settings.retention_interval_minutes)*60)
