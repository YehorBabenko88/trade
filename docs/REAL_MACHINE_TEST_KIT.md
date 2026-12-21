# Real-machine test kit (one disposable computer)

Status: test procedure only. Release stays **NO_GO**; nothing here grants
installation, service, LAN, production-database or trading authority.

`scripts/real_machine_smoke.py` runs the four modules together on one real
Windows or Linux computer, inside one fresh directory, and checks the areas
an operator needs before multi-computer work:

| Area | What the run does | Pass condition |
| --- | --- | --- |
| Installation | Separate venvs for Grid (requirements + Math wheel + `market-data`, one resolver run), Terminan (Terminan wheel only, **no Math**) and Math (wheel only); `pip check`; `pip freeze --all` logged | every install and `pip check` exits 0 |
| Infrastructure | Private PostgreSQL: `initdb` (SCRAM password, generated), `pg_ctl start` on `127.0.0.1:<random>`, own `grid_smoke` database | server answers; no existing cluster/DB is touched |
| Grid | Real coordinator (`uvicorn grid.coordinator:app`, loopback, random token) creates its schema | `/health` 200 with `runtime_state=INFRA_ONLY`; `/market/v1/instruments` 401 without token, 200 with it; `/compute/jobs` 200 |
| Data collection (`--collect-public-data`) | Registers BTCUSDT with Grid's own public discovery code, then `market-data backfill --symbols BTCUSDT --max-pages N` (public REST) | backfill `chunks>=1, failed=0`; Grid `/market/v1/overview` shows a last price |
| Offline chain (`--synthetic`) | Inserts rows for `ZZSMOKEUSDT`, labelled `SYNTHETIC_NOT_MARKET_DATA` | candles, footprint and Math levels reach Terminan |
| Math service | `math-service` from the Math venv on `127.0.0.1:<random>` with a generated `MATH_SERVICE_TOKEN` | `/math/v1/health` ready, `execution_authority=false`; a kernel call is 401 without the token and correct with it |
| Terminan | `terminan` on its own port (`TERMINAN_PORT`) with `TERMINAN_GRID_URL`/`TOKEN` and `TERMINAN_MATH_URL`/`TOKEN` | `/api/grid/source` CONNECTED with `execution_authority=false`; Grid health and compute jobs visible; `/api/paper/replay` (synthetic sample) returns one fill executed by `math.service.v1` |
| Inter-module communication | Grid ⇄ PostgreSQL, Terminan → Grid `/market/v1` and `/compute/jobs`, Terminan → Math service (levels, POC, paper) | the checks above, over real HTTP and SQL |
| Math | Imports `market_compute_api`, `market_profile_math`, `math_backtest`, `math_paper` in the Math-only venv; the Terminan venv must not find any Math module | no Grid/Terminan module is imported; zero Math modules in Terminan's venv |
| Logging | Every process writes `<root>/logs/<name>.log`; stages go to `events.jsonl`; result to `summary.json` | logs present; Grid and Math service lines are JSON; the generated tokens/password appear in **no** log |
| Stop | Terminan, Math service, coordinator, then `pg_ctl stop -m fast` | all ports closed |
| Removal (`--uninstall` or `uninstall --root`) | Deletes the root | only with the script's marker file and with PostgreSQL stopped |

Never performed: Windows service/SCM install or autostart; firewall, ACL,
PATH, Tailscale, Consul or ESET changes; any existing PostgreSQL cluster,
database or office service; exchange keys, account endpoints or orders;
ADMINIT or office computers without a separate owner grant; deletion outside
`--root`. The Grid market gate stays `INFRA_ONLY` (no live trade collection).

## Inputs

1. Python **3.13** (Grid and Math pin `>=3.13,<3.14`) and Git.
2. PostgreSQL 16+ **binaries** (`initdb`, `pg_ctl`). On Windows use the
   EnterpriseDB *zip archive*, extracted to a folder; do not run the
   PostgreSQL installer (it creates a service).
3. Grid candidate checkout at the commit under test, clean working tree.
   The run exports that exact commit with `git archive`.
4. Math wheel and Terminan wheel built from the candidate commits under test.
   Build them reproducibly (two clean clones, `SOURCE_DATE_EPOCH=315532800`,
   `pip wheel --no-deps --no-build-isolation`) and record the SHA-256 values;
   the run logs both hashes.
5. Internet access to PyPI (dependencies) and, for `--collect-public-data`,
   to `api.bybit.com` (public market endpoints only).

## Windows (PowerShell, ordinary user)

