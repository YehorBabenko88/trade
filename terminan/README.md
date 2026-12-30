# Terminan

The operator's window into the whole system: market charts, research and
backtest results, fleet and Grid state, and an allowlisted operator control
MVP that forwards commands to Grid. No order submission. Terminan collects no
market data (Grid does) and computes no market math (Math does).

Run with Python 3.12 or later: `python -m terminan`. Open http://127.0.0.1:8765.

Terminan opens no other module's database. All data comes from Grid's
HTTP API (`/market/v1` and coordinator routes, see Grid's README):

- `TERMINAN_GRID_URL`: Grid coordinator base URL, e.g. `http://127.0.0.1:8000`.
- `TERMINAN_GRID_TOKEN`: Grid's read-only token (`GRID_READ_TOKEN`), sent as `x-grid-token`
  on every read. It cannot pause, resume, submit, ingest or act as a worker.
- `TERMINAN_GRID_OPERATOR_TOKEN`: Grid's operator token (`GRID_OPERATOR_TOKEN`), sent only
  on the operator control POSTs below (fleet and node pause/resume, node restart, job
  submit/cancel, runtime policy). Unset, those POSTs use `TERMINAN_GRID_TOKEN`.

| Terminan route | Grid source |
|---|---|
| `/api/instruments` | `/market/v1/instruments` |
| `/api/candles?symbol&timeframe` | `/market/v1/candles` (OHLC, volume, delta, POC per candle) |
| `/api/grid/footprint?symbol` | `/market/v1/footprint`, summed per price over the last hour |
| `/api/levels?symbol` | 1h/4h/1d candles; untouched levels computed by Math (`untouched_timeframe_levels`) on closed candles only |
| `/api/research?symbol` | `/market/v1/research` (Math/Grid backtest results), rendered as a table |
| `/api/monitor` | `/market/v1/nodes` |
| `/api/grid/source`, `/api/status` | connection state: `NOT_CONFIGURED`, `UNAVAILABLE` or `CONNECTED`; `/api/status` also reports `control_enabled`, `control_state`, `control_actions` |
| `/api/grid/health` | `GET /health` (`ok`, `service`, `runtime_state`) |
| `/api/grid/status` | `GET /status` (node heartbeat scalars without secret-looking keys, assignments, instrument count) |
| `/api/grid/lifecycle` | `GET /lifecycle` (phase, completed phases, capabilities) |
| `/api/grid/update/status` | `GET /control/update/status` (CONTROL self-update state) |
| `/api/compute/jobs?limit` | `GET /compute/jobs` (Grid compute jobs, at most 200) |
| `/api/compute/jobs/{job_id}` | `GET /compute/jobs/{job_id}` (404 if Grid has no such job) |
| `/api/compute/jobs/{job_id}/result` | `GET /compute/jobs/{job_id}/result` (Math `math.backtest.result.v1`: status, metrics, trades, digests) |
| `/api/levels/meta?symbol` | local imported Meta archive (see below); no Grid call |

System and compute-job views answer `{"source", "state", "data"}` with
`state` `OK`, `NOT_CONFIGURED` (no `TERMINAN_GRID_URL`, no network attempted)
or `UNAVAILABLE` (Grid failed, refused or answered outside the contract;
answers are capped at 1 MiB, must be JSON objects of the expected shape and
are projected onto known fields). A Math result that claims
`execution_authority` or `trading_authorized` is refused. All `/api/` GET
routes answer only loopback `Host` names (DNS-rebinding defence).

Without `TERMINAN_GRID_URL` every view is empty. When Grid fails or answers
outside the contract, routes return 503 `{"error": "Grid unavailable"}`
without details. Responses are capped at 4 MiB; redirects are not followed.

Test with `python -m unittest discover -s tests` (CI) or `python -m pytest -q tests`.

DOM, tape and live trading are deliberately disabled pending a streaming L2
adapter. The service only binds to loopback.

The monitor page (`/monitor`) shows the fleet, Grid health/lifecycle/update
state, compute jobs with their result metrics, and the operator controls.

## Strategies on the chart (`/strategies`)

The **Воспроизвести стратегию** button animates one selected run from the
beginning of its available history: play/pause, speed, candle steps, UTC seek,
timeline and synchronised footprint clusters, with explanations on the chart.
See [strategy replay](../docs/STRATEGY-REPLAY.md) for data limits and API.

A separate window (link «Стратегии на графике ↗» in the terminal header and in
the «Стратегии на истории» tab) that shows where a simulated strategy entered
and left, on the instrument's candles over the whole stored history:

- candles of 1m…1d, dragged back and forward in time; older and newer candles
  load lazily (`/api/candles?end_ms=`); the wheel zooms;
- entry markers (▲ long, ▼ short), exit markers (■ green profit, red loss,
  label TP / SL / T for time), an arrow from entry to exit; the selected trade
  shows its TP and SL lines and a tooltip / side panel with times, prices,
  size, fee, net PnL in USDT and %, exit reason, the signal of the entry, the
  holding time and the take-profit aim net of fees (flagged below 1 %);
- layers from Grid: higher-timeframe levels (timeframe, number of tests),
  level reactions, micro-agent signals, order-book walls, micro patterns;
- statistics of the chosen source, variant / run and period: trades, win
  rate, average / median / total net PnL, profit factor, max drawdown, Sharpe
  (daily, annualized; and per trade), holding time, TP / SL / time exits, by
  month, hour and regime, the equity and drawdown curve under the chart;
- the trade table sorts and filters; a click moves the chart to the trade;
- a "data honesty" line: simulation or paper, `trading_authorized=false`, the
  cost model, the requested window and the window the trades cover, and
  whether the selection was truncated.

| Terminan route | Source |
|---|---|
| `/api/strategy-view/sources` | static list of sources, layers, and the sources that have no per-trade data |
| `/api/strategy-view/runs?symbol&source` | journal variants (`/market/v1/strategy-journal`), simulation runs (`/paper/v1/strategy-history`), the paper account |
| `/api/strategy-view/trades?symbol&source&run&start_ms&end_ms[&stats=0]` | trades in one shape plus statistics; journal pages of ≤ 1000 newest-first, back in time, ≤ 50 000 trades added up, ≤ 2000 sent (`next_end_ms` pages further) |
| `/api/strategy-view/layers?symbol&start_ms&end_ms&layers` | `/market/v1/chart-layers` (≤ 92 days, walls ≤ 2 days, ≤ 1000 rows per layer, each layer with its own statement timeout) |

The window is also a tab of the terminal («Стратегии на графике»). It gives one
view of every source: a table of all sources for the instrument (click one to
show it), the journal patterns (`/api/strategy-journal/patterns`), the research
protocol, campaigns and orchestrator (`/api/research`, `/api/research/orchestrations`,
`/api/research/campaign-report`), and the layers below. For a journal variant
the answer also carries `whole_history`, Grid's own totals and bucketed equity
over every trade (`/market/v1/strategy-journal/stats`); without a period the
equity panel draws that curve.

Sources: `journal:legacy_grid`, `journal:volatility_harvest`,
`journal:density_bounce`, `journal:poc_reversion`, `journal:book_tape_scalp`, `journal:strategy_audit`
(every entry and exit of the strategy journal over the whole history), `simulation` (scientific simulation runs: returns in bps,
no prices, markers at the candle close), `paper` (closed round trips of the
paper engine). Compute-job backtests, research experiments / campaigns and the
orchestrator publish metrics only and are listed under «Источники» as not
drawable. The statistics are bookkeeping over trades Grid already simulated
(`terminan/strategy_view.py`); Terminan computes no prices, levels or signals.
The browser test uses the test fixture `tests/fixtures/strategy_view_fixture.json`
(three hand-built trades), which is outside the package and marked as test data.

## Operator control (MVP)

Terminan's first write actions. They only forward allowlisted commands to
Grid; Terminan executes nothing itself.

| Terminan route | Grid call |
|---|---|
| `POST /api/control/nodes/{node_id}/pause` | `POST /nodes/{node_id}/commands` `{"action":"pause"}` |
| `POST /api/control/nodes/{node_id}/resume` | `POST /nodes/{node_id}/commands` `{"action":"resume"}` |
| `POST /api/control/nodes/{node_id}/restart` (body `{"confirm":"restart"}`) | `POST /nodes/{node_id}/commands` `{"action":"restart"}` |
| `POST /api/control/jobs` (body: `math.backtest.job.v1` request without `job_id`) | `POST /compute/jobs` |
| `POST /api/control/jobs/{job_id}/cancel` | `POST /compute/jobs/{job_id}/cancel` |

Safety model (everything fails closed):

- **Off by default.** Enabled only when `TERMINAN_CONTROL_TOKEN` is set to at
  least 16 characters; otherwise every control route answers 403
  `CONTROL_DISABLED`. The operator types the token into the monitor page; it
  is held in page memory and sent as `X-Terminan-Operator-Token`, compared in
  constant time.
- **CSRF / DNS rebinding.** `Host` must be `127.0.0.1`, `localhost` or
  `[::1]` with a port; `Origin` is required and must equal `http://<Host>`;
  `Sec-Fetch-Site`, if sent, must be `same-origin`; the custom header
  `X-Terminan-Control: 1` is required (Terminan never answers CORS preflights).
- **Strict input.** `application/json` only, at most 16 KiB, no
  transfer/content encoding, no duplicate keys or non-finite numbers, no query
  string. Only the five actions above exist; `stop`, `update`, `uninstall`,
  lifecycle changes etc. are 404 `UNKNOWN_CONTROL_ACTION`. Job requests are
  checked structurally (schema, strategy id/version/parameters, 1-256 symbols,
  `start_ms < end_ms`, known timeframe, positive decimal-string capital);
  Grid assigns `job_id` and Math validates again.
- **Audit.** Every action that passes the provenance check is appended to
  `<state dir>/control-audit.jsonl` (mode 0600, append-only, fsync) *before*
  Grid is called (if the audit line cannot be written the action is refused
  with 503 `AUDIT_LOG_UNAVAILABLE`), and its outcome (`ACCEPTED`, `REFUSED`,
  `GRID_REFUSED`, `GRID_UNAVAILABLE`) afterwards. Tokens and request bodies
  are never logged; job submissions are logged by `request_sha256`.
  Provenance (CSRF) refusals are not logged so a foreign page cannot grow the
  log. State dir: `TERMINAN_STATE_DIR`, else `%LOCALAPPDATA%/Terminan`, else
  `~/.terminan`.
- **No secret exposure.** The Grid token is sent only to Grid; answers to
  the browser are projected (`command_id`/`job_id`, `status`); Grid error text
  is never passed through.
- Loopback bind is unchanged; there is still no remote authentication, so
  Terminan must not be exposed beyond the operator's machine.

## Offline paper replay (Stage 8, NO_GO)

The original Terminan screen now has a dedicated **OFFLINE / UNATTESTED**
paper-replay panel. Its POST route is part of the existing loopback server:

- `POST /api/paper/replay` accepts `terminan.paper.replay.v1`, at most
  256 KiB and 1024 ordered market events, never real orders.
- The replay is executed by Math (`POST /math/v1/paper/replay` on the Math
  service): Math computes every closed-minute POC and every fill. Terminan
  validates the request, keeps the optional receipt ledger and shows results.
- Events are caller supplied, not authenticated Grid market data; outputs
  have `trading_authorized=false`, `execution_authority=false`,
  `status=OFFLINE_UNATTESTED`, deterministic request and result SHA-256.
- Accepted event types: `closed_minute` (published at the next minute
  boundary, with Math profile/close), `trade` (paper prices only),
  and `gap` (invalidate entry reference). JSON Decimal prices are strings.
- By default the replay is stateless. If `TERMINAN_PAPER_LEDGER` points
  to a dedicated local SQLite file, `run_id` is bound to an immutable receipt.
  An identical request returns that receipt after restart (without rerunning
  Math); a changed request with the same `run_id` is rejected. Dedicated
  storage is not a Grid market database, distributed checkpoint, or a
  production PostgreSQL results schema. No real exchange subscription exists.

Minimal *synthetic offline* example for pasting into Terminan (not Bybit data):

```json
{
  "schema": "terminan.paper.replay.v1",
  "run_id": "offline-sample",
  "source": {
    "snapshot_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "as_of_ms": 62000,
    "units": {"price": "quote/base", "volume": "base"}
  },
  "parameters": {},
  "events": [
    {"kind": "closed_minute", "event_ms": 60000, "symbol": "BTCUSDT",
     "profile": [{"price": "100", "volume": "1"}], "close": "100"},
    {"kind": "trade", "event_ms": 61000, "symbol": "BTCUSDT", "price": "102"},
    {"kind": "trade", "event_ms": 62000, "symbol": "BTCUSDT", "price": "100"}
  ]
}
```

`source.as_of_ms` must not precede any event (Math refuses lookahead). If the
Math service is not reachable, Terminan returns `503 MATH_SERVICE_UNAVAILABLE`
rather than substituting a second algorithm. This is offline development
functionality, **not release acceptance**. No live trading route exists.

## Math service (the only way Terminan reaches Math)

Terminan never imports Math. Every calculation (levels, POC, footprint,
order-flow, tape and wall metrics, paper replay and the companion's paper
session) is a call to the versioned Math service API (`math.service.v1`,
module `terminan.math_client`):

- `TERMINAN_MATH_URL`, default `http://127.0.0.1:18780` (plain HTTP only to
  a loopback host; otherwise `https://`).
- `TERMINAN_MATH_TOKEN`, the Math service token (`MATH_SERVICE_TOKEN` of the
  `math-service` process); sent only in the `x-math-token` header.

Math refusals of bad input surface as `ValueError` (HTTP 400 from the
Terminan API); an unreachable or failing Math service as `MathUnavailable`
(HTTP 503). Tests start the real Math service in a separate process
(`tests/math_service_peer.py`; `TERMINAN_TEST_MATH_PYTHON` names a separate
Math environment, `TERMINAN_REQUIRE_MATH_SERVICE=1` makes its absence a
failure). Trade sizing and ruin accounting live in Math with the engine.

## Independent package (Stage 9 candidate)

Terminan is packaged as `unified-terminan==0.1.0` and remains a separate
module, with no required exchange client, database installer or Math runtime:

```sh
python -m pip wheel --no-deps -w dist .
python -m pip install --no-deps dist/unified_terminan-0.1.0-py3-none-any.whl
terminan
```

The console command binds only to loopback by default (`TERMINAN_PORT`,
default 8765). The installed wheel includes the existing HTML terminal and
monitor resources. History and status UI can run without Math; calculations
answer 503 until the Math service is reachable. Do not install Math into
Terminan's environment or grant raw database writes.

CI tests Terminan under Python 3.11, 3.12 and 3.13 on Windows and Ubuntu,
with the Math service from a separate CPython 3.13 Math environment pinned to
the Math candidate commit, including independent wheel build, installed-origin
import checks and the strict installed API-isolation gate. This proves only package import/resources;
actual installer, authenticated cross-host Grid and Unified integration,
source-origin acceptance and physical Windows E2E require further gates.

## Optional historical comparison metadata (Stage 12, unqualified)

`terminan.paper.replay.v1` may include a `comparison` object with
`schema: "terminan.grid.comparison.v1"`, `dataset_id`, `dataset_hash`
(64 lowercase hex), `strategy_name: "meta.poc.next_minute"`,
`setup: "POC"`, `variant: "BASE"`, a nonnegative integer `fold`,
`symbol`, and `comparison_group: "<run_id>:<symbol>:POC"`.

This context **does not** download or attest a Grid dataset. It is a
caller-supplied historical grouping label for the *only strategy actually
implemented* by Terminan's current offline PaperEngine. REGIME, MARKOV, ML
and other Grid variants fail closed; the API does not claim to run them.
The result explicitly records `dataset_qualified=false` and marks every
required dataset's coverage `false`. Do not use it for source-qualified
performance claims or live strategy execution.

When `comparison` is provided, the result also includes
`receipt_checkpoint.state=COMPLETE_RESULT_ONLY` with
`resumable=false` and the committed request digest. It documents a
finished, recoverable receipt, **not** an in-progress event cursor or a
distributed resume/checkpoint protocol. Supplying an unknown checkpoint
field on replay is rejected, rather than replaying a partial state.

The existing Grid-only v1 instrument/history API and Unified Gateway still
require authenticated, version-pinned real-source acceptance before paper
history/live consumers are enabled. No real orders are supported.

## MetaScalp companion (`terminan/companion`)

The desktop companion for the MetaScalp terminal, formerly the separate
`YehorBabenko88/meta_analyse` repository, is part of Terminan:

```
pip install -e ".[companion]"
TERMINAN_GRID_URL=http://grid:8000 TERMINAN_GRID_TOKEN=... terminan-companion
```

- **Market data only from Grid.** Watchlist (top 24h movers), instruments and
  tick sizes, open interest: `/market/v1/overview` and `/instruments`.
  Order-flow history: Grid's stored footprint (`/market/v1/footprint` with
  `start_ms`/`end_ms`, volume per minute, price and aggressor side).
  Live trades and the sequence-checked order book: Grid's
  `/market/v1/live` WebSocket relay, with explicit `gap` events. The companion
  opens no Bybit connection and no database of another module.
