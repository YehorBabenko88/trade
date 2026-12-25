"""Conservative OHLC barrier simulator for research-only outcomes.

Causality and fill rules (all chosen to bias results against the strategy):

* Never infer the trading side from a candle observed after the signal.
* The signal minute's own candle is never part of the trade: its high/low
  were (partly) observed before the signal fired.  Candles must start strictly
  after ``event_ts`` and the trade enters at the *open of the first
  post-signal minute* (a market order on the next bar).  ``entry_ref`` (the
  touched level) is validated and reported but is not used as the fill: a
  resting order at the level could only be honoured if the level were
  re-reached after the signal, and inside one OHLC bar the order of that
  touch versus the TP/SL touch is unknown.
* A stop that is gapped through fills at the worse of the bar open and the
  stop (long: ``min(open, sl)``, short: ``max(open, sl)``); a target that is
  gapped through fills at the target, never better.  A bar touching both
  barriers is counted as a stop.
* The horizon is measured in consecutive 1-minute candles.  When timestamps
  are datetimes, a missing minute (or a window that ends before the horizon)
  before the trade has exited makes the window incomplete and
  :class:`IncompleteCandleWindow` is raised so callers can report it instead
  of silently simulating across a data gap.
"""
from datetime import datetime, timedelta
from math import isfinite

MINUTE = timedelta(minutes=1)


class IncompleteCandleWindow(ValueError):
    """The forward candle window has missing minutes before the trade exited."""

    def __init__(self, message, *, reason):
        super().__init__(message)
        self.reason = reason


def _minute_floor(ts):
    return ts.replace(second=0, microsecond=0)


def _number(value, name, *, positive=False, nonnegative=False):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not isfinite(number) or (positive and number <= 0) or (nonnegative and number < 0):
        raise ValueError(f"{name} must be a finite number in the allowed range")
    return number


def _direction(signal, candle=None):
    direction = str(signal.get("direction") or "").upper()
    if direction in ("UP", "LONG", "BULL", "ABOVE"):
        return 1
    if direction in ("DOWN", "SHORT", "BEAR", "BELOW"):
        return -1
    # A missing/ambiguous direction cannot be reconstructed from future OHLC.
    raise ValueError("signal direction must be explicit before the first future candle")


def _cost(notional_bps, price):
    return abs(float(price)) * float(notional_bps) / 10000.0


def min_net_tp_bps(fee_bps, slippage_bps, min_net_profit_pct, side=1):
    """Smallest TP distance (bp of the entry) whose net result after fee and
    slippage on both fills (as ``simulate_barrier`` charges them) is at least
    ``min_net_profit_pct`` % of the notional (docs/EXIT-POLICY.md)::

        long:  X >= E (1 + c + m) / (1 - c)      short: X <= E (1 - c - m) / (1 + c)

    with ``c`` = (fee + slippage) per fill and ``m`` the minimum net fraction."""
    c = (float(fee_bps) + float(slippage_bps)) / 10000.0
    m = float(min_net_profit_pct) / 100.0
    if side > 0:
        return ((1 + c + m) / (1 - c) - 1) * 10000.0
    return (1 - (1 - c - m) / (1 + c)) * 10000.0