```powershell
py -3.13 scripts\real_machine_smoke.py plan
py -3.13 scripts\real_machine_smoke.py run --root D:\smoke\run1 `
  --grid-src D:\src\bybit-cluster-grid `
  --math-wheel D:\wheels\math_sdk-0.1.2-py3-none-any.whl `
  --terminan-wheel D:\wheels\unified_terminan-0.1.0-py3-none-any.whl `
  --pg-bin D:\pgsql\bin --synthetic --collect-public-data --keep-running 600
```

`--keep-running 600` leaves the services up for ten minutes: open the
Terminan URL printed in the `hold` event in a browser. Afterwards:

```powershell
py -3.13 scripts\real_machine_smoke.py uninstall --root D:\smoke\run1
```

Linux is identical with `python3.13` and, for example,
`--pg-bin /usr/lib/postgresql/16/bin`. `initdb` refuses to run as root.

Exit code 0 only when every executed stage passed. Attach
`<root>/logs/summary.json` and the logs (they contain no generated secret) to
the owner issue; keep failed runs too.

## Defects found by this kit, now fixed in the candidates (r104)

These candidates were merged into the module mains on 2026-12-18; run the kit
with the four `main` branches, which carry these fixes:

- Grid `claude/grid-candidate-compute-20261214` (`3f8c01fb`):
  - the coordinator did not serve `/market/v1` (Terminan's only market
    source), so every Terminan market read was 404. Ported from Grid main;
    the research route reads only an explicitly configured store
    (`GRID_RESEARCH_RESULTS_DB`) and imports no Grid backtest engine;
  - `requirements.txt` allowed `websockets>=13.0` (fresh installs got 17.x)
    while `market-data` requires `>=15,<16`.
- Terminan `claude/terminan-control-20261213`: `TERMINAN_PORT` (was fixed at
  8765, the same as `run_coordinator.py`); and Terminan no longer imports
  Math at all (below).
- Math `claude/math-job-contract-20261213` (`453f506d`): the `math-service`
  command (versioned loopback HTTP API `math.service.v1`).

## Module boundaries as run by the kit

- **Terminan → Math: service only.** Terminan calls `math-service`
  (`/math/v1/kernel`, `/compute`, `/paper/replay`, `/paper/session`) with
  `TERMINAN_MATH_URL` and `TERMINAN_MATH_TOKEN`; its venv has no Math wheel.
  Paper execution (POC, entries, exits, fees, slippage, sizing) runs in Math;
  Terminan keeps requests, receipts and display state.
- **Terminan → Grid: service only** (`/market/v1`, `/compute/jobs`).
- **Grid → Math: pinned library.** `market-data` uses Math's numeric
  primitives (`market_math`: price buckets, footprint cells, integrity
  checks) inside per-trade ingestion, where a network call per event is not
  viable. Grid pins the exact Math distribution (`math-sdk==0.1.2`) and
  the kit installs the same wheel into Grid's venv. This is a deliberate,
  documented exception for hot-path primitives; computation jobs, research,
  backtests and paper go to Math as the owner.

The sandbox run of r104 (Linux, Grid `3f8c01fb`, Math wheel `b2efca51…` from
`453f506d`, Terminan wheel `483fd2f9…` from `7e0b357`, `--synthetic --uninstall`) passed every
stage; with the previous Terminan wheel (in-process Math import) the
`terminan` stage fails with `MATH_SDK_UNAVAILABLE`. `--collect-public-data`
was NOT run there (no DNS for `api.bybit.com` in that sandbox).

Re-run on the four mains (r106, 2026-12-21, Linux, `--synthetic --uninstall`):
Grid `212afc37`, Math wheel `0a4d6ff9…` (math-sdk 0.1.2 from `4b488ceb`),
Terminan wheel `483fd2f9…` (from `49d56f98`; same bytes as the r104 wheel).
Every stage passed (`mathsvc` reports version 0.1.2, 12 kernels; Terminan's
paper replay is executed by `math.service.v1`; Terminan's venv has 0 Math
modules) and uninstall left nothing behind. `--collect-public-data` was again
not run (no route to `api.bybit.com` from that sandbox).

## Not covered yet (owner work, separate gates)

- Live trade collection (Grid workers, `candles_1m`/`footprint_1m`) needs an
  operator START of the Grid runtime gate and worker enrollment through Grid's
  existing installer (`installer/install.ps1`). Not part of this kit.
- Unified lifecycle: installer is dry-run only; LAN/mTLS transport is not
  wired to the modules; the operator API has no authenticated listener.
- Multi-computer runs (coordinator plus workers on separate PCs), Windows
  service install/removal and recovery scenarios: see
  `docs/physical-dev/PHYSICAL-ACCEPTANCE-STAGES.md`; each needs its own
  admission.
