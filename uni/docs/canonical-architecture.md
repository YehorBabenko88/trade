# Canonical architecture migration

Status: NO_GO. This source candidate changes the active owner roster; it is not an installation or migration receipt.

| Previous owner | Canonical owner | Repository |
|---|---|---|
| Grid acquisition/storage, Strattester datasets, cross-PC task distribution and failover | `market_data` (`market-data`) | `YehorBabenko88/bybit-cluster-grid` |
| Numerical implementations across modules, Strattester research and backtests | Math | `YehorBabenko88/math` |
| Meta Analyse UI/companion, paper ledger, MetaScalp levels | `terminan` | `YehorBabenko88/Terminan` |
| Unified infrastructure (connectivity, databases, installation, testing) | `unified_system` | `YehorBabenko88/unified-system` |

> 2026-12-13 correction: the repository of `market_data` is `bybit-cluster-grid` (as in `integration/four_owner/cohort.json`); an earlier revision of this table named the retired `strattester` repository. The owner's charter is [ARCHITECTURE-4-MODULES.md](ARCHITECTURE-4-MODULES.md).

Active contract changes: release `unified.release.v4`, lock version 2, Windows package lock v3, lifecycle `unified.lifecycle.v2` / API 2.0. Retired module identifiers are rejected rather than aliased. Research producer is `terminan`; dataset/snapshot producer is `market_data`. API callers and synthetic test fixtures use these canonical owners. Source repository names remain explicit remote identities, not Python import aliases.

Lifecycle names: `STRAT_HISTORY_SYNC` → `MARKET_HISTORY_SYNC`; `STRAT_RESULT_SEALED` → `ANALYSIS_RESULT_SEALED`; `GRID_MARKET_READY` → `MARKET_DATA_READY`. An old lifecycle snapshot is incompatible and must not be silently rewritten. No existing user database was opened or changed. Existing archives retain their original bytes and digests; source-owned migration/restore evidence is required before retirement.

Remaining release gates: protected service bootstrap/source-admission closure, data-first orchestration split, capsule builder and installer source closure, exact-SHA Windows/Linux CI, native install/update/recovery/uninstall, physical Qt acceptance, complete migration of unique Grid/Meta functionality and necessary data. Historical repository/source preservation is intentional until those gates pass. No repository/branch/data deletion is implied by this candidate.

Security scope: source edits and reviewed pure Python checks only. No PowerShell/CMD replay, Windows installer/service action, protection changes, live trading or real funds. Norton incident remains INVESTIGATION_REQUIRED.

Confirmed obsolete deletion: `unified_system/fixtures.py` and its exclusive `tests/test_fixtures.py` consumer. The module only admitted two hardcoded historical Grid/Strattester revisions; no active Python caller remained. Current source/release admission uses the full manifest and exact source-fence checks. Immutable historical evidence files and Git history remain unchanged.

Removed the obsolete synthetic demo CLI and exclusive Supervisor/Coordinator/dashboard/report implementations after confirming all active callers were in that demo closure. The shared canonical hash utilities and durable Journal remain because installer, mission and storage consumers use them. The actual entry point is `python -m unified_system --config ...` with prepare as the default. Retired Grid fleet-credential parsing was removed after the service/worker consumers moved to private process capabilities and dedicated database credentials.

## Exact naming and route map

| Retired active name | Canonical name or disposition |
|---|---|
| Python `market_profile_math` | `market_math`; no forwarding module |
| runtime configuration `unified.runtime-config.v1` | v2 with one built-in Root and three child programs |
| runtime profile v1 / `auth_binding` | `unified.runtime-profile.v2` / `database_credential_binding` |
| Grid fleet token for read-only data | private process-bound `UNIFIED_MARKET_DATA_READ_CAPABILITY` |
| `/internal/v1/lifecycle` | `/internal/v2/lifecycle` |
| protected `--data-first-worker` / research dispatch | removed; canonical source entry accepts only `market_data` and `terminan` |
| old external controller program | removed; Root is the built-in lifecycle controller |

The unreachable `data_first_service.py` dispatcher has been deleted. The raw protected entry rejects retired arguments before platform or application imports. Directory ownership guards and historical evidence have not been deleted.

Unfinished source transfers remain explicit blockers: the finite synthetic collector still imports Grid's Worker/raw observation implementation; the research identity broker still imports Grid's Consul authority; the causal paper pipeline still imports Grid research and Strattester paper accounting. Their unique behavior must move to the correct owner and pass independent tests before removal. They are not compatible aliases or evidence of completed consolidation.

The finite synthetic capture route now uses market_data.synthetic_collector.SyntheticCollector and the canonical raw v2 recorder. Its profile/plan, integration-source manifest and offline result are v2 with no Grid profile aliases. Old source-manifest bindings are rejected; historical context bytes are never silently adopted. The current Windows/Linux source workflow uses exact Root and Data sources without old Grid overlays, and reports native/process-crash qualification as NOT_RUN. The original five-input tools/collector/qualify.py is retained solely as a historical evidence-replay source until its unique crash/retirement cases have been transferred; it is not invoked by current CI or a runtime entry.