def simulate_barrier(signal, candles, tp_bps=40, sl_bps=25, horizon_bars=60,
                     fee_bps=5.5, slippage_bps=1.5, notional=100.0, min_net_profit_pct=None):
    """``min_net_profit_pct`` (research runs pass 1.0): a ``tp_bps`` below the
    minimum net take-profit is lifted to it, never kept (``tp_lifted``)."""
    if not isinstance(horizon_bars, int) or isinstance(horizon_bars, bool) or horizon_bars <= 0:
        raise ValueError("horizon_bars must be a positive integer")
    tp_bps = _number(tp_bps, "tp_bps", positive=True)
    sl_bps = _number(sl_bps, "sl_bps", positive=True)
    fee_bps = _number(fee_bps, "fee_bps", nonnegative=True)
    slippage_bps = _number(slippage_bps, "slippage_bps", nonnegative=True)
    notional = _number(notional, "notional", positive=True)
    if not candles:
        return None
    rows = list(candles)[:horizon_bars]
    if not rows:
        return None
    side = _direction(signal)
    reference = signal.get("entry_ref")
    if reference is not None:
        reference = _number(reference, "entry_ref", positive=True)
    event_ts = signal.get("event_ts")

    validated = []
    previous_ts = None
    for bar in rows:
        ts = bar["ts"]
        if previous_ts is not None and ts <= previous_ts:
            raise ValueError("candles must have strictly increasing timestamps")
        if previous_ts is None and event_ts is not None and ts <= event_ts:
            raise ValueError("candles must start strictly after the signal event_ts")
        previous_ts = ts
        op = _number(bar["open"], "open", positive=True)
        hi = _number(bar["high"], "high", positive=True)
        lo = _number(bar["low"], "low", positive=True)
        close = _number(bar["close"], "close", positive=True)
        if lo > min(op, close) or hi < max(op, close) or lo > hi:
            raise ValueError("invalid OHLC candle")
        validated.append((ts, op, hi, lo, close))

    # Market entry at the open of the first post-signal minute.
    entry = validated[0][1]
    requested_tp_bps, tp_lifted = tp_bps, False
    if min_net_profit_pct is not None:
        floor = min_net_tp_bps(fee_bps, slippage_bps, _number(min_net_profit_pct, "min_net_profit_pct",
                                                              positive=True), side)
        if tp_bps < floor:
            tp_bps, tp_lifted = floor, True
    tp = entry * (1 + side * tp_bps / 10000.0)
    sl = entry * (1 - side * sl_bps / 10000.0)
    if tp <= 0 or sl <= 0 or not isfinite(tp) or not isfinite(sl):
        raise ValueError("invalid barrier prices")

    if isinstance(validated[0][0], datetime):
        expected = (_minute_floor(event_ts) + MINUTE
                    if isinstance(event_ts, datetime) else validated[0][0])
    else:
        expected = None

    exit_price = None
    exit_ts = None
    reason = None
    max_fav = 0.0
    max_adv = 0.0
    used = 0
    for ts, op, hi, lo, close in validated:
        if expected is not None:
            if ts != expected:
                raise IncompleteCandleWindow(
                    f"missing 1m candle at {expected.isoformat()} before exit",
                    reason="MISSING_MINUTE")
            expected = ts + MINUTE
        used += 1
        fav = (hi - entry) if side > 0 else (entry - lo)
        adv = (entry - lo) if side > 0 else (hi - entry)
        max_fav = max(max_fav, fav)
        max_adv = max(max_adv, adv)
        hit_tp = hi >= tp if side > 0 else lo <= tp
        hit_sl = lo <= sl if side > 0 else hi >= sl
        # A stop gapped through at the open fills at the open (worse than sl).
        stop_fill = min(op, sl) if side > 0 else max(op, sl)
        if hit_tp and hit_sl:
            exit_price, exit_ts, reason = stop_fill, ts, "SL_SAME_BAR"
            break
        if hit_sl:
            gapped = (op < sl) if side > 0 else (op > sl)
            exit_price, exit_ts, reason = stop_fill, ts, "SL_GAP" if gapped else "SL"
            break
        if hit_tp:
            # Favourable gaps are not credited: fill at the target only.
            exit_price, exit_ts, reason = tp, ts, "TP"
            break

    if reason is None:
        if expected is not None and len(validated) < horizon_bars:
            raise IncompleteCandleWindow(
                f"only {len(validated)} of {horizon_bars} forward 1m candles available",
                reason="SHORT_WINDOW")
        exit_ts, exit_price, reason = validated[-1][0], validated[-1][4], "HORIZON"

    qty = notional / entry
    gross = (exit_price - entry) * side * qty
    fees = notional * fee_bps / 10000.0 + abs(exit_price * qty) * fee_bps / 10000.0
    slippage = notional * slippage_bps / 10000.0 + abs(exit_price * qty) * slippage_bps / 10000.0
    return {
        "signal_id": signal.get("signal_id"), "symbol": signal.get("symbol"),
        "setup_type": signal.get("setup_type"), "regime": signal.get("regime"),
        "event_ts": event_ts, "entry": entry, "entry_ref": reference,
        "entry_basis": "NEXT_BAR_OPEN", "exit": exit_price,
        "notional": notional, "quantity": qty, "initial_tp": tp, "initial_sl": sl,
        "exit_ts": exit_ts, "side": "LONG" if side > 0 else "SHORT", "exit_reason": reason,
        "pnl": gross, "fees": fees, "slippage": slippage, "net_pnl": gross - fees - slippage,
        "tp_bps": tp_bps, "requested_tp_bps": requested_tp_bps, "tp_lifted": tp_lifted,
        "min_net_profit_pct": min_net_profit_pct,
        "mfe": max_fav * qty, "mae": -max_adv * qty, "bars": used,
    }


async def load_forward_candles(pool, symbol, event_ts, horizon_bars):
    """Candles strictly after the signal minute, bounded to the horizon in time.

    The signal bar itself (ts == event_ts) is excluded: its high/low were
    observed before the signal fired.  The time bound keeps a LIMIT from
    reaching across days of missing data; gaps inside the bound are detected
    by :func:`simulate_barrier`.
    """
    horizon_bars = int(horizon_bars)
    rows = await pool.fetch("""SELECT ts,open,high,low,close FROM candles_1m
      WHERE symbol=$1 AND ts>$2 AND ts<=$2+make_interval(mins=>$3)
      ORDER BY ts LIMIT $3""", symbol, event_ts, horizon_bars)
    return [dict(r) for r in rows]
