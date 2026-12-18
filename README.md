# Unified System

The canonical application has four owners:

| Module | Responsibility | Repository |
|---|---|---|
| unified_system | Infrastructure: PC-to-PC connectivity, database provisioning and health, auxiliary services, installation, system testing | unified-system |
| market_data | Exchange data (history and live), storage, data API; distribution of compute tasks between PCs by capacity; orchestrator and fault tolerance (1–2 PCs down) | bybit-cluster-grid |
| math | All computations: patterns/regularities, levels, strategy testing (backtests), ML/research, statistics | math |
| terminan | User terminal: visualisation of the system and markets, charts, control of the system, system information | Terminan |

Owner charter and gap matrix: [docs/ARCHITECTURE-4-MODULES.md](docs/ARCHITECTURE-4-MODULES.md). Accepted donor functionality targets these four modules; complete adoption and installed-data retirement require separate evidence. See [branch consolidation policy](docs/BRANCH-CONSOLIDATION.md).

Release status: **NO_GO**. Source migration is in progress. Exact-head hosted CI, clean Windows installation, update/recovery, original-data backup/restore and independent operational acceptance remain release gates. The donor repositories (strattester, meta_analyse) are preserved in r41-custody-archive (retirement gates G6/G8 still open); installed Meta data moves through `python -m unified_system.donor_retirement` (see docs/donor-retirement/meta-export-v1.md).

The infrastructure command validates a pinned runtime configuration in prepare mode:

```text
python -m unified_system --config C:\path\runtime.json
```

Preparation validates four owners and creates no runtime. Protected service activation uses separately admitted source, identity, credentials and ownership receipts. Worker source preparation offers export, prepare and inspect; materialization invokes the admitted ACL backend and requires separate qualification. It creates no fleet credential. The historical offline demonstration and its separate lifecycle implementation have been removed.

See [canonical architecture](docs/canonical-architecture.md), [signing policy](docs/CODE_SIGNING_POLICY.md), and source-bound evidence in MASTER #111. Existing user data and services are preserved. Trading checks use simulation.
