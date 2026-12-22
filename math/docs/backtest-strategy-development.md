# Strategy development

Strategies are versioned plugins with an ID, version and declared data requirements. Changing behavior requires a new version/fingerprint. Strategy removal or disabling does not erase historical results.

Raw market-data schema is not redesigned for individual strategies; derived features should be independently versioned.


## Legacy Grid v1: one public strategy, 28 nested variants

The existing backtest registry exposes exactly one executable identity:
`legacy_grid@1.0` (one-minute candles). A `math.backtest.job.v1` request
must use `"strategy": {"id": "legacy_grid", "version": "1.0", "parameters": {}}`.
The strategy runs the complete legacy suite; it does not select a subset.
Each symbol's result contains the following exact, case-sensitive keys under
`metrics.per_symbol.<symbol>.variants`:

| Family | Nested result keys |
|---|---|
| Base | BASE |
| Low | LOW_BASE, LOW_FIRST_TOUCH, LOW_ENTRY_010, LOW_ENTRY_025, LOW_ENTRY_040, LOW_TP20, LOW_TP25, LOW_SL075, LOW_AGE_24H, LOW_AGE_3D, LOW_AGE_7D, LOW_AGE_30D |
| High | HIGH_BASE, HIGH_FIRST_TOUCH, HIGH_ENTRY_010, HIGH_ENTRY_025, HIGH_ENTRY_040, HIGH_TP20, HIGH_TP25, HIGH_SL075, HIGH_AGE_24H, HIGH_AGE_3D, HIGH_AGE_7D, HIGH_AGE_30D |
| Reversal | REVERSAL_BASE, HIGH_SHORT, LOW_LONG |

These are result keys, not independent strategy IDs or aliases. Each key
contains its trade/win/loss counts, gross/net PnL and fees; return on capital
is included when initial capital is supplied. The per-symbol fingerprint and
output digest describe the complete execution.

For this known strategy and version, the presence of the literal
`strategy.parameters.variant` key (including null, unknown names, or an empty
value) returns `FAILED / UNSUPPORTED_VARIANT_SELECTION` before history or
execution. Other nonempty parameter objects remain
`UNSUPPORTED_PARAMETERS`. Unregistered identities or versions remain
`UNKNOWN_STRATEGY`; unknown schema fields remain refused. No new selector,
alias, registry or engine is exposed. A future selection contract requires
Math B's approved versioned DTO, source fingerprint and historical identity
mapping; the v1 all-suite behavior must be retained.

The separate `math_paper.strategy_catalog.research_strategy_catalog()`
contains eight research descriptors: four generators and four
specification-only entries. Discovery is not backtest registration or
execution authority. Neither research descriptors nor historical
specifications become executable aliases through the v1 job contract.
