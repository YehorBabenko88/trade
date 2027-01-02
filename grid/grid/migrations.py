import logging
from .telegram_ingress_migration import MIGRATION49SQL
from .history_analysis import SCHEMA as HISTORY_ANALYSIS_SQL, RULES_SCHEMA as HISTORY_RULES_SQL
from .strategy_journal import SCHEMA as STRATEGY_JOURNAL_SQL
from .orderbook_archive import SCHEMA as ORDERBOOK_ARCHIVE_SQL
from .orderbook_archive import FILES_SCHEMA as ORDERBOOK_FILES_SQL
from .pattern_events import SCHEMA as PATTERN_EVENTS_SQL
from .cluster_history import SCHEMA as CLUSTER_HISTORY_SQL
from .untouched import SCHEMA as UNTOUCHED_SQL
from .strategy_journal import DETAIL_SCHEMA as TRADE_DETAILS_SQL, CONFIG_SCHEMA as CONFIG_STATS_SQL
from .footprint_compaction import PRUNED_SCHEMA, SCHEMA as FOOTPRINT_COMPACTION_SQL
from .series_research import SCHEMA as SERIES_RESEARCH_SQL
from .research_lab import SCHEMA as RESEARCH_LAB_SQL
from .paper_trading import SCHEMA as PAPER_TRADING_SQL
from .research_experiments import SCHEMA as RESEARCH_EXPERIMENTS_SQL
from .strategy_forward import SCHEMA as STRATEGY_FORWARD_SQL
from .research_campaigns import SCHEMA as RESEARCH_CAMPAIGNS_SQL
from .market_event_blocks import SCHEMA as MARKET_EVENT_BLOCKS_SQL
from .retention_v2 import MARKET_EVENTS_SQL
from .research_rules import SCHEMA as RESEARCH_RULES_SQL
from .simulation_learning import SCHEMA as SIMULATION_LEARNING_SQL
from .simulation_learning import POLICY_SCHEMA as SIMULATION_LEARNING_POLICY_SQL
from .simulation_learning import SAMPLING_SCHEMA as SIMULATION_LEARNING_SAMPLING_SQL
from .research_orchestrator import SCHEMA_64 as RESEARCH_ORCHESTRATOR_SQL, SCHEMA_65 as RESEARCH_ORCHESTRATOR_LLM_SQL
log=logging.getLogger("migrations")

