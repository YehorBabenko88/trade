# Animated strategy replay in Terminan

Open **Стратегии на графике**, choose one source and variant/run, press
**Показать**, then **Воспроизвести стратегию**. The journal's detail panel also
has a direct animation link for that exact variant (`/strategies?...&replay=1`).
The player loads the journal's stored-history beginning (or the selected period), rather than
the newest page of trades. For sources without a full-history index it uses
the available run history; an unknown truncated beginning is refused.

Controls: play/pause, one candle forward/back, restart, next trade event,
0.25–32 candles/second, timeline scrubber, UTC date/time, timeframe, and
**Кластеры + свечи**. Changing the timeframe/view pauses and reloads the same
historical time. Changing the instrument/source/variant or selection ends
the replay. Completing it restores the original chart and statistics.

The chart follows the replay clock; entries, exits, connecting arrows and
net results appear in historical order. The explanation on the chart uses
the stored signal and the existing reason translators, including the new
footprint, flow, learning and mathematical strategy families. An expandable
event list preserves simultaneous trades instead of silently showing only
the last marker. Missing signal values are labelled; text is rendered with
`textContent`. Whole-run statistics are hidden during replay.

## Data and execution boundaries

This is read-only visualisation of saved simulation/paper records. It does
not rerun a strategy, generate orders, train a model, reveal a sealed holdout
or recompute entry decisions. Sources with only aggregate campaign/compute
metrics still cannot produce an animation of individual trades.

One step closes a candle. Events within that interval are ordered by their
stored millisecond timestamps (exit before entry on an exact tie). OHLC
does not identify the intrabar price path. Tick animation is not invented.
Scientific simulation records without execution prices use approximate
candle-close marker placement, explicitly labelled in the player.

The journal contains final TP/SL values, not the timestamped history of
order modifications. These levels and inferred price excursions are hidden
in replay. Exact animations of trailing stops require persisting their
modification events in the originating simulator. No initial stop is
reconstructed from its final value.

Footprints are fetched for the same candle window and only drawn for closed
candles. Grid's footprint upper bound is exclusive; its candle upper bound
is inclusive. Missing retained profiles are labelled, not rebuilt from
OHLC. Replay pauses on HTTP/refused-data failures and can retry. Data gaps
remain gaps on the timeline. History remains the source's current stored
history, not an immutable snapshot protected against external republication.

## Existing-module integration

`GET /api/strategy-view/replay` accepts `symbol`, `source`, one `run`,
`timeframe`, `start_ms`, `end_ms`. Time bounds must align to the timeframe,
be valid, and cover at most 128 candles. Terminan reads the existing Grid
candle and trade APIs using its read token. Grid journal `trades?overlap=true`
also includes positions entered before the window whose exit is later or
still absent. The default trade API behaviour stays compatible.

The response (`terminan.strategy-replay.v1`) carries identity, bounds,
`complete`, `reason`, candles, trades, and `trading_authorized=false`.
Deadline, pagination ambiguity or trade-count truncation never counts as a
complete frame. The player halves a truncated window down to one candle;
if still incomplete it stops with an explicit error. The scientific source
also refuses the existing 5000-record source cap as incomplete history.

The browser retains one window: at most 128 candles and 2000 trade records,
plus the footprint response bounded by the existing API. It does not load
years of candles into RAM. Playback has a single timer, waits for buffering,
and pauses when the page is hidden. Aborted/late requests cannot replace a
new seek or revive a closed player. Network and rendering speed can reduce
the effective selected rate; no simulation events are dropped to catch up.
No database migration, new service, installation dependency or background
worker is needed. The player modules are included in Terminan's static
allowlist and wheel package.

## Validation

Unit tests cover causal projection, equal-time ordering, closed bars, gaps,
rewind, end-of-history, timer speed, HTTP recovery, cancellation and truncated
frames. HTTP tests use real Terminan and fake Grid servers to verify routing,
read-only credentials and overlap forwarding. Native PostgreSQL tests verify
old open positions and exits outside the visible window, without mixing
variants. Chrome tests exercise the actual controls, markers, future-result
masking, cluster synchronisation and restoration of the ordinary chart.
