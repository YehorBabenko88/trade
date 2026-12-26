"""Order-book features and order-book/level strategy signals (``book.*``).

Input ``BookFeatures`` (see :mod:`math_research_methods.book_features`): per
bar, the latest per-minute book row strictly before the close (None when
stale). Wall methods need a level-resolved source (``resolved == 1``) and
give None on band-only sources (Binance ``bookDepth``). Strategy signals with
``liquidity = "band"`` use the notional within ``band`` bps of mid instead of
a wall, so they also run on band-only sources.

Signals (0/1, decided at the bar close; the side is a parameter):

* ``book.sig_density_bounce``: a wall on the trade's side sits within
  ``near_atr`` ATR of a level known before the bar (confluence); the bar
  retested the zone and closed beyond it with the wall still >= ``min_left``;
* ``book.sig_breakout_eaten``: the bar closed through the nearest level after
  the opposite wall at that level was traded into and lost >= ``drop`` of its
  size (band: the opposite near-mid liquidity fell by ``drop``) with aggressor
  volume in the breakout direction;
* ``book.sig_false_breakout``: price closed beyond a level within the last
  ``k`` bars and is back behind it now, after the wall that carried the move
  was pulled (shrank by ``drop`` without price reaching it; band: the near-mid
  liquidity on that side fell by ``drop`` with aggressor volume NOT in that
  direction);
* ``book.sig_absorption``: aggressor delta of at least ``delta_x`` times its
  mean absolute size hit the trade-side liquidity, the bar body stayed within
  ``still_atr`` ATR, and that liquidity kept >= ``keep`` of its size.

ATR is the mean true range of ``atr`` bars. ``lag_bars = 0`` everywhere.
"""
from __future__ import annotations

import math

from .. import typesys as T
from .._num import finite, mean, sd, tail
from ..spec import MethodSpec, Output, Param, port
from .levels import above, atr, below, nearest

BOOK = port("book", T.BOOK_FEATURES)
TAPE = port("tape", T.TRADE_TAPE)
LEVELS = port("levels", T.LEVEL_SET)
OHLC = port("ohlc", T.OHLC_SERIES)
PROV = {"module": "math_research_methods.nodes.book"}
BAND = Param(20, choices=T.BOOK_BANDS_BPS)
ATR = Param(14, 2, 512)
SIDE_BA = Param("bid", choices=("bid", "ask"))
SIDE_LS = Param("long", choices=("long", "short"))
LIQ = Param("wall", choices=("wall", "band"))


def _imb(row, band):
    if row is None:
        return None
    b, a = row.get(f"bid_{band}"), row.get(f"ask_{band}")
    if b is None or a is None or not b + a > 0:
        return None
    return (b - a) / (b + a)


def _resolved(row):
    return row is not None and row.get("resolved") == 1.0 and row.get("mid") is not None


def wall_price(row, side):
    """Price of the current wall on ``side`` ('bid'/'ask'), None if none."""
    if not _resolved(row) or row.get(f"wall_{side}_bps") is None:
        return None
    d = row[f"wall_{side}_bps"] / 1e4
    return row["mid"] * (1 - d if side == "bid" else 1 + d)


def wall_fate(row, bar, side, drop=0.5):
    """+1 the previous wall lost >= ``drop`` and price reached it (eaten),
    -1 it lost >= ``drop`` without price reaching it (pulled), 0 otherwise."""
    pp, left = row.get(f"wall_{side}_prev_price"), row.get(f"wall_{side}_prev_left")
    if pp is None or left is None or left > 1 - drop:
        return 0.0
    reached = bar[2] <= pp if side == "bid" else bar[1] >= pp
    return 1.0 if reached else -1.0


def _band_ratio(rows, side, band):
    """Near-mid notional now / at the previous row (None if missing)."""
    a, b = rows[-2].get(f"{side}_{band}"), rows[-1].get(f"{side}_{band}")
    if a is None or b is None or not a > 0:
        return None
    return b / a


# ------------------------------------------------------------------ features

def _imbalance(inputs, p):
    rows = tail(inputs[0], 1)
    return None if rows is None else finite(_imb(rows[0], p["band"]))


def _imbalance_z(inputs, p):
    rows = tail(inputs[0], p["window"])
    if rows is None:
        return None
    xs = [_imb(r, p["band"]) for r in rows]
    if any(x is None for x in xs):
        return None
    s = sd(xs)
    if not s > 1e-12:
        return 0.0
    return finite((xs[-1] - mean(xs)) / s)