- **Analysis**: footprint, tape velocity, walls/liquidity, order-flow metrics,
  feed freshness and health, computed by Math's kernels via the Math service.
- **MetaScalp**: local API discovery, opening combos, publishing verified
  levels (`terminan/metascalp_levels.py` ownership rules) and level-crossing
  notices. The reconciliation journal is a local SQLite file
  (`TERMINAN_COMPANION_STATE`, default `~/.terminan/companion/`).
- **Paper only**: the monitor uses `terminan.paper.PaperEngine`; no exchange
  orders are ever sent.

### Retired Meta data (`uni.donor-retirement.meta-export.v1`)

UNI exports the retired `meta_analyse` schema once, read-only, as a verified
bundle. Terminan receives four of its tables:

| Table | Disposition | Terminan receiver |
|---|---|---|
| `paper_fills` | INGEST | `terminan.paper_ledger.PaperReplayLedger.import_meta_fills` (UNI `terminan-import-fills`) |
| `level_map`, `level_sync_journal` | INGEST | `terminan.meta_levels_import.MetaLevelArchive` |
| `checkpoints` | ARCHIVE_ONLY | `MetaLevelArchive`, verified rows kept for audit; nothing resumes them |

```
python -m terminan.meta_levels_import verify <bundle>
python -m terminan.meta_levels_import import <bundle> --store <levels.sqlite3> [--source-id ID]
python -m terminan.meta_levels_import receipt --store <levels.sqlite3> --source-id ID
```

