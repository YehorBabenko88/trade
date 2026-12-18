# Four-module system charter (owner, 2026-12-13)

This is the owner's definition of the system. Every capability has exactly one owner
module; modules talk only through versioned interfaces (HTTP/JSON, process boundary or
published data formats), never by importing each other's internal packages. The donor
repositories `strattester` and `meta_analyse` are donor sources whose accepted
functionality targets the four modules below. Source preservation does not prove
complete adoption or authorize retirement of installed data (archive:
`YehorBabenko88/r41-custody-archive`).

Status: **NO_GO / RELEASE HOLD**. This document is the target and the gap list, not a
release receipt.

All-ref reconciliation and acceptance are governed by
[BRANCH-CONSOLIDATION.md](BRANCH-CONSOLIDATION.md). One canonical main per module
is the target; no main merge or deletion is authorized by this charter.

## 1. Modules and duties

| # | Module (repository) | Duties |
|---|---|---|
| 1 | **Infrastructure** — `unified-system` | Connectivity between the PCs of the system (LAN transport, mTLS, enrollment); setting up and checking databases (provisioning, roles, health, backup/restore); auxiliary subsystems (supervisor, Windows services, updates, notifications, monitoring/guardian, secrets); installation of the whole system; testing that the installed system works (acceptance). Everything the other modules need in order to run. |
| 2 | **Market data + cluster** — `bybit-cluster-grid` | Download of exchange market data: history and live (trades, order book, candles, derivatives); storage; the market-data API `/market/v1`; distribution of compute tasks between PCs according to their capacity; the orchestrator/coordinator between PCs; uninterrupted operation when one or two PCs fail (leases, leader election, requeue, reassignment). |
| 3 | **Math** — `math` | All computations: search for mathematical regularities/patterns, levels (untouched levels, POC/volume profile, walls), strategy testing (backtests), ML/research, order flow, statistics, risk/finance. Pure kernels have no I/O; the backtest worker package is the declared I/O exception. |
| 4 | **Terminal** — `Terminan` | Communication between the user and the system: visualisation of everything about the system's work, charts (markets, levels, footprint, research and backtest results, paper trades, system activity), manipulation and control of the system (nodes, jobs, updates), system information (health, coverage, jobs, logs, alerts). Terminan computes no market math and collects no market data. |

## 2. Interfaces

| Consumer → Provider | Interface (versioned) |
|---|---|
| Terminan → Grid | HTTP `/market/v1/*` (data), `/compute/jobs*` (jobs), `/nodes/{id}/commands`, `/health`, `/status`, `/lifecycle`, `/control/update/status`; header `x-grid-token` |
| Grid → Math (strategy tests) | process boundary `python -m math_backtest run-job --request --history-dir --result`; `math.backtest.job.v1` → `math.backtest.result.v1`; inputs `math.backtest.market-history.v1` produced by Grid; deterministic so a job can be re-run on another PC |
| Grid, Terminan → Math (kernels) | Python package `math-sdk`, `market_compute_api.compute_batch` (`math.market.compute.v1` / `math.market.result.v1`); `market_profile_math` kept as a compatibility shim |
| Terminan → Unified | operator control API (authenticated) for infrastructure actions: services, install/update, database health — **not yet available** |
| Unified → all | installer, service manifests, database roles/DSNs, release manifest `unified.release.v4` |
| Meta installs → Grid/Math/Terminan | `uni.donor-retirement.meta-export.v1` bundle (UNI tool) and per-module receivers |

## 3. Gap matrix (audits of 2026-12-13)

Lineages: every repository currently has a running/consolidated `main` and a larger
review/candidate lineage that is not merged into it. Consolidation is a release
precondition (Grid `main` 85697845 vs candidate; Math `main` 5553d21 vs candidate, 9
add/add conflicts; UNI `main` holds only docs; Terminan `main` 91c7f5e is the canonical
lineage).

| Module | Duty | State | Gap |
|---|---|---|---|
| UNI | LAN / mTLS | code exists (`lan_transport.py`, `lan_mux_channel.py`), not wired, no certificate issuance/discovery | wire into services; enrollment CA |
| UNI | Databases | `service_postgres.py` provisions PG18 (stopped), health `check()` | readiness proof on real PCs; backup/restore drill |
| UNI | Auxiliary | supervisor real; services install stopped; updater contracts only; notifications absent; guardian on unmerged branch | updater, notifications, guardian merge |
| UNI | Installation | dry-run planner/staging; Grid's installer still the working one | single installer for 4 modules |
| UNI | Testing | large unit suite; physical acceptance NOT_RUN (121 BLOCKED) | real-PC acceptance |
| UNI | Operator API for Terminan | `control_api_readonly.py`, `operator_control_plane.py` without authentication/listener | authenticated operator API v1 |
| Grid | History / live download | real on `main` (archives, REST klines, derivatives, WebSocket capture, `/market/v1/live`) | candidate's `market_data/` stack not wired; consolidate |
| Grid | Task distribution | capacity score, `MLDispatcher`, leases, requeue; 4 separate queues | one queue; Math jobs (`math.backtest.v1`) — **r73 branch** |
| Grid | Orchestrator / failover | coordinator on one control node; `FloatingLeader` wired only on candidate, lab-only; PG single primary | qualified multi-PC failover; kill-1/kill-2 drill |
| Math | Kernels / levels | `market_compute_api` 10 operations; levels, POC, walls | POC lifecycle / wall tracking operations; Grid/Terminan duplicates |
| Math | Strategy tests | `math_backtest` (from Grid main) on candidate | versioned job contract — **r73 branch**; remove Grid copy after cutover |
| Math | Patterns / ML | research modules on candidate, no API entry | expose via compute API / job types |
| Terminan | Charts / views | candles+levels, footprint, research `<pre>`, monitor snapshot; companion mature | system-activity views, research tables — **r73 branch** |
| Terminan | Control | none (read-only) | node pause/resume/restart, job submit/cancel — **r73 branch** (opt-in, token+CSRF); infrastructure control needs UNI operator API |