def _wall_distance_atr(inputs, p):
    rows = tail(inputs[0], 1)
    a = atr(inputs[1], p["atr"])
    if rows is None or a is None or not _resolved(rows[0]):
        return None
    wp = wall_price(rows[0], p["side"])
    return None if wp is None else finite(abs(rows[0]["mid"] - wp) / a)


def _wall_age(inputs, p):
    rows = tail(inputs[0], 1)
    if rows is None or not _resolved(rows[0]):
        return None
    age = rows[0].get(f"wall_{p['side']}_age_s")
    return None if age is None else finite(math.log1p(max(0.0, age) / 60.0))


def _wall_fate(inputs, p):
    rows = tail(inputs[0], 1)
    bar = tail(inputs[1], 1)
    if rows is None or bar is None or not _resolved(rows[0]):
        return None
    return wall_fate(rows[0], bar[0], p["side"], p["drop"])


def _withdrawal(inputs, p):
    rows = tail(inputs[0], p["window"] + 1)
    if rows is None:
        return None
    key = f"{p['side']}_{p['band']}"
    xs = [r.get(key) for r in rows]
    if any(x is None for x in xs):
        return None
    base = mean(xs[:-1])
    if not base > 0 or not xs[-1] > 0:
        return None
    return finite(math.log(xs[-1] / base))


def _level_asymmetry(inputs, p):
    rows = tail(inputs[0], 1)
    lv = tail(inputs[1], 1)
    a = atr(inputs[2], p["atr"])
    if rows is None or lv is None or a is None:
        return None
    c = inputs[2][-1][3]
    L = nearest(lv[0], c)
    if L is None:
        return None
    x = _imb(rows[0], p["band"])
    if x is None:
        return None
    return finite(x) if abs(c - L) <= p["near_atr"] * a else 0.0


def _wall_stop_bps(inputs, p):
    rows = tail(inputs[0], 1)
    a = atr(inputs[1], p["atr"])
    if rows is None or a is None or not _resolved(rows[0]):
        return None
    c = inputs[1][-1][3]
    if p["side"] == "long":
        wp = wall_price(rows[0], "bid")
        return None if wp is None or wp >= c else finite((c - (wp - p["buffer_atr"] * a)) / c * 1e4)
    wp = wall_price(rows[0], "ask")
    return None if wp is None or wp <= c else finite(((wp + p["buffer_atr"] * a) - c) / c * 1e4)


# ------------------------------------------------------------------ signals

def _density_bounce(inputs, p):
    rows = tail(inputs[0], 1)
    lv = tail(inputs[1], 2)
    a = atr(inputs[2], p["atr"])
    if rows is None or lv is None or a is None or not _resolved(rows[0]):
        return None
    row, (o, h, l, c), prev_c = rows[0], inputs[2][-1], inputs[2][-2][3]
    long = p["side"] == "long"
    side = "bid" if long else "ask"
    wp = wall_price(row, side)
    if wp is None or (row.get(f"wall_{side}_left") or 0.0) < p["min_left"]:
        return 0.0
    L = below(lv[0], prev_c) if long else above(lv[0], prev_c)
    if L is None or abs(L - wp) > p["near_atr"] * a:
        return 0.0
    lo_z, hi_z = min(L, wp), max(L, wp)
    tol = 0.1 * a
    if long:
        ok = l <= hi_z + tol and l >= lo_z - tol and c > hi_z
    else:
        ok = h >= lo_z - tol and h <= hi_z + tol and c < lo_z
    return 1.0 if ok else 0.0


def _breakout_eaten(inputs, p):
    rows = tail(inputs[0], 2)
    tape = tail(inputs[1], 1)
    lv = tail(inputs[2], 2)
    a = atr(inputs[3], p["atr"])
    if rows is None or tape is None or lv is None or a is None:
        return None
    bar, prev_c = inputs[3][-1], inputs[3][-2][3]
    c = bar[3]
    buy, sell, _ = tape[0]
    long = p["side"] == "long"
    L = above(lv[0], prev_c) if long else below(lv[0], prev_c)
    if L is None or abs(L - prev_c) > p["near_atr"] * a:
        return 0.0
    if not (c > L if long else c < L) or not (buy > sell if long else sell > buy):
        return 0.0
    opp = "ask" if long else "bid"
    if p["liquidity"] == "band":
        r = _band_ratio(rows, opp, p["band"])
        if r is None:
            return None
        return 1.0 if r <= 1 - p["drop"] else 0.0
    if not _resolved(rows[-1]):
        return None
    pp = rows[-1].get(f"wall_{opp}_prev_price")
    if pp is None or abs(pp - L) > p["near_atr"] * a:
        return 0.0
    return 1.0 if wall_fate(rows[-1], bar, opp, p["drop"]) == 1.0 else 0.0


