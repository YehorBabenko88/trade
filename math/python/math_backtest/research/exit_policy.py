"""One exit policy for every simulated (research) trade.

Rules (docs/EXIT-POLICY.md):

* A take-profit is placed so that the NET result at the TP -- after the entry
  fee, the exit fee (maker for a resting TP limit, taker otherwise), spread
  and slippage on both fills and the funding expected over the holding period
  -- is at least ``min_net_profit_pct`` percent of the position notional
  (entry fill price x quantity). Default 1 %.
* The TP sits on a profitable level: the nearest given level (POC/VA, wall,
  swing...) at or beyond that minimum; without one, the minimum price itself.
  A TP is never at breakeven. A stop moved to the entry is a STOP
  (``BE_STOP``), never a take-profit; a time exit is a ``TIMEOUT``.
* A TP that the strategy cannot reach within its holding horizon is not
  lowered: the signal is skipped with ``TP_BELOW_MIN_NET``.
* The stop is structural (beyond the level by an ATR buffer, at least
  ``min_stop_atr`` ATR) and never inside the noise: at least ``stop_noise_k``
  full spreads (2 x half spread + slippage) from the entry.

Formulas (long; short is the mirror), ``pe`` = entry fill, ``m`` = minimum net
fraction, ``fe``/``fx`` = entry/exit fee rates, ``ax`` = adverse exit
fraction (spread + slippage, 0 for a resting limit), ``phi`` = expected
funding fraction over the hold::

    net = q (X (1 - ax) - pe) - fe pe q - fx X (1 - ax) q - phi M q >= m pe q
    long  (funding mark M <= X):      X_min = pe (1 + fe + m) / ((1 - ax) (1 - fx) - phi)
    short (M <= stop, else 1.1 pe):   X_max = (pe (1 - fe - m) - phi M) / ((1 + ax) (1 + fx))

Research only: nothing here places an order.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
import math

FUNDING_INTERVAL_MS = 8 * 3_600_000
TP_BELOW_MIN_NET = "TP_BELOW_MIN_NET"
STOP_INSIDE_NOISE = "STOP_INSIDE_NOISE"
EXIT_CLASSES = ("TP", "SL", "BE_STOP", "TIMEOUT", "OTHER")


@dataclass(frozen=True)
class ExitCosts:
    """Costs of one round trip, as fractions (fees) and basis points."""
    entry_fee_rate: float
    exit_fee_rate: float
    entry_adverse_bps: float = 0.0      # half spread + slippage paid on the entry fill
    exit_adverse_bps: float = 0.0       # paid on the TP fill (0 for a resting limit)
    funding_bps_per_8h: float = 0.0     # expected funding cost, always charged

    def __post_init__(self):
        for k, v in asdict(self).items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{k} must be finite")
        if not -0.01 <= self.entry_fee_rate < 0.05 or not -0.01 <= self.exit_fee_rate < 0.05:
            raise ValueError("fee rate out of range")
        if self.entry_adverse_bps < 0 or self.exit_adverse_bps < 0 or self.exit_adverse_bps >= 10_000:
            raise ValueError("adverse bps out of range")


@dataclass(frozen=True)
class ExitPolicy:
    min_net_profit_pct: float = 1.0
    stop_noise_k: float = 3.0           # stop distance >= k x full spread
    reach_k: float = 1.0                # reachable distance = reach_k x ATR x sqrt(holding bars)
    max_holding_bars: int | None = 48   # TIMEOUT after this many bars (None: until data end)
    stop_buffer_atr: float = 0.25       # stop beyond the level by this many ATR
    min_stop_atr: float = 0.5           # and at least this far from the entry

    def __post_init__(self):
        if not (isinstance(self.min_net_profit_pct, (int, float)) and math.isfinite(self.min_net_profit_pct)
                and 0 < self.min_net_profit_pct < 100):
            raise ValueError("min_net_profit_pct must be in (0, 100)")
        for k in ("stop_noise_k", "reach_k", "stop_buffer_atr", "min_stop_atr"):
            v = getattr(self, k)
            if not math.isfinite(v) or v < 0:
                raise ValueError(k)
        if self.max_holding_bars is not None and (type(self.max_holding_bars) is not int or self.max_holding_bars < 1):
            raise ValueError("max_holding_bars")

    @property
    def min_net_fraction(self):
        return self.min_net_profit_pct / 100.0

    def document(self):
        return asdict(self)


DEFAULT_EXIT_POLICY = ExitPolicy()


def _side(side):
    s = str(side).lower()
    if s in ("long", "buy", "1"):
        return 1
    if s in ("short", "sell", "-1"):
        return -1
    raise ValueError("side")


def funding_fraction(costs, holding_ms):
    """Expected funding cost of a hold: every settlement a hold of this length
    can cross (floor(hold / 8 h) + 1), each at ``funding_bps_per_8h``."""
    if holding_ms is None or holding_ms <= 0:
        return 0.0
    return costs.funding_bps_per_8h / 1e4 * (int(holding_ms // FUNDING_INTERVAL_MS) + 1)


def expected_entry_fill(side, reference, costs):
    """Entry fill of a market order at ``reference`` (adverse spread + slippage)."""
    return float(reference) * (1 + _side(side) * costs.entry_adverse_bps / 1e4)


def min_take_profit_price(side, entry_fill, costs, policy=DEFAULT_EXIT_POLICY, holding_ms=0, stop=None):
    """The least favourable TP price whose net result is >= the policy minimum."""
    return min_tp_price(side, entry_fill, costs, policy.min_net_fraction, holding_ms, stop)


def min_tp_price(side, entry_fill, costs, minimum_fraction, holding_ms=0, stop=None):
    """THE minimum-net take-profit formula (every simulator delegates here,
    ``math_backtest.scalp_costs`` and Grid's paper engine included).

    Funding is charged on the mark at each settlement. While a long is open
    below its TP the mark is below the TP, so its funding is bounded by
    ``phi x TP``; a short's mark is bounded by its stop (without one: 1.1 x
    entry). Both bounds are used, so the minimum also holds with funding."""
    pe = float(entry_fill)
    if not math.isfinite(pe) or pe <= 0:
        raise ValueError("entry_fill")
    m = float(minimum_fraction)
    if not math.isfinite(m) or m < 0:
        raise ValueError("minimum_fraction must be finite and nonnegative")
    phi = funding_fraction(costs, holding_ms)
    ax = costs.exit_adverse_bps / 1e4
    if _side(side) > 0:
        denominator = (1 - ax) * (1 - costs.exit_fee_rate) - phi
        if denominator <= 0 or not math.isfinite(denominator):
            raise ValueError(TP_BELOW_MIN_NET)
        x = pe * (1 + costs.entry_fee_rate + m) / denominator
        if x <= 0 or not math.isfinite(x):
            raise ValueError(TP_BELOW_MIN_NET)
        return x
    mark = max(float(stop), pe) if stop is not None else 1.1 * pe
    x = (pe * (1 - costs.entry_fee_rate - m) - phi * mark) / ((1 + ax) * (1 + costs.exit_fee_rate))
    if x <= 0 or not math.isfinite(x):
        raise ValueError(TP_BELOW_MIN_NET)
    return x


def meets_min_net(side, entry, target, entry_fee, exit_fee, minimum, *, exit_adverse=0, funding=0, mark=None):
    """Exact check ``net >= minimum x entry notional`` per unit of quantity,
    without division: works with Decimal prices when every argument is
    Decimal (``exit_adverse``/``funding`` are fractions, ``mark`` the funding
    mark, by default the target for a long and the entry for a short)."""
    s = 1 if _side(side) > 0 else -1
    px = target * (1 - s * exit_adverse) if exit_adverse else target
    m = (target if s > 0 else entry) if mark is None else mark
    return s * (px - entry) - entry * entry_fee - px * exit_fee - funding * m >= entry * minimum


def net_fraction_at_exit(side, entry_fill, raw_exit, costs, holding_ms=0, *, exit_adverse_bps=None,
                         exit_fee_rate=None, funding_mark=None):
    """Net result of a round trip as a fraction of the entry notional, with the
    funding bound of ``min_take_profit_price`` (mark = exit for a long, the
    stop or 1.1 x entry for a short)."""
    s = _side(side)
    pe = float(entry_fill)
    ax = (costs.exit_adverse_bps if exit_adverse_bps is None else exit_adverse_bps) / 1e4
    fx = costs.exit_fee_rate if exit_fee_rate is None else exit_fee_rate
    px = float(raw_exit) * (1 - s * ax)
    mark = float(raw_exit) if s > 0 else (funding_mark if funding_mark is not None else 1.1 * pe)
    return (s * (px - pe) - costs.entry_fee_rate * pe - fx * px - funding_fraction(costs, holding_ms) * mark) / pe


def beyond(side, price, floor):
    """True when ``price`` is at least as favourable as ``floor`` for ``side``."""
    return price >= floor if _side(side) > 0 else price <= floor


@dataclass(frozen=True)
class ExitPlan:
    take_profit: float | None
    stop_loss: float | None
    tp_basis: str | None            # LEVEL | MIN_NET
    stop_basis: str | None          # STRUCTURE | ATR | NOISE_FLOOR
    min_take_profit: float | None
    expected_entry: float
    expected_net_pct_at_tp: float | None
    skip_reason: str | None = None

    @property
    def skipped(self):
        return self.skip_reason is not None

    def document(self):
        return asdict(self)


def structural_stop(side, entry, *, level=None, atr_pct=None, spread_bps=0.0, policy=DEFAULT_EXIT_POLICY):
    """Stop beyond ``level`` by ``stop_buffer_atr`` ATR, at least ``min_stop_atr``
    ATR and ``stop_noise_k`` full spreads away from ``entry``. Returns (price, basis)."""
    s = _side(side)
    e = float(entry)
    atr = max(float(atr_pct or 0.0), 0.0) * e
    noise = policy.stop_noise_k * max(float(spread_bps), 0.0) / 1e4 * e
    cands = [(policy.min_stop_atr * atr, "ATR"), (noise, "NOISE_FLOOR")]
    if level is not None:
        lv = float(level)
        d = s * (e - lv) + policy.stop_buffer_atr * atr
        if d > 0:
            cands.append((d, "STRUCTURE"))
    dist, basis = max(cands, key=lambda x: x[0])
    if dist <= 0:
        raise ValueError(STOP_INSIDE_NOISE)
    return e - s * dist, basis


def plan_exit(side, reference, costs, policy=DEFAULT_EXIT_POLICY, *, levels=(), stop_level=None,
              atr_pct=None, spread_bps=None, bar_ms=None):
    """Exit plan for a market entry at ``reference``.

    ``levels``: candidate profit levels (any order); the nearest one at or beyond
    the minimum net TP is used, else the minimum itself. ``atr_pct`` (per bar) and
    ``policy.max_holding_bars`` bound what is reachable: a TP farther than
    ``reach_k x ATR x sqrt(holding bars)`` skips the signal (``TP_BELOW_MIN_NET``).
    """
    s = _side(side)
    pe = expected_entry_fill(side, reference, costs)
    hold_ms = (policy.max_holding_bars or 0) * (bar_ms or 0)
    spread = (2 * costs.entry_adverse_bps) if spread_bps is None else float(spread_bps)
    stop, stop_basis = structural_stop(side, pe, level=stop_level, atr_pct=atr_pct, spread_bps=spread,
                                       policy=policy)
    try:
        floor = min_take_profit_price(side, pe, costs, policy, hold_ms, stop=stop)
    except ValueError:
        return ExitPlan(None, None, None, None, None, pe, None, TP_BELOW_MIN_NET)
    good = sorted((float(x) for x in levels if x is not None and math.isfinite(float(x)) and beyond(side, float(x), floor)),
                  key=lambda x: s * x)
    tp, basis = (good[0], "LEVEL") if good else (floor, "MIN_NET")
    if atr_pct is not None and policy.max_holding_bars is not None:
        reach = policy.reach_k * float(atr_pct) * math.sqrt(policy.max_holding_bars)
        if s * (floor - pe) / pe > reach:
            return ExitPlan(None, stop, None, stop_basis, floor, pe, None, TP_BELOW_MIN_NET)
        if s * (tp - pe) / pe > reach:      # the level is out of reach; the minimum is not
            tp, basis = floor, "MIN_NET"
    net = net_fraction_at_exit(side, pe, tp, costs, hold_ms, funding_mark=stop) * 100
    return ExitPlan(tp, stop, basis, stop_basis, floor, pe, net)


def classify_exit(reason):
    """Map an engine exit reason to TP / SL / BE_STOP / TIMEOUT / OTHER."""
    r = str(reason or "").upper()
    if r.startswith("BE_") or r == "BREAKEVEN":
        return "BE_STOP"
    if r.startswith("TP"):
        return "TP"
    if r.startswith("SL") or r == "STOP":
        return "SL"
    if r in ("EOD", "TIME", "TIMEOUT", "END_OF_DATA", "SEGMENT_END", "HORIZON", "SIGNAL_FLIP"):
        return "TIMEOUT"
    return "OTHER"


def _get(t, k, default=None):
    return t.get(k, default) if isinstance(t, dict) else getattr(t, k, default)


def trade_net_pct(t):
    """Net PnL of a trade as a percent of its entry notional."""
    notional = _get(t, "entry_notional")
    if notional is None:
        notional = _get(t, "notional")
    if notional is None:
        md = _get(t, "metadata") or {}
        notional = md.get("notional")
    if notional is None and _get(t, "entry_price") is not None and _get(t, "qty") is not None:
        notional = float(_get(t, "entry_price")) * float(_get(t, "qty"))
    if not notional:
        return None
    try:
        notional, net = float(notional), float(_get(t, "net_pnl"))
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(notional) or notional <= 0 or not math.isfinite(net):
        return None
    pct = net / notional * 100.0
    return pct if math.isfinite(pct) else None


def exit_summary(trades, policy=DEFAULT_EXIT_POLICY, skipped=None):
    """Exit-class shares, net PnL per trade and the TP invariant check."""
    rows = list(trades)
    counts = {k: 0 for k in EXIT_CLASSES}
    tp_net = []
    violations = 0
    nets = []
    for t in rows:
        c = classify_exit(_get(t, "exit_reason"))
        counts[c] += 1
        pct = trade_net_pct(t)
        if pct is not None:
            nets.append(pct)
        if c == "TP":
            tp_net.append(pct)
            if pct is None or pct < policy.min_net_profit_pct - 1e-9:
                violations += 1
    n = len(rows)
    skips = {}
    for s in skipped or ():
        r = s.get("reason") if isinstance(s, dict) else str(s)
        skips[r] = skips.get(r, 0) + 1
    return {"policy": policy.document(), "trades": n, "exits": counts,
            "invalid_net_trades": n - len(nets),
            "shares": {k: (v / n if n else None) for k, v in counts.items()},
            "net_pct_per_trade": {"mean": (math.fsum(nets) / len(nets)) if nets else None,
                                  "min": min(nets) if nets else None, "max": max(nets) if nets else None},
            "tp_min_net_pct": min((x for x in tp_net if x is not None), default=None),
            "tp_below_min_net": violations, "tp_invariant_ok": violations == 0, "skipped": skips}
