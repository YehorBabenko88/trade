"""Typed values that flow between research methods.

Every series is a Python list aligned to one bar grid (index ``i`` is the bar
that closes at ``times[i] + step``). A missing bar is ``None``. A value at
index ``i`` may only depend on inputs at indices ``<= i`` (plus the method's
declared ``lag_bars``, see :mod:`.spec`).
"""
from __future__ import annotations

# Source types (built from Grid's history document) and derived types.
PRICE_SERIES = "PriceSeries"            # close price, unit "price"
RETURN_SERIES = "ReturnSeries"          # log return of the bar, unit "bps"
VOLUME_SERIES = "VolumeSeries"          # traded base volume of the bar, unit "volume"
OHLC_SERIES = "OHLCSeries"              # (open, high, low, close) tuples, unit "price"
TRADE_TAPE = "TradeTape"                # (buy_volume, sell_volume, trade_count) per bar, unit "volume"
BOOK_SNAPSHOT_SERIES = "BookSnapshotSeries"  # {"bid","ask","bid_size","ask_size"} at bar close, unit "price"
MULTI_SERIES = "MultiSeries"            # (own close, peer close) tuples, unit "price"
# Perpetual-swap state known at the bar close (Grid ``derivatives_metrics``):
# {"funding_rate", "open_interest", "long_short_ratio", "premium_index"}, each
# the latest stored observation strictly before the close (None when stale).
DERIVATIVES_SERIES = "DerivativesSeries"  # unit "dimensionless"
# Per-minute order-book state known at the bar close (see ``book_features``):
# notional per depth band, spread, the nearest walls (densities) and their
# fate; the latest observation strictly before the close, None when stale.
BOOK_FEATURES = "BookFeatures"          # unit "dimensionless"
# Price levels known at the bar close (swing pivots, prior-day high/low/close,
# rolling volume-profile POC / value area, stored levels): see ``levels_source``.
LEVEL_SET = "LevelSet"                  # unit "price"
# Per-bar footprint: ((price, buy_volume, sell_volume), ...) sorted by price.
FOOTPRINT_SERIES = "FootprintSeries"    # unit "volume"
SCALAR_FEATURE = "ScalarFeature"        # one finite float per bar
REGIME_LABEL = "RegimeLabel"            # one label (str) per bar from a declared set
SPREAD = "Spread"                       # residual of a hedged pair, unit "log_price"
FORECAST = "Forecast"                   # output of a fitted mapping, unit "bps"

SOURCE_TYPES = (PRICE_SERIES, RETURN_SERIES, VOLUME_SERIES, OHLC_SERIES, TRADE_TAPE,
                BOOK_SNAPSHOT_SERIES, MULTI_SERIES, DERIVATIVES_SERIES, BOOK_FEATURES, LEVEL_SET,
                FOOTPRINT_SERIES)
DERIVED_TYPES = (SCALAR_FEATURE, REGIME_LABEL, SPREAD, FORECAST)
ALL_TYPES = SOURCE_TYPES + DERIVED_TYPES

# Units. "label" is categorical; every other unit is a real number.
UNITS = ("bps", "ratio", "zscore", "probability", "label", "bars", "dimensionless",
         "price", "log_price", "volume")
# A feature that is a dimensionless or return-like real number; most
# downstream statistics accept these and nothing else.
CONTINUOUS = frozenset(("bps", "ratio", "zscore", "probability", "dimensionless"))

# Natural unit of each source type.
SOURCE_UNITS = {PRICE_SERIES: "price", RETURN_SERIES: "bps", VOLUME_SERIES: "volume",
                OHLC_SERIES: "price", TRADE_TAPE: "volume", BOOK_SNAPSHOT_SERIES: "price",
                MULTI_SERIES: "price", DERIVATIVES_SERIES: "dimensionless", BOOK_FEATURES: "dimensionless",
                LEVEL_SET: "price", FOOTPRINT_SERIES: "volume"}
# Fields of a DerivativesSeries value and how long an observation stays
# current (ms): funding settles every 8h (4h/1h on some contracts); OI and the
# long/short ratio are 5-minute snapshots.
DERIVATIVE_FIELDS = ("funding_rate", "open_interest", "long_short_ratio", "premium_index")
DERIVATIVE_MAX_AGE_MS = {"funding_rate": 9 * 3_600_000, "open_interest": 30 * 60_000,
                         "long_short_ratio": 30 * 60_000, "premium_index": 30 * 60_000}

# BookFeatures: depth bands (bps from mid) and fields. ``bid_<b>``/``ask_<b>``
# is the resting quote notional within ``b`` bps of mid (None when the
# recorded book does not reach that far); ``wall_<side>_*`` describe the
# largest level within ``WALL_BAND_BPS`` that is at least ``WALL_MULT`` times the
# median level on that side (None without level data, e.g. band-only sources):
# distance (bps), notional, age (seconds, sampled once a minute), the share of
# its peak size still resting, and the previous sample's wall price with the
# share of it still resting now (0 = gone). ``resolved`` is 1 when the source
# has individual price levels (walls are meaningful), 0 for band-only sources.
BOOK_BANDS_BPS = (5, 20, 100, 500)
WALL_BAND_BPS = 50
WALL_MULT = 4.0
BOOK_FEATURE_FIELDS = (("mid", "spread_bps", "reach_bps", "resolved")
                       + tuple(f"{s}_{b}" for b in BOOK_BANDS_BPS for s in ("bid", "ask"))
                       + tuple(f"wall_{s}_{k}" for s in ("bid", "ask")
                               for k in ("bps", "usd", "age_s", "left", "prev_price", "prev_left")))
# An observation older than this at the bar close is stale (the bar gets None).
BOOK_FEATURE_MAX_AGE_MS = 120_000

NOT_AVAILABLE = "NOT_AVAILABLE"