def _false_breakout(inputs, p):
    k = p["k"]
    rows = tail(inputs[0], 2)
    tape = tail(inputs[1], 1)
    lv = tail(inputs[2], k + 2)
    bars = tail(inputs[3], max(p["atr"] + 1, k + 2))
    a = atr(inputs[3], p["atr"])
    if rows is None or tape is None or lv is None or bars is None or a is None:
        return None
    base_c = bars[-(k + 2)][3]
    recent = bars[-(k + 1):-1]
    bar = bars[-1]
    buy, sell, _ = tape[0]
    short = p["side"] == "short"         # short fades a breakout UP through resistance
    L = above(lv[0], base_c) if short else below(lv[0], base_c)
    if L is None or abs(L - base_c) > p["near_atr"] * a:
        return 0.0
    broke = any(b[3] > L for b in recent) if short else any(b[3] < L for b in recent)
    back = bar[3] < L if short else bar[3] > L
    if not (broke and back):
        return 0.0
    carrier = "bid" if short else "ask"   # the liquidity that carried the breakout
    if p["liquidity"] == "band":
        r = _band_ratio(rows, carrier, p["band"])
        if r is None:
            return None
        quiet = sell <= buy if short else buy <= sell   # the drop is not explained by aggressors
        return 1.0 if r <= 1 - p["drop"] and quiet else 0.0
    if not _resolved(rows[-1]):
        return None
    return 1.0 if wall_fate(rows[-1], bar, carrier, p["drop"]) == -1.0 else 0.0


def _absorption(inputs, p):
    w = p["window"]
    rows = tail(inputs[0], 2)
    tape = tail(inputs[1], w)
    a = atr(inputs[2], p["atr"])
    if rows is None or tape is None or a is None:
        return None
    o, h, l, c = inputs[2][-1]
    deltas = [b - s for b, s, _ in tape]
    scale = mean([abs(d) for d in deltas])
    if not scale > 0:
        return 0.0
    long = p["side"] == "long"
    d = deltas[-1]
    if not ((-d if long else d) >= p["delta_x"] * scale) or abs(c - o) > p["still_atr"] * a:
        return 0.0
    side = "bid" if long else "ask"
    if p["liquidity"] == "band":
        r = _band_ratio(rows, side, p["band"])
        if r is None:
            return None
        return 1.0 if r >= p["keep"] else 0.0
    row = rows[-1]
    if not _resolved(row):
        return None
    wp = wall_price(row, side)
    if wp is None or (row.get(f"wall_{side}_left") or 0.0) < p["keep"]:
        return 0.0
    into = l <= wp + 0.25 * a if long else h >= wp - 0.25 * a
    return 1.0 if into else 0.0


SIG = Output(T.SCALAR_FEATURE, "ratio", lo=0, hi=1)
SIG_DESC = " Output 1 = enter on the parameter side at the next bar, 0 = no signal."