## 4. Capabilities in the wrong module (to move)

| Now | Item | Target |
|---|---|---|
| UNI | `scheduler_components/*`, `fleet_control.py`, `fleet_policy.py`, `mission_controller.py`, `node_task_journal.py`, `consul_authority.py`, `consul_command_store.py`, `control_mux/consul_store.py`, `research_authority.py`, `collector_*`, `storage/raw_capture*` | Grid (or delete where Grid has the equivalent) |
| UNI | `gateway_*.py`, `intelligence_gateway.py`, `offline_causal_pipeline.py` | Math (computation) / Terminan (presentation) |
| Grid | `grid/backtest/` (now `math_backtest`), `strategy_*`, `strategies/`, `scientific_*`, `markov_*`, `historical_*` experiments, `level_generator`, `historical_levels`, `level_pipeline`, `poc_lifecycle`, `wall_tracker` arithmetic, `strategy_statistics`, `volatility_regime`, ML training/evaluation | Math |
| Grid | `installer/*.ps1` (PostgreSQL, Tailscale, hardening), `tailscale_provisioning.py`, update/release modules, `postgres_ha.py`, `backup_recovery.py`, `deployment_agent.py`; direct `unified_system.*` imports | UNI (through an interface) |
| Grid | `telegram_bot.py` user notifications/control | Terminan (UI) + UNI notifications |
| Terminan | `paper.py` sizing/ruin/PnL arithmetic, `contracts.aggregate_footprint`, `data.py` footprint summation, companion `wall_tracker.py`, `footprint_engine.py` | Math (Terminan keeps ledger and UI) |
| Math | `math_backtest` own scheduler / cluster recovery | Grid (distribution is Grid's duty) |

## 5. Assignment to the existing agent threads

| Thread | Task |
|---|---|
| UNI A #151 | LAN mTLS transport wired into running services; certificate issuance/discovery for PC enrollment |
| UNI B #152 | Grid main ↔ candidate consolidation in a review branch; one public API `/market/v1` (+OpenAPI); FloatingLeader integration for a future main PR |
| UNI C #153 | Authenticated operator API v1 with HTTP listener and real session verifier (services, node status, install/update, DB health) for Terminan |
| UNI D #154 | Terminan/Grid arithmetic → Math: `paper.py` sizing/ruin, footprint aggregation, wall trackers, POC lifecycle, level generator |
| UNI E #155 | Move UNI scheduler/HA/collector code to Grid; move Grid installer/PG/Tailscale/backup/deployment to UNI; remove Grid's `unified_system.*` imports |
| UNI F #156 | Full all-ref/PR registry and custody/disposition evidence; `coordination/*.json` to the 4 repositories; plan replacement of donor-built `integration/windows-candidate`; secrets store and rotation |
| UNI G #172 | Dead code: remove `grid/backtest` after Math cutover; merge Grid's 4 job queues; remove duplicate gateways |
| UNI H #173 | Market-data completeness: live relay on one lineage, data-coverage endpoint, alerts feed, log_tail read route, HTTP fleet stop/resume |
| UNI I #174 | Real PCs: install on ≥3 PCs, kill-1/kill-2 failover drill with compute jobs, PG readiness |
| UNI J #175 | Four-module consolidation candidates and dependency DAG; integrated installer from the 4 final refs, exact-SHA CI, updater and notifications; independent acceptance by F |
| CODEX-E #121 | G8 Meta preservation on a real install; native LS5 smoke; hosted mission3-preflight |
| CODEX-F #122 | Python CI for Math candidate; OpenAPI/contract tests; import-boundary enforcement across modules |
| Math A #143 | Merge Math main into candidate (9 conflicts), `market_profile_math` shim, purity scopes, API registry |
| Math B #144 | Cross-repo contract test: Grid `compute_history` ↔ Math `math.backtest.market-history.v1` |
| Math C #145 | Expectancy bootstraps (Grid `strategy_statistics`) and sizing/ruin (Terminan `paper.py`) into the numeric core |
| Math D–G #146–#149 | Review Grid `scientific_*` modules by area (space, sphere, topology, graph); adopt in Math or record not-adopted |
| Math H #150 | `markov_*`, `markov_strategy_context` from Grid |
| Math I #151 | `volatility_regime`, regime/time-series features from Grid |
| Math J #152 | Pattern discovery reachable as a job type / compute operation |
| Math K #153 | Independent oracle for `math_backtest` metrics |
| Math L #154 | Further job types (`math.research.v1`) on the backtest job pattern |
| Math M #155 | Operation and job-type registry/routing |
| Math N #156 | Consolidate `math_backtest/research/*` vs `math_paper`; prepare `execute_strategy` vs `execute_frozen_strategy` decision |
| Math O #157, P #158 | Math result store as the source of Grid `/market/v1/research`; persistence of research results |
| Math Q #159 | Remove `math_backtest`'s own scheduler/cluster recovery in favour of Grid compute jobs |
| Math R #160 | Purity/I-O allowlist enforcement; sandboxing of `run-job` |
| Math S #161 | Terminan views of backtest/research results (equity, metrics) on `/compute/jobs` |
| Math T #162 | End-to-end Grid→Math→Terminan job test (fake 3-node cluster) |
| Math U #163 | QA of level/POC computations vs Grid duplicates |
| Math V #164 | `run-job` performance budget and history-document size limits |
| Math W #165 | Literature references for backtest metric definitions |
| Math X #166 | Integration and release (Claude) |
