# Real-machine test kit (one disposable computer)

Status: test procedure only. Release stays **NO_GO**; nothing here grants
installation, service, LAN, production-database or trading authority.

`scripts/real_machine_smoke.py` runs the four modules together on one real
Windows or Linux computer, inside one fresh directory, and checks the areas
an operator needs before multi-computer work:

| Area | What the run does | Pass condition |
| --- | --- | --- |
| Installation | Separate venvs for Grid (requirements + Math wheel + `market-data`, one resolver run), Terminan (wheel + Math wheel) and Math (wheel only); `pip check`; `pip freeze --all` logged | every install and `pip check` exits 0 |
| Infrastructure | Private PostgreSQL: `initdb` (SCRAM password, generated), `pg_ctl start` on `127.0.0.1:<random>`, own `grid_smoke` database | server answers; no existing cluster/DB is touched |
| Grid | Real coordinator (`uvicorn grid.coordinator:app`, loopback, random token) creates its schema | `/health` 200 with `runtime_state=INFRA_ONLY`; `/market/v1/instruments` 401 without token, 200 with it; `/compute/jobs` 200 |
| Data collection (`--collect-public-data`) | Registers BTCUSDT with Grid's own public discovery code, then `market-data backfill --symbols BTCUSDT --max-pages N` (public REST) | backfill `chunks>=1, failed=0`; Grid `/market/v1/overview` shows a last price |
| Offline chain (`--synthetic`) | Inserts rows for `ZZSMOKEUSDT`, labelled `SYNTHETIC_NOT_MARKET_DATA` | candles, footprint and Math levels reach Terminan |
| Terminan | `terminan` on its own port (`TERMINAN_PORT`) with `TERMINAN_GRID_URL`/`TOKEN` | `/api/grid/source` CONNECTED with `execution_authority=false`; Grid health and compute jobs visible |
| Inter-module communication | Grid ⇄ PostgreSQL, Terminan → Grid `/market/v1` and `/compute/jobs`, Terminan → Math (levels/POC) | the checks above, over real HTTP and SQL |
| Math | Imports `market_compute_api`, `market_profile_math`, `math_backtest`, `math_paper` in the Math-only venv | no Grid/Terminan module is imported |
| Logging | Every process writes `<root>/logs/<name>.log`; stages go to `events.jsonl`; result to `summary.json` | logs present; Grid lines are JSON; the generated token/password appear in **no** log |
| Stop | Terminan, coordinator, then `pg_ctl stop -m fast` | all ports closed |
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
  --math-wheel D:\wheels\math_sdk-0.1.1.dev41-py3-none-any.whl `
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

## Defects found by this kit (fixes on qualification branches)

The fixes are offered to the Grid and Terminan owners for their MASTER
reconciliation tasks; the serial candidates are not moved until the owners
adopt them. Until then run the kit with these exact commits:

- Grid `claude/grid-qual-r103-market-api` (`3f8c01fb`, parent candidate
  `df32f6c6`):
  - the candidate coordinator did not serve `/market/v1` (Terminan's only
    market source), so every Terminan market read was 404. Ported from Grid
    main; the research route reads only an explicitly configured store
    (`GRID_RESEARCH_RESULTS_DB`) and no longer imports a Grid backtest engine;
  - `requirements.txt` allowed `websockets>=13.0` (fresh installs got 17.x)
    while `market-data` requires `>=15,<16` and tests run 15.0.1.
- Terminan `claude/terminan-qual-r103-port` (`367f526`, parent candidate
  `c91d94dd`): port fixed at 8765, the same as `run_coordinator.py`; now
  `TERMINAN_PORT` (default unchanged).

Known coupling, not hidden by the kit: Terminan still imports the Math
library in-process (levels, footprint POC, paper replay), so its venv needs
the Math wheel. Removing that is the Terminan owner's MASTER task.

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