METHODS = (
    MethodSpec("book.imbalance", "1.0.0", "orderbook", (BOOK,), Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1),
               _imbalance, {"band": BAND}, lookback=lambda p: 1,
               description="(bid - ask) / (bid + ask) resting notional within `band` bps of mid.", provenance=PROV),
    MethodSpec("book.imbalance_zscore", "1.0.0", "orderbook", (BOOK,), Output(T.SCALAR_FEATURE, "zscore"),
               _imbalance_z, {"band": BAND, "window": Param(60, 4, 2048)}, lookback=lambda p: p["window"],
               description="z-score of the band imbalance against its last `window` bars.", provenance=PROV),
    MethodSpec("book.wall_distance_atr", "1.0.0", "orderbook", (BOOK, OHLC), Output(T.SCALAR_FEATURE, "ratio", lo=0),
               _wall_distance_atr, {"side": SIDE_BA, "atr": ATR}, lookback=lambda p: p["atr"] + 1,
               description="Distance from mid to the nearest wall (density) on `side`, in ATR.", provenance=PROV),
    MethodSpec("book.wall_age", "1.0.0", "orderbook", (BOOK,), Output(T.SCALAR_FEATURE, "dimensionless", lo=0),
               _wall_age, {"side": SIDE_BA}, lookback=lambda p: 1,
               description="log(1 + minutes the current wall on `side` has rested at its price).", provenance=PROV),
    MethodSpec("book.wall_fate", "1.0.0", "orderbook", (BOOK, OHLC), Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1),
               _wall_fate, {"side": SIDE_BA, "drop": Param(0.5, 0.05, 1.0)}, lookback=lambda p: 1,
               description="The previous wall on `side` lost >= `drop`: +1 price reached it (eaten by trades), "
                           "-1 price never reached it (pulled), 0 it stayed.", provenance=PROV),
    MethodSpec("book.liquidity_withdrawal", "1.0.0", "orderbook", (BOOK,), Output(T.SCALAR_FEATURE, "ratio"),
               _withdrawal, {"side": SIDE_BA, "band": BAND, "window": Param(10, 1, 512)},
               lookback=lambda p: p["window"] + 1,
               description="log(notional within `band` bps on `side` now / its mean over the previous `window` "
                           "bars): < 0 liquidity withdrawn.", provenance=PROV),
    MethodSpec("book.level_depth_asymmetry", "1.0.0", "orderbook", (BOOK, LEVELS, OHLC),
               Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1), _level_asymmetry,
               {"band": BAND, "near_atr": Param(0.5, 0.01, 10.0), "atr": ATR}, lookback=lambda p: p["atr"] + 1,
               description="Band imbalance when the close is within `near_atr` ATR of a level, else 0.",
               provenance=PROV),
    MethodSpec("book.wall_stop_bps", "1.0.0", "orderbook", (BOOK, OHLC), Output(T.SCALAR_FEATURE, "bps", lo=0),
               _wall_stop_bps, {"side": SIDE_LS, "buffer_atr": Param(0.25, 0.0, 5.0), "atr": ATR},
               lookback=lambda p: p["atr"] + 1,
               description="Distance (bps) from the close to a stop `buffer_atr` ATR behind the wall that protects "
                           "the trade (bid wall for long, ask wall for short).", provenance=PROV),
    MethodSpec("book.sig_density_bounce", "1.0.0", "orderbook:signal", (BOOK, LEVELS, OHLC), SIG, _density_bounce,
               {"side": SIDE_LS, "near_atr": Param(0.5, 0.01, 10.0), "min_left": Param(0.5, 0.0, 1.0), "atr": ATR},
               lookback=lambda p: p["atr"] + 1,
               description="Density bounce at a level: wall + level confluence, retest, close beyond." + SIG_DESC,
               provenance=PROV),
    MethodSpec("book.sig_breakout_eaten", "1.0.0", "orderbook:signal", (BOOK, TAPE, LEVELS, OHLC), SIG,
               _breakout_eaten, {"side": SIDE_LS, "near_atr": Param(1.0, 0.01, 10.0), "drop": Param(0.5, 0.05, 1.0),
                                 "liquidity": LIQ, "band": BAND, "atr": ATR},
               lookback=lambda p: p["atr"] + 1,
               description="Level breakout after the opposite wall was eaten by aggressors." + SIG_DESC,
               provenance=PROV),
    MethodSpec("book.sig_false_breakout", "1.0.0", "orderbook:signal", (BOOK, TAPE, LEVELS, OHLC), SIG,
               _false_breakout, {"side": SIDE_LS, "k": Param(3, 1, 32), "near_atr": Param(1.0, 0.01, 10.0),
                                 "drop": Param(0.5, 0.05, 1.0), "liquidity": LIQ, "band": BAND, "atr": ATR},
               lookback=lambda p: max(p["atr"] + 1, p["k"] + 2),
               description="False breakout: back behind the level after the carrying wall was pulled." + SIG_DESC,
               provenance=PROV),
    MethodSpec("book.sig_absorption", "1.0.0", "orderbook:signal", (BOOK, TAPE, OHLC), SIG, _absorption,
               {"side": SIDE_LS, "window": Param(20, 2, 512), "delta_x": Param(2.0, 0.1, 50.0),
                "still_atr": Param(0.3, 0.01, 5.0), "keep": Param(0.8, 0.0, 1.0), "liquidity": LIQ, "band": BAND,
                "atr": ATR},
               lookback=lambda p: max(p["atr"] + 1, p["window"]),
               description="Absorption: large aggressor delta into resting liquidity, price unchanged, liquidity "
                           "kept." + SIG_DESC, provenance=PROV),
)