`import` verifies the whole bundle itself (manifest digest, file SHA256,
`meta.persisted-state.digest.v1` row digests, row counts, canonical rows,
manifest rebuilt from the pinned table map, no extra files or symlinks),
then writes the three tables to a dedicated local SQLite file in one
transaction, and prints a `terminan.meta-levels-import-receipt.v1` receipt
with `(table, row_count, sha256, file_sha256)` per table for comparison with
the manifest. The source ID defaults to the bundle label. Retrying the same
bundle returns the stored receipt; a different bundle under the same source
ID is refused (`ReplayConflict`); any failure rolls back the whole import.
Errors are printed as `ERROR <code>` with exit status 2. Grid, Math and
`paper_fills` tables are refused (`TABLE_NOT_OWNED:<table>`).

The terminal's levels panel shows the imported ownership read-only when
`TERMINAN_META_LEVELS_ARCHIVE` (an existing archive file; the viewer never
creates one), `TERMINAN_META_LEVELS_SOURCE_ID` and
`TERMINAN_META_LEVELS_CONNECTION_ID` are set (`GET /api/levels/meta`);
otherwise the panel is hidden. The archive holds `signature -> metascalp_id`
only (no prices), so it is listed, not drawn on the chart.

Imported level ownership is a read-only previous-state seed:
`MetaLevelArchive.level_ownership(source_id, connection_id, symbol)` gives
`{signature: metascalp_id}` for `metascalp_levels.confirmed_owned_ids`, and
`sync_record(...)` gives a companion `SyncRecord` for
`companion.recovery.decide_recovery`. The MetaScalp terminal stays the
authority; levels are still recomputed from verified history before any
terminal change.

Meta's own PostgreSQL storage, Bybit archive downloader, history backfill and
Windows service commissioning were dropped: Grid collects and stores market
history. Tests: `pytest tests/companion` (CI: `.github/workflows/companion.yml`).