MIGRATIONS=[
(1,"baseline_jsonb_extensible",[
"ALTER TABLE candles_1m ADD COLUMN IF NOT EXISTS extra jsonb NOT NULL DEFAULT '{}'::jsonb",
"ALTER TABLE footprint_1m ADD COLUMN IF NOT EXISTS extra jsonb NOT NULL DEFAULT '{}'::jsonb",
]),
(2,"market_microstructure_tables",[
"""CREATE TABLE IF NOT EXISTS orderbook_snapshots(
symbol text NOT NULL, ts timestamptz NOT NULL, best_bid numeric, best_ask numeric, spread numeric,
bid_depth numeric, ask_depth numeric, imbalance numeric, walls jsonb NOT NULL DEFAULT '[]'::jsonb,
book jsonb NOT NULL DEFAULT '{}'::jsonb, extra jsonb NOT NULL DEFAULT '{}'::jsonb, PRIMARY KEY(symbol,ts))""",
"""CREATE TABLE IF NOT EXISTS derivatives_metrics(
symbol text NOT NULL, ts timestamptz NOT NULL, open_interest numeric, funding_rate numeric,
mark_price numeric, index_price numeric, basis numeric, extra jsonb NOT NULL DEFAULT '{}'::jsonb,
PRIMARY KEY(symbol,ts))"""
]),
(3,"minute_data_quality",[
"ALTER TABLE candles_1m ADD COLUMN IF NOT EXISTS quality_status text NOT NULL DEFAULT 'UNKNOWN'",
"ALTER TABLE candles_1m ADD COLUMN IF NOT EXISTS quality_reasons jsonb NOT NULL DEFAULT '[]'::jsonb",
"CREATE INDEX IF NOT EXISTS candles_1m_quality_idx ON candles_1m(quality_status,ts DESC)"
]),
(4,"market_features_1m",[
"""CREATE TABLE IF NOT EXISTS market_features_1m(
symbol text NOT NULL, ts timestamptz NOT NULL, eligible boolean NOT NULL,
quality_status text NOT NULL, features jsonb NOT NULL, capabilities jsonb NOT NULL,
built_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(symbol,ts))""",
"CREATE INDEX IF NOT EXISTS market_features_1m_eligible_idx ON market_features_1m(eligible,ts DESC)"
]),
(5,"volatility_regime_columns",[
"ALTER TABLE market_features_1m ADD COLUMN IF NOT EXISTS regime text NOT NULL DEFAULT 'QUIET'",
"ALTER TABLE market_features_1m ADD COLUMN IF NOT EXISTS regime_score double precision NOT NULL DEFAULT 1.0",
"CREATE INDEX IF NOT EXISTS market_features_1m_regime_idx ON market_features_1m(regime,ts DESC)"
]),
(6,"poc_lifecycle",[
"""CREATE TABLE IF NOT EXISTS poc_lifecycle(
symbol text NOT NULL, source_ts timestamptz NOT NULL, poc_price numeric NOT NULL,
source_close numeric, source_regime text, source_features jsonb NOT NULL DEFAULT '{}'::jsonb,
status text NOT NULL DEFAULT 'NAKED', first_touch_ts timestamptz, first_touch_minutes integer,
first_touch_kind text, cross_ts timestamptz, acceptance_ts timestamptz,
touch_count integer NOT NULL DEFAULT 0, max_distance_pct double precision NOT NULL DEFAULT 0,
last_checked_ts timestamptz, PRIMARY KEY(symbol,source_ts))""",
"CREATE INDEX IF NOT EXISTS poc_lifecycle_open_idx ON poc_lifecycle(symbol,status,source_ts)"
]),
(7,"historical_level_events",[
"""CREATE TABLE IF NOT EXISTS historical_levels(
symbol text NOT NULL, timeframe text NOT NULL, level_kind text NOT NULL,
source_ts timestamptz NOT NULL, price numeric NOT NULL, active boolean NOT NULL DEFAULT true,
first_cross_ts timestamptz, test_count integer NOT NULL DEFAULT 0,
PRIMARY KEY(symbol,timeframe,level_kind,source_ts))""",
"""CREATE TABLE IF NOT EXISTS level_events(
id bigserial PRIMARY KEY, symbol text NOT NULL, timeframe text NOT NULL, level_kind text NOT NULL,
source_ts timestamptz NOT NULL, level_price numeric NOT NULL, event_ts timestamptz NOT NULL,
event_type text NOT NULL, direction text, pre_features jsonb NOT NULL DEFAULT '{}'::jsonb,
event_features jsonb NOT NULL DEFAULT '{}'::jsonb, outcome jsonb NOT NULL DEFAULT '{}'::jsonb)""",
"CREATE INDEX IF NOT EXISTS level_events_lookup_idx ON level_events(symbol,timeframe,event_type,event_ts DESC)"
]),
(8,"historical_level_availability",[
"ALTER TABLE historical_levels ADD COLUMN IF NOT EXISTS available_ts timestamptz",
"CREATE INDEX IF NOT EXISTS historical_levels_active_idx ON historical_levels(symbol,active,timeframe,price)"
]),
(9,"level_event_idempotency",[
"CREATE UNIQUE INDEX IF NOT EXISTS level_events_unique_event_idx ON level_events(symbol,timeframe,level_kind,source_ts,event_ts,event_type)"
]),
(10,"observer_recovery_state",[
"""CREATE TABLE IF NOT EXISTS observer_checkpoints(
observer text NOT NULL, symbol text NOT NULL, last_ts timestamptz,
state jsonb NOT NULL DEFAULT '{}'::jsonb, updated_at timestamptz NOT NULL DEFAULT now(),
PRIMARY KEY(observer,symbol))""",
"ALTER TABLE level_events ADD COLUMN IF NOT EXISTS quality_status text NOT NULL DEFAULT 'UNKNOWN'",
"ALTER TABLE level_events ADD COLUMN IF NOT EXISTS completeness double precision NOT NULL DEFAULT 0",
"ALTER TABLE level_events ADD COLUMN IF NOT EXISTS ml_eligible boolean NOT NULL DEFAULT false"
]),
(11,"ml_event_samples",[
"""CREATE TABLE IF NOT EXISTS ml_event_samples(
sample_id bigserial PRIMARY KEY, symbol text NOT NULL, event_id bigint REFERENCES level_events(id),
sample_type text NOT NULL, feature_ts timestamptz NOT NULL, event_ts timestamptz NOT NULL,
features jsonb NOT NULL, instrument_features jsonb NOT NULL DEFAULT '{}'::jsonb,
target jsonb NOT NULL DEFAULT '{}'::jsonb, target_ready boolean NOT NULL DEFAULT false,
quality_status text NOT NULL, split_group text, created_at timestamptz NOT NULL DEFAULT now())""",
"CREATE UNIQUE INDEX IF NOT EXISTS ml_event_samples_event_type_idx ON ml_event_samples(event_id,sample_type)",
"CREATE INDEX IF NOT EXISTS ml_event_samples_train_idx ON ml_event_samples(target_ready,quality_status,event_ts)"
]),
(12,"ml_orchestrator_concurrency",[
"""CREATE TABLE IF NOT EXISTS ml_jobs(
id uuid PRIMARY KEY, job_type text NOT NULL, payload jsonb NOT NULL DEFAULT '{}'::jsonb,
status text NOT NULL DEFAULT 'queued', priority integer NOT NULL DEFAULT 100,
lease_owner text, lease_until timestamptz, attempts integer NOT NULL DEFAULT 0,
dataset_cutoff timestamptz, created_at timestamptz NOT NULL DEFAULT now(),
started_at timestamptz, finished_at timestamptz, error text)""",
"CREATE INDEX IF NOT EXISTS ml_jobs_claim_idx ON ml_jobs(status,priority,created_at)",
"""CREATE TABLE IF NOT EXISTS dataset_snapshots(
id uuid PRIMARY KEY, purpose text NOT NULL, cutoff_ts timestamptz NOT NULL,
created_at timestamptz NOT NULL DEFAULT now(), created_by text NOT NULL,
criteria jsonb NOT NULL DEFAULT '{}'::jsonb, status text NOT NULL DEFAULT 'ready')""",
"""CREATE TABLE IF NOT EXISTS service_leases(
service_key text PRIMARY KEY, owner text NOT NULL, lease_until timestamptz NOT NULL,
heartbeat_at timestamptz NOT NULL DEFAULT now(), metadata jsonb NOT NULL DEFAULT '{}'::jsonb)"""
]),
(13,"ml_artifact_lifecycle",[
"""CREATE TABLE IF NOT EXISTS ml_artifacts(
id uuid PRIMARY KEY, artifact_type text NOT NULL, owner_job uuid,
storage_uri text NOT NULL, bytes bigint NOT NULL DEFAULT 0,
status text NOT NULL DEFAULT 'ACTIVE', reusable boolean NOT NULL DEFAULT false,
expires_at timestamptz, last_used_at timestamptz NOT NULL DEFAULT now(),
created_at timestamptz NOT NULL DEFAULT now(), metadata jsonb NOT NULL DEFAULT '{}'::jsonb)""",
"CREATE INDEX IF NOT EXISTS ml_artifacts_gc_idx ON ml_artifacts(status,reusable,expires_at,last_used_at)"
]),
(14,"ml_lifecycle_registry",[
"ALTER TABLE dataset_snapshots ADD COLUMN IF NOT EXISTS dataset_hash text",
"ALTER TABLE dataset_snapshots ADD COLUMN IF NOT EXISTS sample_count bigint NOT NULL DEFAULT 0",
"ALTER TABLE dataset_snapshots ADD COLUMN IF NOT EXISTS feature_version text",
"""CREATE TABLE IF NOT EXISTS model_registry(
id uuid PRIMARY KEY, model_family text NOT NULL, symbol_scope jsonb NOT NULL DEFAULT '[]'::jsonb,
dataset_id uuid NOT NULL REFERENCES dataset_snapshots(id), parent_model_id uuid,
status text NOT NULL DEFAULT 'CANDIDATE', artifact_id uuid,
code_version text, feature_version text, hyperparameters jsonb NOT NULL DEFAULT '{}'::jsonb,
created_at timestamptz NOT NULL DEFAULT now(), promoted_at timestamptz)""",
"""CREATE TABLE IF NOT EXISTS model_evaluations(
id uuid PRIMARY KEY, model_id uuid NOT NULL REFERENCES model_registry(id),
stage text NOT NULL, dataset_id uuid REFERENCES dataset_snapshots(id),
metrics jsonb NOT NULL, passed boolean NOT NULL, evaluator_version text,
created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(model_id,stage,dataset_id))""",
"""CREATE TABLE IF NOT EXISTS shadow_predictions(
model_id uuid NOT NULL REFERENCES model_registry(id), symbol text NOT NULL,
event_ts timestamptz NOT NULL, setup_type text NOT NULL, prediction jsonb NOT NULL,
outcome jsonb, evaluated_at timestamptz, PRIMARY KEY(model_id,symbol,event_ts,setup_type))"""
]),
(15,"immutable_dataset_membership",[
"""CREATE TABLE IF NOT EXISTS dataset_samples(
dataset_id uuid NOT NULL REFERENCES dataset_snapshots(id) ON DELETE CASCADE,
sample_id bigint NOT NULL REFERENCES ml_event_samples(sample_id),
ordinal bigint NOT NULL, PRIMARY KEY(dataset_id,sample_id), UNIQUE(dataset_id,ordinal))"""
]),
(16,"consumer_safe_retention_and_control_state",[
"""CREATE TABLE IF NOT EXISTS consumer_watermarks(
dataset text NOT NULL, consumer text NOT NULL, symbol text NOT NULL,
consumed_through timestamptz NOT NULL, required boolean NOT NULL DEFAULT true,
updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(dataset,consumer,symbol))""",
"""CREATE TABLE IF NOT EXISTS retention_holds(
id uuid PRIMARY KEY, dataset text NOT NULL, symbol text, from_ts timestamptz,
through_ts timestamptz, reason text NOT NULL, owner_type text NOT NULL,
owner_id text NOT NULL, expires_at timestamptz, created_at timestamptz NOT NULL DEFAULT now())""",
"CREATE INDEX IF NOT EXISTS retention_holds_lookup_idx ON retention_holds(dataset,symbol,from_ts,through_ts)",
"""CREATE TABLE IF NOT EXISTS replicated_control_state(
state_key text PRIMARY KEY, value jsonb NOT NULL, version bigint NOT NULL DEFAULT 1,
updated_at timestamptz NOT NULL DEFAULT now(), updated_by text NOT NULL)"""
]),
(17,"integrity_repair_state",[
"""CREATE TABLE IF NOT EXISTS integrity_repairs(
id uuid PRIMARY KEY,node_id text NOT NULL,target_version text NOT NULL,
status text NOT NULL DEFAULT 'queued',required_health_acks integer NOT NULL DEFAULT 3,
health_acks integer NOT NULL DEFAULT 0,previous_version text,
files jsonb NOT NULL DEFAULT '[]'::jsonb,created_at timestamptz NOT NULL DEFAULT now(),
deadline timestamptz NOT NULL DEFAULT now()+interval '10 minutes',last_error text)""",
"CREATE INDEX IF NOT EXISTS integrity_repairs_node_status_idx ON integrity_repairs(node_id,status,created_at DESC)"
]),
(18,"ml_fencing_immutable_payloads_and_label_horizon",[
"ALTER TABLE ml_jobs ADD COLUMN IF NOT EXISTS lease_generation bigint NOT NULL DEFAULT 0",
"ALTER TABLE ml_jobs ADD COLUMN IF NOT EXISTS max_attempts integer NOT NULL DEFAULT 5",
"ALTER TABLE ml_jobs ADD COLUMN IF NOT EXISTS not_before timestamptz",
"ALTER TABLE ml_event_samples ADD COLUMN IF NOT EXISTS label_end_ts timestamptz",
"""CREATE TABLE IF NOT EXISTS dataset_sample_payloads(
dataset_id uuid NOT NULL REFERENCES dataset_snapshots(id) ON DELETE CASCADE,
sample_id bigint NOT NULL,ordinal bigint NOT NULL,payload jsonb NOT NULL,
payload_hash text NOT NULL,event_ts timestamptz NOT NULL,feature_ts timestamptz NOT NULL,
label_end_ts timestamptz,split_group text,
PRIMARY KEY(dataset_id,sample_id),UNIQUE(dataset_id,ordinal))""",
"CREATE INDEX IF NOT EXISTS dataset_payload_event_idx ON dataset_sample_payloads(dataset_id,event_ts,ordinal)"
]),
(19,"ml_job_deduplication",[
"ALTER TABLE ml_jobs ADD COLUMN IF NOT EXISTS dedupe_key text",
"""CREATE UNIQUE INDEX IF NOT EXISTS ml_jobs_active_dedupe_idx ON ml_jobs(dedupe_key)
WHERE dedupe_key IS NOT NULL AND status IN ('queued','assigned','running')"""
]),
(20,"ml_resource_reservations",[
"""CREATE TABLE IF NOT EXISTS ml_resource_reservations(
job_id uuid PRIMARY KEY REFERENCES ml_jobs(id) ON DELETE CASCADE,
node_id text NOT NULL,cpu double precision NOT NULL,ram_gb double precision NOT NULL,
scratch_gb double precision NOT NULL,gpu boolean NOT NULL DEFAULT false,
lease_generation bigint NOT NULL DEFAULT 0,expires_at timestamptz NOT NULL,
created_at timestamptz NOT NULL DEFAULT now())""",
"CREATE INDEX IF NOT EXISTS ml_reservations_node_idx ON ml_resource_reservations(node_id,expires_at)"
]),
(21,"markov_transition_edge_results",[
"""CREATE TABLE IF NOT EXISTS markov_transition_edges(
dataset_id uuid REFERENCES dataset_snapshots(id),model_id uuid REFERENCES model_registry(id),
strategy_name text NOT NULL,symbol text NOT NULL DEFAULT '*',setup_type text NOT NULL,
state_from text NOT NULL,state_to text NOT NULL,trades bigint NOT NULL,net_pnl double precision NOT NULL,
expectancy double precision NOT NULL,hit_rate double precision NOT NULL,
created_at timestamptz NOT NULL DEFAULT now(),
PRIMARY KEY(dataset_id,model_id,strategy_name,symbol,setup_type,state_from,state_to))"""
]),
(22,"strategy_comparison_results",[
"""CREATE TABLE IF NOT EXISTS strategy_comparison_results(
dataset_id uuid REFERENCES dataset_snapshots(id),strategy_name text NOT NULL,variant text NOT NULL,
comparison_group text NOT NULL,metrics jsonb NOT NULL,incremental jsonb,uncertainty jsonb,
created_at timestamptz NOT NULL DEFAULT now(),
PRIMARY KEY(dataset_id,strategy_name,variant,comparison_group))"""
]),
(23,"historical_experiment_runs",[
"""CREATE TABLE IF NOT EXISTS historical_experiment_runs(
id uuid PRIMARY KEY,dataset_id uuid NOT NULL REFERENCES dataset_snapshots(id),
strategy_name text NOT NULL,status text NOT NULL DEFAULT 'queued',
config jsonb NOT NULL DEFAULT '{}'::jsonb,total_symbols integer NOT NULL DEFAULT 0,
completed_symbols integer NOT NULL DEFAULT 0,failed_symbols integer NOT NULL DEFAULT 0,
created_at timestamptz NOT NULL DEFAULT now(),started_at timestamptz,finished_at timestamptz,
last_error text)""",
"""CREATE TABLE IF NOT EXISTS historical_experiment_checkpoints(
run_id uuid NOT NULL REFERENCES historical_experiment_runs(id) ON DELETE CASCADE,
symbol text NOT NULL,status text NOT NULL DEFAULT 'queued',attempts integer NOT NULL DEFAULT 0,
started_at timestamptz,finished_at timestamptz,last_error text,
PRIMARY KEY(run_id,symbol))""",
"CREATE INDEX IF NOT EXISTS historical_experiment_cp_status_idx ON historical_experiment_checkpoints(run_id,status,symbol)"
]),
(24,"cold_start_backfill",[
"""CREATE TABLE IF NOT EXISTS ohlcv_1m(
symbol text NOT NULL,ts timestamptz NOT NULL,open numeric NOT NULL,high numeric NOT NULL,
low numeric NOT NULL,close numeric NOT NULL,volume numeric NOT NULL,turnover numeric,
source text NOT NULL DEFAULT 'BYBIT_REST',PRIMARY KEY(symbol,ts))""",
"CREATE INDEX IF NOT EXISTS ohlcv_1m_symbol_ts_idx ON ohlcv_1m(symbol,ts DESC)",
"""CREATE TABLE IF NOT EXISTS market_backfill_state(
symbol text NOT NULL,timeframe text NOT NULL DEFAULT '1',status text NOT NULL DEFAULT 'queued',
oldest_loaded_ts timestamptz,newest_loaded_ts timestamptz,next_end_ms bigint,
attempts integer NOT NULL DEFAULT 0,last_error text,updated_at timestamptz NOT NULL DEFAULT now(),
PRIMARY KEY(symbol,timeframe))""",
"CREATE INDEX IF NOT EXISTS market_backfill_status_idx ON market_backfill_state(status,updated_at)"
]),
(25,"market_data_capabilities",[
"""CREATE TABLE IF NOT EXISTS market_data_capabilities(
symbol text PRIMARY KEY,ohlcv_history text NOT NULL DEFAULT 'UNKNOWN',
trade_history text NOT NULL DEFAULT 'UNKNOWN',live_trades text NOT NULL DEFAULT 'UNKNOWN',
live_orderbook text NOT NULL DEFAULT 'UNKNOWN',footprint_history text NOT NULL DEFAULT 'UNKNOWN',
orderbook_history text NOT NULL DEFAULT 'UNAVAILABLE',
trade_history_from timestamptz,trade_history_through timestamptz,
updated_at timestamptz NOT NULL DEFAULT now(),details jsonb NOT NULL DEFAULT '{}'::jsonb)""",
"""CREATE TABLE IF NOT EXISTS trade_archive_backfill(
symbol text NOT NULL,archive_date date NOT NULL,status text NOT NULL DEFAULT 'queued',
source_uri text,bytes bigint,rows bigint,sha256 text,attempts integer NOT NULL DEFAULT 0,
last_error text,updated_at timestamptz NOT NULL DEFAULT now(),
PRIMARY KEY(symbol,archive_date))""",
"CREATE INDEX IF NOT EXISTS trade_archive_backfill_status_idx ON trade_archive_backfill(status,archive_date,symbol)"
]),
(26,"archive_compaction_manifests",[
"""CREATE TABLE IF NOT EXISTS archive_compaction_manifests(
symbol text NOT NULL,archive_date date NOT NULL,source_sha256 text NOT NULL,
source_rows bigint NOT NULL,derived_candles bigint NOT NULL,derived_footprint_rows bigint NOT NULL,
min_ts timestamptz,max_ts timestamptz,status text NOT NULL DEFAULT 'DERIVED',
verified_at timestamptz,raw_deleted_at timestamptz,details jsonb NOT NULL DEFAULT '{}'::jsonb,
PRIMARY KEY(symbol,archive_date))""",
"CREATE INDEX IF NOT EXISTS archive_compaction_status_idx ON archive_compaction_manifests(status,archive_date)"
]),
(27,"trade_archive_discovery",[
"""CREATE TABLE IF NOT EXISTS trade_archive_discovery(
symbol text PRIMARY KEY,status text NOT NULL DEFAULT 'queued',mode text,
earliest_date date,latest_date date,discovered_files integer NOT NULL DEFAULT 0,
last_scan_at timestamptz,last_error text,details jsonb NOT NULL DEFAULT '{}'::jsonb)""",
"CREATE INDEX IF NOT EXISTS trade_archive_discovery_status_idx ON trade_archive_discovery(status,last_scan_at)"
]),
(28,"legacy_bootstrap_import",[
"""CREATE TABLE IF NOT EXISTS legacy_bootstrap_imports(
source_id text PRIMARY KEY,source_path text NOT NULL,research_path text,
research_cutoff timestamptz,status text NOT NULL DEFAULT 'PENDING',
coverage_symbols integer NOT NULL DEFAULT 0,imported_candles bigint NOT NULL DEFAULT 0,
imported_levels bigint NOT NULL DEFAULT 0,imported_samples bigint NOT NULL DEFAULT 0,
manifest jsonb NOT NULL DEFAULT '{}'::jsonb,created_at timestamptz NOT NULL DEFAULT now(),
verified_at timestamptz,last_error text)""",
"""CREATE TABLE IF NOT EXISTS legacy_symbol_coverage(
source_id text NOT NULL REFERENCES legacy_bootstrap_imports(source_id) ON DELETE CASCADE,
symbol text NOT NULL,min_ts timestamptz,max_ts timestamptz,candles bigint NOT NULL,
gap_minutes bigint NOT NULL DEFAULT 0,coverage_fingerprint text NOT NULL,
PRIMARY KEY(source_id,symbol))""",
"""CREATE TABLE IF NOT EXISTS imported_historical_levels(
source_id text NOT NULL REFERENCES legacy_bootstrap_imports(source_id) ON DELETE CASCADE,
symbol text NOT NULL,timeframe text NOT NULL,level_type text NOT NULL,source_start timestamptz NOT NULL,
available_at timestamptz NOT NULL,price numeric NOT NULL,trigger numeric NOT NULL,
broken boolean NOT NULL,broken_at timestamptz,entries integer NOT NULL DEFAULT 0,
PRIMARY KEY(source_id,symbol,timeframe,level_type,source_start,price))""",
"""CREATE TABLE IF NOT EXISTS legacy_research_samples(
source_id text NOT NULL REFERENCES legacy_bootstrap_imports(source_id) ON DELETE CASCADE,
symbol text NOT NULL,sample_key text NOT NULL,sample_type text NOT NULL,event_ts timestamptz NOT NULL,
split text,payload jsonb NOT NULL,PRIMARY KEY(source_id,symbol,sample_key))""",
"CREATE INDEX IF NOT EXISTS legacy_research_samples_type_idx ON legacy_research_samples(sample_type,event_ts)"
]),
(29,"legacy_symbol_import_state",[
"ALTER TABLE legacy_symbol_coverage ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'PENDING'",
"ALTER TABLE legacy_symbol_coverage ADD COLUMN IF NOT EXISTS imported_candles bigint NOT NULL DEFAULT 0",
"ALTER TABLE legacy_symbol_coverage ADD COLUMN IF NOT EXISTS verified_at timestamptz",
"ALTER TABLE legacy_symbol_coverage ADD COLUMN IF NOT EXISTS last_error text"
]),
(30,"required_retention_consumer_registry",[
"""CREATE TABLE IF NOT EXISTS retention_consumers(
dataset text NOT NULL,consumer text NOT NULL,required boolean NOT NULL DEFAULT true,
active boolean NOT NULL DEFAULT true,created_at timestamptz NOT NULL DEFAULT now(),
updated_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(dataset,consumer))"""
]),
(31,"derived_minute_completion",[
"""CREATE TABLE IF NOT EXISTS derived_minute_state(
symbol text NOT NULL,ts timestamptz NOT NULL,status text NOT NULL DEFAULT 'DONE',
processed_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(symbol,ts))""",
"CREATE INDEX IF NOT EXISTS derived_minute_state_ts_idx ON derived_minute_state(ts)"
]),
(32,"pilot_bootstrap_state",[
"""CREATE TABLE IF NOT EXISTS pilot_bootstrap_state(
node_id text PRIMARY KEY,mode text NOT NULL DEFAULT 'PILOT_BOOTSTRAP',
phase text NOT NULL DEFAULT 'WAITING',paused boolean NOT NULL DEFAULT false,
progress numeric NOT NULL DEFAULT 0,source_path text,research_path text,
details jsonb NOT NULL DEFAULT '{}'::jsonb,updated_at timestamptz NOT NULL DEFAULT now(),
completed_at timestamptz,expansion_notified_at timestamptz)""",
"CREATE INDEX IF NOT EXISTS pilot_bootstrap_mode_idx ON pilot_bootstrap_state(mode,phase)"
]),
(33,"telegram_update_idempotency",[
"""CREATE TABLE IF NOT EXISTS telegram_updates(
update_id bigint PRIMARY KEY,chat_id text,command text,status text NOT NULL DEFAULT 'CLAIMED',
claimed_by text NOT NULL,claimed_at timestamptz NOT NULL DEFAULT now(),
completed_at timestamptz,error text)"""
]),
(34,"microstructure_research_capture",[
"""CREATE TABLE IF NOT EXISTS setup_candidates(
id bigserial PRIMARY KEY,symbol text NOT NULL,setup_type text NOT NULL,
direction text NOT NULL,detected_at timestamptz NOT NULL,reference_price numeric,
confidence double precision,features jsonb NOT NULL DEFAULT '{}'::jsonb,
state text NOT NULL DEFAULT 'DETECTED',invalidated_at timestamptz,
outcome jsonb NOT NULL DEFAULT '{}'::jsonb,created_at timestamptz NOT NULL DEFAULT now())""",
"CREATE INDEX IF NOT EXISTS setup_candidates_lookup_idx ON setup_candidates(setup_type,symbol,detected_at DESC)",
"CREATE INDEX IF NOT EXISTS setup_candidates_state_idx ON setup_candidates(state,detected_at DESC)"
]),
(35,"hot_table_autovacuum_policy",[
"ALTER TABLE market_events SET (autovacuum_vacuum_scale_factor=0.02,autovacuum_analyze_scale_factor=0.01,autovacuum_vacuum_threshold=1000)",
"ALTER TABLE orderbook_snapshots SET (autovacuum_vacuum_scale_factor=0.02,autovacuum_analyze_scale_factor=0.01,autovacuum_vacuum_threshold=1000)",
"ALTER TABLE footprint_1m SET (autovacuum_vacuum_scale_factor=0.03,autovacuum_analyze_scale_factor=0.02,autovacuum_vacuum_threshold=1000)",
"ALTER TABLE dataset_sample_payloads SET (autovacuum_vacuum_scale_factor=0.02,autovacuum_analyze_scale_factor=0.01,autovacuum_vacuum_threshold=500)",
"ALTER TABLE ml_jobs SET (autovacuum_vacuum_scale_factor=0.05,autovacuum_analyze_scale_factor=0.02,autovacuum_vacuum_threshold=100)",
"ALTER TABLE dataset_snapshots SET (autovacuum_vacuum_scale_factor=0.05,autovacuum_analyze_scale_factor=0.02,autovacuum_vacuum_threshold=100)"
]),
(36,"micro_agent_research",[
"""CREATE TABLE IF NOT EXISTS micro_agent_signals(
id bigserial PRIMARY KEY,symbol text NOT NULL,event_ts timestamptz NOT NULL,
agent text NOT NULL,state text NOT NULL,score double precision NOT NULL,
direction smallint NOT NULL DEFAULT 0,features jsonb NOT NULL DEFAULT '{}'::jsonb,
created_at timestamptz NOT NULL DEFAULT now())""",
"CREATE INDEX IF NOT EXISTS micro_agent_signals_lookup_idx ON micro_agent_signals(symbol,agent,event_ts DESC)",
"""CREATE TABLE IF NOT EXISTS micro_pattern_candidates(
id bigserial PRIMARY KEY,symbol text NOT NULL,event_ts timestamptz NOT NULL,
pattern_key text NOT NULL,direction smallint NOT NULL DEFAULT 0,strength double precision NOT NULL,
agents jsonb NOT NULL DEFAULT '[]'::jsonb,features jsonb NOT NULL DEFAULT '{}'::jsonb,
outcome jsonb NOT NULL DEFAULT '{}'::jsonb,outcome_ready boolean NOT NULL DEFAULT false,
research_only boolean NOT NULL DEFAULT true,created_at timestamptz NOT NULL DEFAULT now())""",
"CREATE INDEX IF NOT EXISTS micro_pattern_candidates_eval_idx ON micro_pattern_candidates(outcome_ready,pattern_key,event_ts)"
]),
(37,"scientific_hypothesis_memory",[
"""CREATE TABLE IF NOT EXISTS scientific_hypotheses(
id uuid PRIMARY KEY,fingerprint text NOT NULL UNIQUE,method text NOT NULL,pattern text NOT NULL,
horizon_ms integer NOT NULL,direction smallint NOT NULL,feature_version text NOT NULL,
definition jsonb NOT NULL,status text NOT NULL DEFAULT 'CANDIDATE',
research_only boolean NOT NULL DEFAULT true,first_seen_at timestamptz NOT NULL DEFAULT now(),
updated_at timestamptz NOT NULL DEFAULT now(),validated_at timestamptz,rejected_at timestamptz)""",
"CREATE INDEX IF NOT EXISTS scientific_hypotheses_status_idx ON scientific_hypotheses(status,updated_at DESC)",
"""CREATE TABLE IF NOT EXISTS scientific_hypothesis_evidence(
id uuid PRIMARY KEY,hypothesis_id uuid NOT NULL REFERENCES scientific_hypotheses(id) ON DELETE CASCADE,
experiment_key text NOT NULL,symbol text NOT NULL,regime text NOT NULL,split_key text NOT NULL,
sample_count bigint NOT NULL,mean_return_bps double precision NOT NULL,
hit_rate double precision NOT NULL,cost_bps double precision NOT NULL DEFAULT 0,
dataset_cutoff timestamptz,passed boolean NOT NULL,metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
created_at timestamptz NOT NULL DEFAULT now(),
UNIQUE(hypothesis_id,experiment_key))""",
"CREATE INDEX IF NOT EXISTS scientific_evidence_lookup_idx ON scientific_hypothesis_evidence(hypothesis_id,created_at)",
"""CREATE TABLE IF NOT EXISTS scientific_negative_memory(
fingerprint text PRIMARY KEY,reason text NOT NULL,evidence_count bigint NOT NULL DEFAULT 0,
cooldown_until timestamptz,details jsonb NOT NULL DEFAULT '{}'::jsonb,
updated_at timestamptz NOT NULL DEFAULT now())"""
]),
(38,"durable_scientific_outcomes",[
"""CREATE TABLE IF NOT EXISTS scientific_outcome_requests(
id uuid PRIMARY KEY,event_id text NOT NULL,hypothesis_fingerprint text NOT NULL,
symbol text NOT NULL,event_ts_ms bigint NOT NULL,due_ts_ms bigint NOT NULL,
horizon_ms integer NOT NULL,reference_price double precision NOT NULL,
event_type text NOT NULL,payload jsonb NOT NULL DEFAULT '{}'::jsonb,
status text NOT NULL DEFAULT 'PENDING',created_at timestamptz NOT NULL DEFAULT now(),
completed_at timestamptz,observed_ts_ms bigint,outcome_price double precision,
log_return double precision,return_bps double precision,
UNIQUE(event_id,hypothesis_fingerprint,horizon_ms))""",
"CREATE INDEX IF NOT EXISTS scientific_outcomes_due_idx ON scientific_outcome_requests(symbol,status,due_ts_ms)",
"""CREATE TABLE IF NOT EXISTS scientific_outcome_clock(
symbol text PRIMARY KEY,last_observed_ts_ms bigint NOT NULL,
updated_at timestamptz NOT NULL DEFAULT now())"""
]),
(39,"scientific_source_event_fencing",[
"ALTER TABLE micro_agent_signals ADD COLUMN IF NOT EXISTS source_event_id bigint",
"CREATE UNIQUE INDEX IF NOT EXISTS micro_agent_signals_source_idx ON micro_agent_signals(source_event_id,agent) WHERE source_event_id IS NOT NULL",
"CREATE INDEX IF NOT EXISTS micro_agent_signals_recovery_idx ON micro_agent_signals(source_event_id) WHERE source_event_id IS NOT NULL"
]),
(40,"scientific_pattern_mining",[
"""CREATE TABLE IF NOT EXISTS scientific_mining_families(
family_key text PRIMARY KEY,method text NOT NULL,horizon_ms integer NOT NULL,
feature_version text NOT NULL,hypotheses_tested bigint NOT NULL DEFAULT 0,
last_run_at timestamptz,details jsonb NOT NULL DEFAULT '{}'::jsonb,
updated_at timestamptz NOT NULL DEFAULT now())""",
"""CREATE TABLE IF NOT EXISTS scientific_mining_runs(
id uuid PRIMARY KEY,family_key text NOT NULL REFERENCES scientific_mining_families(family_key),
split_key text NOT NULL,dataset_cutoff timestamptz NOT NULL,
candidate_count integer NOT NULL DEFAULT 0,accepted_count integer NOT NULL DEFAULT 0,
status text NOT NULL DEFAULT 'RUNNING',details jsonb NOT NULL DEFAULT '{}'::jsonb,
started_at timestamptz NOT NULL DEFAULT now(),completed_at timestamptz)""",
"CREATE INDEX IF NOT EXISTS scientific_mining_runs_idx ON scientific_mining_runs(family_key,started_at DESC)",
"ALTER TABLE scientific_hypothesis_evidence ADD COLUMN IF NOT EXISTS p_value double precision",
"ALTER TABLE scientific_hypothesis_evidence ADD COLUMN IF NOT EXISTS corrected_p_value double precision",
"ALTER TABLE scientific_hypothesis_evidence ADD COLUMN IF NOT EXISTS effect_z double precision"
]),
(41,"scientific_simulation_promotion_gate",[
"""CREATE TABLE IF NOT EXISTS scientific_simulation_runs(
id uuid PRIMARY KEY,hypothesis_id uuid NOT NULL REFERENCES scientific_hypotheses(id) ON DELETE CASCADE,
simulation_version text NOT NULL,config jsonb NOT NULL,dataset_cutoff timestamptz NOT NULL,
status text NOT NULL DEFAULT 'QUEUED',metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
stress_metrics jsonb NOT NULL DEFAULT '{}'::jsonb,reason text,
created_at timestamptz NOT NULL DEFAULT now(),started_at timestamptz,completed_at timestamptz,
UNIQUE(hypothesis_id,simulation_version,dataset_cutoff))""",
"CREATE INDEX IF NOT EXISTS scientific_simulation_status_idx ON scientific_simulation_runs(status,created_at)",
"ALTER TABLE scientific_simulation_runs ADD COLUMN IF NOT EXISTS oos_start timestamptz",
"""CREATE TABLE IF NOT EXISTS scientific_simulation_trades(
run_id uuid NOT NULL REFERENCES scientific_simulation_runs(id) ON DELETE CASCADE,
ordinal bigint NOT NULL,symbol text NOT NULL,event_ts_ms bigint NOT NULL,split_key text NOT NULL,
raw_return_bps double precision NOT NULL,net_return_bps double precision NOT NULL,
fill_fraction double precision NOT NULL,fee_bps double precision NOT NULL,
slippage_bps double precision NOT NULL,latency_bps double precision NOT NULL,
funding_bps double precision NOT NULL,equity_after double precision NOT NULL,
PRIMARY KEY(run_id,ordinal))""",
"ALTER TABLE scientific_simulation_trades ADD COLUMN IF NOT EXISTS spread_bps double precision NOT NULL DEFAULT 0",
"CREATE INDEX IF NOT EXISTS scientific_simulation_trades_split_idx ON scientific_simulation_trades(run_id,split_key,ordinal)"
]),
(42,"historical_scientific_bootstrap",[
"""CREATE TABLE IF NOT EXISTS historical_scientific_bundles(
id uuid PRIMARY KEY,source text NOT NULL,sha256 text NOT NULL UNIQUE,
capabilities jsonb NOT NULL,research_scope text NOT NULL,
created_at_source double precision,imported_at timestamptz NOT NULL DEFAULT now(),
status text NOT NULL DEFAULT 'IMPORTED',details jsonb NOT NULL DEFAULT '{}'::jsonb)""",
"""CREATE TABLE IF NOT EXISTS historical_scientific_symbol_state(
bundle_id uuid NOT NULL REFERENCES historical_scientific_bundles(id) ON DELETE CASCADE,
symbol text NOT NULL,status text NOT NULL,samples bigint NOT NULL DEFAULT 0,
from_ms bigint,through_ms bigint,summary jsonb NOT NULL DEFAULT '{}'::jsonb,
features jsonb NOT NULL DEFAULT '{}'::jsonb,
PRIMARY KEY(bundle_id,symbol))""",
"CREATE INDEX IF NOT EXISTS historical_science_symbol_idx ON historical_scientific_symbol_state(symbol,through_ms DESC)"
]),
(43,"system_lifecycle_orchestration",[
"""CREATE TABLE IF NOT EXISTS system_lifecycle_state(
singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
phase text NOT NULL DEFAULT 'INFRASTRUCTURE',
completed jsonb NOT NULL DEFAULT '[]'::jsonb,
details jsonb NOT NULL DEFAULT '{}'::jsonb,
updated_at timestamptz NOT NULL DEFAULT now())""",
"""INSERT INTO system_lifecycle_state(singleton,phase) VALUES(true,'INFRASTRUCTURE')
ON CONFLICT(singleton) DO NOTHING"""
]),
(44,"scientific_method_plugins",[
"""CREATE TABLE IF NOT EXISTS scientific_methods(
method_key text PRIMARY KEY,method_version text NOT NULL,schema_version integer NOT NULL DEFAULT 1,
status text NOT NULL DEFAULT 'ENABLED',config jsonb NOT NULL DEFAULT '{}'::jsonb,
capabilities jsonb NOT NULL DEFAULT '{}'::jsonb,failure_count integer NOT NULL DEFAULT 0,
last_error text,created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now())""",
"""CREATE TABLE IF NOT EXISTS scientific_method_events(
id bigserial PRIMARY KEY,method_key text NOT NULL,event_ts timestamptz NOT NULL DEFAULT now(),
event_type text NOT NULL,payload jsonb NOT NULL DEFAULT '{}'::jsonb,
schema_version integer NOT NULL DEFAULT 1,created_at timestamptz NOT NULL DEFAULT now())""",
"CREATE INDEX IF NOT EXISTS scientific_method_events_lookup_idx ON scientific_method_events(method_key,event_ts DESC)",
"""CREATE TABLE IF NOT EXISTS scientific_method_errors(
id bigserial PRIMARY KEY,method_key text NOT NULL,event_ts timestamptz,
error_type text NOT NULL,error_message text NOT NULL,context jsonb NOT NULL DEFAULT '{}'::jsonb,
created_at timestamptz NOT NULL DEFAULT now())""",
"CREATE INDEX IF NOT EXISTS scientific_method_errors_lookup_idx ON scientific_method_errors(method_key,created_at DESC)"
])

,(45,"scientific_simulation_attempt_fencing",[
"ALTER TABLE scientific_simulation_runs ADD COLUMN IF NOT EXISTS attempt_id uuid"
]),
(46,"scientific_method_event_idempotency",[
"ALTER TABLE scientific_method_events ADD COLUMN IF NOT EXISTS source_event_id bigint",
"""CREATE UNIQUE INDEX IF NOT EXISTS scientific_method_events_source_unique
ON scientific_method_events(method_key,source_event_id)
WHERE source_event_id IS NOT NULL"""
])
,(47,"source_owned_immutable_minutes",[
"""CREATE TABLE IF NOT EXISTS provenance_minutes(
fingerprint text PRIMARY KEY CHECK(fingerprint ~ '^[0-9a-f]{64}$'),
content_id text NOT NULL UNIQUE CHECK(content_id ~ '^[0-9a-f]{64}$'),
symbol text NOT NULL,start_ms bigint NOT NULL,record jsonb NOT NULL,
created_at timestamptz NOT NULL DEFAULT clock_timestamp())""",
"CREATE INDEX IF NOT EXISTS provenance_minutes_page ON provenance_minutes(symbol,start_ms,fingerprint)",
"""CREATE FUNCTION reject_provenance_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'immutable provenance record'; END $$""",
"""CREATE TRIGGER provenance_minutes_immutable BEFORE UPDATE OR DELETE ON provenance_minutes
FOR EACH ROW EXECUTE FUNCTION reject_provenance_mutation()"""
]),
(48,"grid_data_first_domain_publication",[
"ALTER TABLE ml_jobs ADD COLUMN IF NOT EXISTS domain_state jsonb",
"ALTER TABLE ml_jobs ADD COLUMN IF NOT EXISTS domain_result jsonb",
"ALTER TABLE ml_jobs ADD COLUMN IF NOT EXISTS domain_result_sha256 text",
"CREATE UNIQUE INDEX IF NOT EXISTS ml_data_first_permanent_dedupe ON ml_jobs(dedupe_key) WHERE job_type='stratt_data_first_v1'"
]),
(49,"telegram_durable_actor_admission",MIGRATION49SQL),
(50,"footprint_profile_compaction",FOOTPRINT_COMPACTION_SQL),
(51,"footprint_pruned_day_seal",PRUNED_SCHEMA),
(52,"history_analysis_state",HISTORY_ANALYSIS_SQL),
(53,"market_events_hashed_identity",[
"""CREATE UNIQUE INDEX IF NOT EXISTS market_events_identity_idx
  ON market_events(symbol,event_ts,event_type,md5(payload::text))""",
"ALTER TABLE market_events DROP CONSTRAINT IF EXISTS market_events_symbol_event_ts_event_type_payload_key",
"DROP INDEX IF EXISTS market_events_payload_gin_idx",
"CREATE INDEX IF NOT EXISTS market_events_symbol_ts_idx ON market_events(symbol,event_ts DESC)"]),
# history_analysis.frontier reads the first live (non-archive) minute; without a
# partial index min(ts) walks every archive minute of the symbol first.
# scientific_service._hydrate_features reads the newest eligible GOOD rows per
# symbol; the partial index serves its LATERAL ... ORDER BY ts DESC LIMIT n.
(54,"live_and_hydration_partial_indexes",[
"CREATE INDEX IF NOT EXISTS candles_1m_live_idx ON candles_1m(symbol,ts) WHERE quality_status<>'ARCHIVE'",
"""CREATE INDEX IF NOT EXISTS market_features_1m_hydrate_idx ON market_features_1m(symbol,ts DESC)
  WHERE eligible AND quality_status='GOOD'"""]),
(55,"archive_claim_generation",[
"ALTER TABLE trade_archive_backfill ADD COLUMN IF NOT EXISTS claim_generation bigint NOT NULL DEFAULT 0"]),
(56,"series_research_composition",SERIES_RESEARCH_SQL),
(57,"research_lab",RESEARCH_LAB_SQL),
# Terminan's simulated (paper) orders:
# accounts, orders, append-only fills and audit, matching cursors.
(58,"paper_trading_terminal",PAPER_TRADING_SQL),
(59,"research_experiment_protocol",RESEARCH_EXPERIMENTS_SQL),
(60,"strategy_paper_forward",STRATEGY_FORWARD_SQL),
(61,"research_campaigns",RESEARCH_CAMPAIGNS_SQL),
# 64+ reserved.
# D-2: retention of the derived tables (retention_v2 datasets market_features_1m,
# level_events, poc_lifecycle; count bound of historical_levels) scans by time.
(62,"derived_data_retention_indexes",[
"CREATE INDEX IF NOT EXISTS level_events_event_ts_idx ON level_events(symbol,event_ts)",
"CREATE INDEX IF NOT EXISTS poc_lifecycle_source_ts_idx ON poc_lifecycle(source_ts)",
"""CREATE INDEX IF NOT EXISTS historical_levels_bound_idx
  ON historical_levels(symbol,timeframe,source_ts DESC) WHERE NOT active"""]),
# G-3: the matcher's positions_of (paper_fills WHERE symbol GROUP BY account, every
# 2 s per symbol with working orders) is an index-only scan; terminal-order retention.
(63,"paper_bounds",[
"CREATE INDEX IF NOT EXISTS paper_fills_symbol_idx ON paper_fills(symbol,account) INCLUDE (side,qty)",
"""CREATE INDEX IF NOT EXISTS paper_orders_cancelled_idx ON paper_orders(updated_at)
  WHERE status='CANCELLED'"""]),
# Research orchestrator: orchestrations, checkpoints, proposals, operator approvals;
# then the LLM-call cache and the LangGraph pilot checkpointer tables.
(64,"research_orchestrator",RESEARCH_ORCHESTRATOR_SQL),
(65,"research_orchestrator_llm_and_graph",RESEARCH_ORCHESTRATOR_LLM_SQL),
(66,"strategy_trade_journal",STRATEGY_JOURNAL_SQL),
(67,"history_analysis_rules_version",HISTORY_RULES_SQL),
# Evidence is re-aggregated by hypothesis after every completed label.
(68,"scientific_outcomes_by_hypothesis",[
"CREATE INDEX IF NOT EXISTS scientific_outcomes_hypothesis_idx ON scientific_outcome_requests(hypothesis_fingerprint,status)"]),
(69,"orderbook_archive_days",ORDERBOOK_ARCHIVE_SQL),
(70,"orderbook_archive_files",ORDERBOOK_FILES_SQL),
# Candle, cluster and order book patterns and level touches (grid.pattern_events).
(71,"pattern_events",PATTERN_EVENTS_SQL),
# 72-77 assigned to parallel sessions.
# Live market events packed into compressed blocks before deletion, per-minute
# order book aggregates, BRIN on market_events.ingest_ts (lz4 measured: larger, not used).
(78,"market_event_blocks",MARKET_EVENT_BLOCKS_SQL),
# Retention passes over everything but the kept order book snapshots.
(80,"market_events_not_book_index",MARKET_EVENTS_SQL),
(81,"research_rule_runs",RESEARCH_RULES_SQL),
# Cluster (footprint) bars and patterns of the whole history (grid.cluster_history).
(82,"cluster_history",CLUSTER_HISTORY_SQL),
# Late touches of POCs and levels; why a simulated trade was entered, and what its entries had in common.
(83,"untouched_and_trade_details",[*UNTOUCHED_SQL,*TRADE_DETAILS_SQL]),
# Totals of one strategy without reading the millions of trades of the others.
(84,"strategy_journal_by_strategy",["""CREATE INDEX IF NOT EXISTS strategy_journal_trades_by_strategy
  ON strategy_journal_trades(strategy_id,strategy_version,symbol,variant,entry_ts)"""]),
# Simulated trades without a stop; results of every setting tried.
(85,"strategy_config_stats",CONFIG_STATS_SQL),
(86,"simulation_learning_feedback",SIMULATION_LEARNING_SQL),
(87,"simulation_learning_policy_backfill",SIMULATION_LEARNING_POLICY_SQL),
(88,"simulation_learning_sampling",SIMULATION_LEARNING_SAMPLING_SQL),
# Surges of news for the chart (math strategy_audit.news_live writes, grid.news_events reads).
(89,"news_events",["""CREATE TABLE IF NOT EXISTS news_events(ts timestamptz NOT NULL,until_ts timestamptz NOT NULL,line text NOT NULL,
  burst double precision NOT NULL,tone double precision,articles int NOT NULL,headlines jsonb NOT NULL DEFAULT '[]'::jsonb,PRIMARY KEY(ts,line))""",
"CREATE TABLE IF NOT EXISTS news_reading(id int PRIMARY KEY CHECK(id=1),until_ts timestamptz NOT NULL,read_at timestamptz NOT NULL)"]),
# Totals of each journal as last counted: after a restart a page need not wait until millions of trades are read again.
(90,"strategy_journal_summaries",["""CREATE TABLE IF NOT EXISTS strategy_journal_summaries(strategy_id text NOT NULL,strategy_version text NOT NULL,symbol text NOT NULL,
  mark text NOT NULL,variants jsonb NOT NULL,counted_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(strategy_id,strategy_version,symbol))"""]),
(91,"strategy_every_trade",["""CREATE TABLE IF NOT EXISTS strategy_every_trade(strategy_id text NOT NULL,strategy_version text NOT NULL,symbol text NOT NULL,name text NOT NULL,config text NOT NULL,
  timeframe text NOT NULL,trades integer NOT NULL,until_ms bigint NOT NULL,net_bps double precision,balance double precision,liquidations integer,account jsonb,
  entry_s integer[],exit_s integer[],side_reason smallint[],entry_price real[],gross real[],net real[],stored_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(strategy_id,strategy_version,symbol,name,config))""",
"CREATE INDEX IF NOT EXISTS strategy_every_trade_balance ON strategy_every_trade(symbol,balance DESC NULLS LAST)",
"""CREATE OR REPLACE VIEW strategy_every_trade_rows AS SELECT e.strategy_id,e.strategy_version,e.symbol,e.name,e.config,e.timeframe,to_timestamp(t.entry_s) AS entry_ts,
  to_timestamp(t.exit_s) AS exit_ts,CASE WHEN t.side_reason>0 THEN 'LONG' ELSE 'SHORT' END AS direction,(ARRAY['TP','SL','TIME','END'])[abs(t.side_reason)] AS exit_reason,
  t.entry_price,t.entry_price*(1+sign(t.side_reason)*t.gross) AS exit_price,t.gross,t.net FROM strategy_every_trade e,
  LATERAL unnest(e.entry_s,e.exit_s,e.side_reason,e.entry_price,e.gross,e.net) AS t(entry_s,exit_s,side_reason,entry_price,gross,net)"""]),
]

