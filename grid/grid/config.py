from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import SecretStr, field_validator
import re

class Settings(BaseSettings):
    grid_coordination_mode: str = 'legacy'
    grid_ha_required: bool = False
    grid_coordination_isolated_lab: bool = False
    grid_control_node_id: str = ''
    grid_leader_lease_seconds: int = 20
    grid_leader_renew_seconds: float = 5
    grid_leader_cleanup_timeout_seconds: float = 5
    consul_endpoints: tuple[str, ...] = ()
    consul_namespace: str = ''
    consul_acl_token: SecretStr = SecretStr('')
    consul_ca_bundle: str | None = None
    consul_client_certificate: str | None = None
    consul_client_key: str | None = None
    consul_ttl_seconds: int = 15
    consul_request_timeout: float = 2

    role: str = "worker"
    node_role: str = "WORKER"
    coordinator_url: str = "http://127.0.0.1:8765"
    grid_shared_token: str = ""
    # Scoped CONTROL-side tokens (audit H1). GRID_READ_TOKEN permits only the
    # read endpoints Terminan uses; GRID_OPERATOR_TOKEN adds exactly Terminan's
    # buttons (fleet pause/resume, node pause/resume/restart, compute job
    # submit/cancel, runtime policy). Neither is accepted on worker endpoints.
    grid_read_token: str = ""
    grid_operator_token: str = ""
    enrollment_token: str = ""
    tailscale_oauth_client_id: str = ""
    tailscale_oauth_client_secret: str = ""
    tailscale_node_tags: str = "tag:grid-node"
    tailscale_control_tags: str = "tag:grid-control"
    node_credential: str = ""
    postgres_dsn: str = ""
    bybit_ws_url: str = "wss://stream.bybit.com/v5/public/linear"
    bybit_rest_url: str = "https://api.bybit.com"
    # Bitcoin only for now. MARKET_SYMBOLS='["BTCUSDT","ETHUSDT"]' widens it, [] means all.
    market_symbols: tuple[str, ...] = ("BTCUSDT",)
    # Node ids that may work for this CONTROL; empty: every enrolled node.
    allowed_nodes: tuple[str, ...] = ()

    @field_validator("market_symbols")
    @classmethod
    def validate_market_symbols(cls, symbols):
        if len(set(symbols)) != len(symbols) or any(
            not re.fullmatch(r"[A-Z0-9]{2,30}", symbol) for symbol in symbols
        ):
            raise ValueError("market_symbols must contain unique uppercase instrument symbols")
        return symbols

    @field_validator("allowed_nodes")
    @classmethod
    def validate_allowed_nodes(cls, nodes):
        if len(set(nodes)) != len(nodes) or any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", node) for node in nodes
        ):
            raise ValueError("allowed_nodes must contain unique node ids")
        return nodes

    bybit_archive_base_url: str = "https://public.bybit.com/trading"
    archive_root: str = "C:/ProgramData/BybitClusterGrid/archive-cache"
    archive_probe_days: int = 30
    # Most order book days replayed at once on the archive PC (one CPU core and up
    # to two day files on disk each); fewer run while the PC has less headroom
    # (grid.orderbook_lanes). 0 turns the order book archive off.
    orderbook_archive_lanes: int = 2
    # Download the next day while the previous one replays (network and CPU overlap).
    orderbook_archive_prefetch: bool = True
    orderbook_scalp_enabled: bool = True
    bybit_orderbook_base_url: str = "https://quote-saver.bycsi.com/orderbook/linear"
    # Parallel archive downloads on one PC scale with its measured capacity
    # (grid.download_lanes); this caps them. REST backfill stays one lane per PC.
    archive_max_lanes: int = 6  # the service pool has 10 connections
    # Fleet-wide cap on archive days written into PostgreSQL at once: downloads
    # stay parallel on every PC, materialization queues for one of these slots.
    archive_materialize_slots: int = 4
    # Jobs running at once across all PCs (Math backtests, ML). The old fixed
    # limit was 4, which left most of a six-PC fleet idle.
    compute_max_concurrent_jobs: int = 24
    resource_cpu_limit: float = 75
    resource_ram_limit: float = 78
    resource_disk_free_gb: float = 25
    disk_soft_free_gb: float = 35
    disk_hard_free_gb: float = 20
    disk_emergency_free_gb: float = 8
    resource_reserve_cores: int = 2
    heartbeat_seconds: int = 10
    rebalance_seconds: int = 30
    assignment_max_churn_fraction: float = 0.10
    spool_max_gb: float = 8.0
    spool_critical_ratio: float = 0.90
    cluster_interval_seconds: int = 60
    microstructure_snapshot_ms: int = 250
    micro_tape_bucket_ms: int = 250
    micro_event_spool_max_gb: float = 4.0
    replay_minute_per_second: float = 25.0
    replay_micro_per_second: float = 100.0
    replay_start_jitter_seconds: float = 5.0
    replay_minute_fast_per_second: float = 60.0
    replay_micro_fast_per_second: float = 250.0
    replay_minute_slow_per_second: float = 8.0
    replay_micro_slow_per_second: float = 30.0
    replay_db_latency_slow_ms: float = 75.0
    replay_db_latency_pause_ms: float = 250.0
    telegram_bot_token: str = ""
    telegram_allowed_chat_ids: str = ""
    retention_enabled: bool = True
    retention_interval_minutes: int = 60
    retention_batch_size: int = 10000
    retention_market_events_days: int = 7
    retention_orderbook_snapshots_days: int = 14
    retention_footprint_days: int = 30
    # Live market events (order book snapshots, walls, tape) packed into compressed
    # 5-minute blocks before retention deletes them (grid.market_event_blocks).
    # Blocks are kept while their total stays under the budget and the data disk is
    # not at HARD/EMERGENCY; the oldest whole days go first.
    market_event_pack_enabled: bool = True
    market_event_block_seconds: int = 300
    market_event_pack_lag_minutes: int = 10
    market_event_block_budget_gb: float = 200.0
    market_event_block_min_keep_days: int = 1
    # Per-minute order book aggregates (orderbook_minute_1m): depth buckets of N ticks.
    orderbook_aggregate_bucket_ticks: int = 10
    orderbook_aggregate_retention_days: int = 3650
    retention_derivatives_days: int = 3650
    # D-2 / G-3 (docs/DB-AUDIT.md): derived tables as long as candles_1m; levels by count.
    retention_features_days: int = 3650
    retention_level_events_days: int = 3650
    retention_poc_lifecycle_days: int = 3650
    retention_levels_max_per_series: int = 100_000
    retention_paper_orders_days: int = 730
    strategy_cache_dir: str = "runtime_strategies"
    # Directory of run_guards.py reports (<dir>/<SYMBOL>/entry-guards.json); empty: not served.
    entry_guard_report_dir: str = ""
    ml_artifact_root: str = "C:/ProgramData/BybitClusterGrid/ml-artifacts"
    ml_job_timeout_seconds: int = 21600
    ml_job_ram_limit_mb: int = 8192
    # Math compute jobs (math.backtest.v1): interpreter that has the Math
    # package installed ("" = this interpreter) and per-job ceilings.
    math_python: str = ""
    math_job_timeout_seconds: int = 3600
    math_job_ram_limit_mb: int = 4096
    strategy_job_timeout_seconds: int = 21600
    strategy_cpu_soft_limit: float = 60
    strategy_ram_soft_limit: float = 72
    strategy_ram_limit_mb: int = 4096
    strategy_disk_free_gb: float = 30
    strategy_db_active_limit: int = 20
    strategy_poll_seconds: int = 3
    offline_warn_hours: int = 24
    scientific_composition_enabled: bool = True
    # Research lab (regions/hypotheses/test results from Terminan): newest kept per symbol and kind.
    research_lab_keep_per_symbol: int = 200
    quarantine_days: int = 3
    decommission_days: int = 7
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()
