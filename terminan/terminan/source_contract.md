# Source-owned integration contract (proposal v1)

Terminan must not connect to Bybit or run a market-data WebSocket. Cluster Grid owns exchange subscriptions, authoritative data and the distribution of compute jobs; Math performs all computations, including strategy backtests. Grid exposes authenticated HTTP APIs on the existing private network; Terminan consumes them, with no new database, and sends only the allowlisted operator commands listed below.

## Cluster Grid gateway

- GET /internal/v1/instruments: symbol, state (active/delisted), supported timeframes, freshness.
- GET /internal/v1/candles?symbol=&timeframe=&from_ms=&to_ms=: closed/open flag, OHLCV, source timestamps.
- GET /internal/v1/footprint?symbol=&from_ms=&to_ms=: 1m price-level buy/sell volume, POC, source watermark, missing coverage intervals.
- GET /internal/v1/book/snapshot?symbol=: sequence, bids/asks, event timestamp; returns UNAVAILABLE if no source book snapshot.
- GET /internal/v1/tape?symbol=&from_ms=&to_ms=: source-executed trades, not aggregate candle volume.
- GET /internal/v1/events?symbol=&cursor=: incremental book/tape events with sequence and reconnect gap detection; transport is source-owned. Terminan does not open an exchange WebSocket.

## Backtest results gateway (historical proposal; superseded by Grid compute jobs below)

- GET /internal/v1/runs?symbol=: immutable run ID, strategy/version, timeframe, dataset fingerprint, parameters, coverage, completion/fencing status.
- GET /internal/v1/runs/{run_id}/trades?cursor=: authoritative per-trade entry/exit timestamps, price, direction, quantity, fees, realized PnL, stop/target, reason, execution assumptions.
- GET /internal/v1/runs/{run_id}/signals?cursor=: evaluated strategy events, including POC-close signals with candle timestamp, POC level, direction, decision reason and whether an order was actually simulated.
- GET /internal/v1/runs/{run_id}/metrics: metrics and denominator, sample count, drawdown, fee/slippage assumptions.
- GET /internal/v1/science?run_id=: method/version, hypotheses, datasets, confidence, out-of-sample splits, charts, artifacts and publication/fencing status.

## Grid coordinator views and compute jobs (implemented, r73 contract)

Terminan calls these with `x-grid-token`; answers are capped (1 MiB views,
64 KiB control answers), must be JSON objects and are projected onto known
fields. Unknown fields are ignored.

- `GET /health` -> `{ok: bool, service, runtime_state}`.
- `GET /status` -> `{nodes: {node_id: {...}}, assignments: {node_id: [SYMBOL]}, instrument_count: int}`.
- `GET /lifecycle` -> `{phase, completed: [str], details: {}, capabilities: {str: bool}, updated_at}`.
- `GET /control/update/status` -> `{running: bool, state, version, current, previous, pending, ...}`.
- `GET /compute/jobs?limit=` -> `{jobs: [job]}`; `GET /compute/jobs/{job_id}` -> `job`; a job is
  `{job_id, status, job_type?, node_id?, attempts?, created_at?, updated_at?, started_at?, finished_at?, error?, request?}`
  where `request` is the `math.backtest.job.v1` request. Grid 404 -> Terminan 404.
- `GET /compute/jobs/{job_id}/result` -> a `math.backtest.result.v1` document, either at the top
  level or as `{result: <document>}`; `job_id` must match; `execution_authority` and
  `trading_authorized` must be `false`.
- `POST /compute/jobs` (request without `job_id`) and `POST /compute/jobs/{job_id}/cancel` (`{}`)
  -> `{job_id, status}`.
- `POST /nodes/{node_id}/commands` `{action}` with `action` in `pause|resume|restart` only
  -> `{command_id, status}`.

Grid 400/404/409/422 on a control call -> Terminan `GRID_REFUSED` (404/409);
any other failure -> 503 `Grid unavailable`. Grid error text is never relayed.

## Retired Meta data (one-time import)

The retired Meta `meta_analyse` schema reaches Terminan only as a UNI export bundle (`uni.donor-retirement.meta-export.v1`), never as a database connection. `paper_fills` goes to `PaperReplayLedger.import_meta_fills`; `level_map` and `level_sync_journal` (INGEST) and `checkpoints` (ARCHIVE_ONLY) go to `terminan.meta_levels_import`, which verifies the whole bundle before reading its own tables and stores them in a dedicated local SQLite file with an acceptance receipt (`terminan.meta-levels-import-receipt.v1`). Grid and Math tables in the bundle are verified but never read.

## Semantics

All event times are UTC Unix milliseconds. Candles are keyed by open time and timeframe. Event markers are not snapped to the nearest candle when timestamps differ. Never invent trades from aggregate metrics or infer real fills from signal events. Filter run results by symbol and exact dataset fingerprint. No look-ahead: a POC-close decision at minute T is available only after that candle closes; a trade fill cannot be backdated to that candle close unless execution evidence exists. Footprint POC ties are resolved deterministically. Distinguish historical, partial, stale, unavailable and live states. For large history, paginate and cap rows; no unbounded queries. API versions evolve additively; unknown fields are ignored. Scientific visualizations must label in-sample vs out-of-sample.

## Security and reliability

Read-only credentials, allowlisted private hosts, no trading keys in Terminan, request timeouts, bounded concurrency, cache headers and explicit stale watermarks. Source workers should publish through their own bounded queues and never block ingestion for a slow viewer. Sequence gaps force resync from snapshot. Tests must cover duplicate events, late/out-of-order messages, restart, delisting, gaps, stale data, absent L2, partial fills, fee accounting, run version drift, source outages, timezones and dataset consistency.