async def apply_migrations(pool):
    versions = [version for version, _, _ in MIGRATIONS]
    if any(type(version) is not int or version < 1 for version in versions) or versions != sorted(set(versions)):
        raise RuntimeError("invalid migration registry")
    async with pool.acquire() as c:
        # Coordinator and ArchivePipeline can cold-start together. Serialize
        # schema upgrades at PostgreSQL itself so both processes never race the
        # same migration/version row.
        await c.execute("SELECT pg_advisory_lock($1)",0x42594347)
        try:
            await c.execute("""CREATE TABLE IF NOT EXISTS schema_migrations(
            version bigint PRIMARY KEY,name text NOT NULL,applied_at timestamptz NOT NULL DEFAULT now())""")
            rows=await c.fetch("SELECT version, name FROM schema_migrations")
            registered = {version: name for version, name, _ in MIGRATIONS}
            for row in rows:
                version, applied_name = row["version"], row["name"]
                if version not in registered:
                    raise RuntimeError(f"unknown database schema version {version}")
                if registered[version] != applied_name:
                    raise RuntimeError(f"migration {version} name mismatch: expected {registered[version]!r}, found {applied_name!r}")
            done={r["version"] for r in rows}
            for version,name,sqls in MIGRATIONS:
                if version in done: continue
                async with c.transaction():
                    for sql in sqls: await c.execute(sql)
                    await c.execute("INSERT INTO schema_migrations(version,name) VALUES($1,$2)",version,name)
                log.info("migration applied",extra={"event":"migration","component":name})
        finally:
            await c.execute("SELECT pg_advisory_unlock($1)",0x42594347)
