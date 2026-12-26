"""Entry guards: does a strategy really enter where its own conditions say it does?

A *contract* is a list of named preconditions a strategy claims for every entry
(a level was there and known before the signal, the bar closed beyond it, the
volume was up, the fill came after the signal, the take-profit nets 1 %...).
``verify`` recomputes every precondition from the market data alone -- minute
bars, trade-derived buy/sell volume, open interest and funding, and, where
present, the minute rows of the order book archive -- and never from the
strategy's own code. Each trade gets one status per precondition:

* ``PASS``: the data shows the condition held;
* ``FAIL``: the data shows it did not;
* ``UNKNOWN_NO_DATA``: the data needed is missing (no book rows, an incomplete
  bar, no buy/sell split, no take-profit recorded...). An unknown is never a
  pass: it is counted on its own and a contract whose conditions are mostly
  unknown is "not enough data to verify".

A condition marked ``policy`` is a rule of the project (the take-profit nets at
least 1 % after costs) rather than something the strategy itself claims; it is
reported next to the claims with its own verdict.

Nothing here trades or grants any trading authority. Only numpy is needed.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

import numpy as np

MIN = 60_000
DAY = 86_400_000
FUNDING_MS = 8 * 3_600_000
WEEK = 7 * DAY
MONDAY = 4 * DAY                       # 1970-01-05 00:00 UTC was a Monday

PASS, FAIL, UNKNOWN = "PASS", "FAIL", "UNKNOWN_NO_DATA"
MATCH, VIOLATIONS, INSUFFICIENT = "MATCH", "VIOLATIONS", "INSUFFICIENT_DATA"
VERDICT_RU = {MATCH: "входы соответствуют условиям", VIOLATIONS: "найдены нарушения",
              INSUFFICIENT: "недостаточно данных для проверки"}
MIN_KNOWN_SHARE = .5                    # a condition decided for fewer trades than this proves nothing
EXAMPLES = 5


# ---------------------------------------------------------------- contracts

@dataclass(frozen=True)
class Condition:
    check: str                          # a key of CHECKS
    params: dict = field(default_factory=dict)
    source: str = ""                    # file:line of the strategy code that claims it
    claim: str = ""                     # what the strategy says, in words
    policy: bool = False                # a project rule, not the strategy's own claim
    name: str = ""                      # shown name; defaults to ``check``

    @property
    def label(self):
        return self.name or self.check


@dataclass(frozen=True)
class Contract:
    strategy: str
    description: str
    conditions: tuple
    sources: tuple = ()
    data: str = "minutes"               # what the contract needs: minutes, book, journal
    notes: str = ""

    def document(self):
        return {"strategy": self.strategy, "description": self.description, "data": self.data, "notes": self.notes,
                "sources": list(self.sources),
                "conditions": [{"name": c.label, "check": c.check, "params": c.params, "source": c.source,
                                "claim": c.claim, "policy": c.policy} for c in self.conditions]}


# ---------------------------------------------------------------- inputs

@dataclass
class Entries:
    """One row per entry. Times in ms UTC; NaN = not recorded.

    ``signal_ms``: when the signal became known (the close of its bar);
    ``entry_ms``: open time of the minute the order filled in; ``level``: the
    level the strategy says it used; ``extra``: more columns by name
    (``group`` for one position per group, ``level_start``, ``level_type``,
    ``period_minutes``, ``zone_low``, ``zone_high``, ``zone_known_ms``...)."""
    side: np.ndarray
    entry_ms: np.ndarray
    signal_ms: np.ndarray | None = None
    entry_price: np.ndarray | None = None
    stop: np.ndarray | None = None
    take_profit: np.ndarray | None = None
    hold_minutes: np.ndarray | None = None
    exit_ms: np.ndarray | None = None
    level: np.ndarray | None = None
    level_known_ms: np.ndarray | None = None
    extra: dict = field(default_factory=dict)

    def __post_init__(self):
        n = len(self.side)
        self.side = np.asarray(self.side, "i8")
        self.entry_ms = np.asarray(self.entry_ms, "f8")
        for name in ("signal_ms", "entry_price", "stop", "take_profit", "hold_minutes", "exit_ms", "level", "level_known_ms"):
            v = getattr(self, name)
            setattr(self, name, np.full(n, np.nan) if v is None else np.broadcast_to(np.asarray(v, "f8"), (n,)).copy())
        self.extra = {k: np.asarray(v) for k, v in self.extra.items()}
        if any(len(v) != n for v in (self.entry_ms, *self.extra.values())):
            raise ValueError("columns of different length")

    def __len__(self):
        return len(self.side)

    def get(self, name, k):
        v = self.extra.get(name)
        return None if v is None else v[k]


def _search(times, ms, side="left"):
    """``np.searchsorted`` for one time. A float looked up in integer times makes numpy copy the whole array to
    float first: 3.5 million minutes for every trade checked."""
    if times.dtype.kind == "i":
        ms = math.ceil(ms) if side == "left" else math.floor(ms)
    return int(np.searchsorted(times, ms, side=side))


class Market:
    """Minute rows (``t o h l c v buy sell`` and optionally ``n poc oi funding``) and
    optional order book minute rows (``strategy_audit.books`` / ``book_minutes``)."""

    def __init__(self, minutes, book=None):
        self.m = {k: np.asarray(v) for k, v in minutes.items()}
        self.t = self.m["t"].astype("i8")
        if len(self.t) and not (np.diff(self.t) > 0).all():
            raise ValueError("minutes are not in order")
        n = len(self.t)
        for k in ("v", "buy", "sell", "oi", "funding"):
            if k not in self.m:
                self.m[k] = np.full(n, np.nan)
        if not np.isfinite(self.m["v"]).any():
            self.m["v"] = np.nan_to_num(self.m["buy"]) + np.nan_to_num(self.m["sell"])
        self.book = None
        if book is not None and len(book.get("t", ())):
            bt = (np.asarray(book["t"], "f8") // MIN * MIN).astype("i8")
            order = np.argsort(bt, kind="stable")
            self.book = {k: np.asarray(v, "f8")[order] for k, v in book.items()}
            self.book["t"] = bt[order]
        self._bars, self._cache = {}, {}

    # minutes ---------------------------------------------------------
    def minute(self, ms):
        """Row of the minute that opens at ``ms`` (-1: not stored)."""
        if not np.isfinite(ms):
            return -1
        i = int(np.searchsorted(self.t, int(ms)))
        return i if i < len(self.t) and self.t[i] == int(ms) else -1

    def first_minute_from(self, ms):
        i = int(np.searchsorted(self.t, int(ms)))
        return i if i < len(self.t) else -1

    # bars ------------------------------------------------------------
    def bars(self, tf):
        """Bars of ``tf`` minutes aligned to UTC with every minute stored; ``close`` is
        the time the bar is known (its open + tf)."""
        if tf not in self._bars:
            step = tf * MIN
            g = self.t // step
            start = np.flatnonzero(np.r_[True, g[1:] != g[:-1]]) if len(g) else np.zeros(0, "i8")
            end = np.r_[start[1:], len(g)].astype("i8")
            full = end - start == tf
            start, end = start[full], end[full]
            b = {"t": g[start] * step, "o": self.m["o"][start], "c": self.m["c"][end - 1], "first": start, "end": end}
            for k, op in (("h", np.max), ("l", np.min)):
                b[k] = np.array([op(self.m[k][a:z]) for a, z in zip(start, end)]) if len(start) else np.zeros(0)
            for k in ("v", "buy", "sell"):
                x = self.m[k]
                b[k] = np.array([x[a:z].sum() for a, z in zip(start, end)]) if len(start) else np.zeros(0)
            b["close"] = b["t"] + step
            prev = np.r_[b["o"][:1], b["c"][:-1]]
            tr = np.maximum(b["h"] - b["l"], np.maximum(np.abs(b["h"] - prev), np.abs(b["l"] - prev)))
            csum = np.cumsum(np.r_[0.0, tr])
            atr = np.full(len(tr), np.nan)
            if len(tr) >= 20:
                atr[19:] = (csum[20:] - csum[:-20]) / 20
            b["atr"] = atr
            self._bars[tf] = b
        return self._bars[tf]

    def bar_closing_at(self, tf, ms):
        b = self.bars(tf)
        if not np.isfinite(ms):
            return b, -1
        i = int(np.searchsorted(b["close"], int(ms)))
        return b, (i if i < len(b["close"]) and b["close"][i] == int(ms) else -1)

    def pivots(self, tf):
        """Confirmed swing extremes, two bars on each side: (price, known, index, kind +1 high / -1 low)."""
        key = ("pivots", tf)
        if key not in self._cache:
            b = self.bars(tf)
            h, l = b["h"], b["l"]
            i = np.arange(2, len(h) - 2)
            top = (h[i] > h[i - 1]) & (h[i] > h[i - 2]) & (h[i] > h[i + 1]) & (h[i] > h[i + 2])
            low = (l[i] < l[i - 1]) & (l[i] < l[i - 2]) & (l[i] < l[i + 1]) & (l[i] < l[i + 2])
            out = {}
            for kind, mask, x in ((1, top, h), (-1, low, l)):
                p = i[mask]
                out[kind] = (x[p], b["close"][p + 2], p)
            self._cache[key] = out
        return self._cache[key]

    def period_extremes(self, minutes):
        """High and low of every complete period of ``minutes`` (weeks start on Monday): (start, end, high, low)."""
        key = ("period", minutes)
        if key not in self._cache:
            step = minutes * MIN
            shift = MONDAY if minutes == 10080 else 0
            g = (self.t - shift) // step
            start = np.flatnonzero(np.r_[True, g[1:] != g[:-1]]) if len(g) else np.zeros(0, "i8")
            end = np.r_[start[1:], len(g)].astype("i8")
            full = end - start == minutes
            start, end = start[full], end[full]
            hi = np.array([self.m["h"][a:z].max() for a, z in zip(start, end)]) if len(start) else np.zeros(0)
            lo = np.array([self.m["l"][a:z].min() for a, z in zip(start, end)]) if len(start) else np.zeros(0)
            self._cache[key] = (g[start] * step + shift, g[start] * step + shift + step, hi, lo)
        return self._cache[key]

    def day_poc(self, day_start, bin_pct, proxy_tf=None):
        """Volume-profile POC of the UTC day starting at ``day_start`` from its minutes: each
        minute's volume spread evenly over [low, high] in bins of ``bin_pct`` of the day's open.
        None when the day is not complete or has no volume.

        ``proxy_tf``: the POC *proxy* instead -- the typical price (h + l + c) / 3 of the day's
        complete ``proxy_tf`` bars that carries the most volume (ties: the lower price)."""
        key = ("poc", int(day_start), bin_pct, proxy_tf)
        if proxy_tf and key not in self._cache:
            b = self.bars(proxy_tf)
            a, z = np.searchsorted(b["t"], [day_start, day_start + DAY])
            out = None
            if z > a:
                typical = (b["h"][a:z] + b["l"][a:z] + b["c"][a:z]) / 3
                prices, inv = np.unique(typical, return_inverse=True)
                vol = np.bincount(inv, np.nan_to_num(b["v"][a:z]))
                if vol.sum() > 0:
                    out = float(prices[int(np.argmax(vol))])
            self._cache[key] = out
        if key not in self._cache:
            a, z = np.searchsorted(self.t, [day_start, day_start + DAY])
            out = None
            if z - a == 1440:
                lo, hi, v = self.m["l"][a:z], self.m["h"][a:z], np.nan_to_num(self.m["v"][a:z])
                width = self.m["o"][a] * bin_pct
                base = lo.min()
                nb = int((hi.max() - base) // width) + 1
                prof = np.zeros(nb)
                first = ((lo - base) // width).astype("i8")
                last = ((hi - base) // width).astype("i8")
                for x, y, w in zip(first, last, v):
                    prof[x:y + 1] += w / (y - x + 1)
                if prof.sum() > 0:
                    out = base + (int(prof.argmax()) + .5) * width
            self._cache[key] = out
        return self._cache[key]

    def book_row(self, ms, max_age=2 * MIN):
        """Last book row whose minute ended at or before ``ms`` (None: none or too old)."""
        if self.book is None or not np.isfinite(ms):
            return None
        i = int(np.searchsorted(self.book["t"], int(ms) - MIN, side="right")) - 1
        if i < 0 or ms - (self.book["t"][i] + MIN) > max_age:
            return None
        return {k: float(v[i]) for k, v in self.book.items()}


# ---------------------------------------------------------------- checks

def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M") if np.isfinite(ms) else None


def _r(x, k=8):
    return None if x is None or not np.isfinite(x) else float(round(float(x), k))


def _signal_bar(mk, e, k, p):
    """The bar of the signal: closed exactly at ``signal_ms`` (-1 if not stored complete)."""
    return mk.bar_closing_at(p.get("tf", 1), e.signal_ms[k])


def _ref(e, k, p, mk=None):
    which = p.get("ref", "level")
    if which == "level":
        return e.level[k]
    if which == "stop":
        return e.stop[k]
    if which == "entry":
        if np.isfinite(e.entry_price[k]):
            return e.entry_price[k]
        i = mk.minute(e.entry_ms[k]) if mk is not None else -1
        return mk.m["o"][i] if i >= 0 else np.nan
    raise ValueError(f"ref {which}")


def check_signal_known_before_fill(mk, e, k, p):
    """The signal is known (its bar closed) no later than the fill, the fill is the next stored minute
    after it (``next``), and a recorded entry price is that minute's open, not the signal's price
    (``max_slip_bps`` of adverse slippage allowed; ``fill="limit"``: the minute traded the price)."""
    s, t = e.signal_ms[k], e.entry_ms[k]
    if not np.isfinite(s) or not np.isfinite(t):
        return UNKNOWN, {"signal": _iso(s), "fill": _iso(t)}, "signal time and fill time recorded"
    obs = {"signal": _iso(s), "fill": _iso(t)}
    if t < s:
        return FAIL, obs, "fill at or after the signal"
    i = mk.minute(t)
    if i < 0:
        return UNKNOWN, obs, "fill minute stored"
    if "max_delay_minutes" in p:
        obs["delay_minutes"] = _r((t - s) / MIN, 1)
        if t - s > p["max_delay_minutes"] * MIN:
            return FAIL, obs, f"fill within {p['max_delay_minutes']} min of the signal"
    if p.get("next", True):
        j = mk.first_minute_from(s)
        if j != i:
            obs["first_minute_after_signal"] = _iso(mk.t[j]) if j >= 0 else None
            return FAIL, obs, "fill in the first minute after the signal"
    px = e.entry_price[k]
    if np.isfinite(px):
        o, side = mk.m["o"][i], e.side[k]
        obs.update(entry_price=_r(px), minute_open=_r(o))
        if p.get("fill", "next_open") == "limit":
            slack = 1e-9 + p.get("max_slip_bps", 0.0) / 1e4
            if not mk.m["l"][i] * (1 - slack) <= px <= mk.m["h"][i] * (1 + slack):
                return FAIL, obs, "limit price inside the fill minute's range"
        else:
            slip = (px / o - 1) * side * 1e4
            obs["slip_bps"] = _r(slip, 3)
            if not -1e-6 <= slip <= p.get("max_slip_bps", 10.0) + 1e-6:
                return FAIL, obs, "entry price = open of the fill minute (+ adverse slippage)"
    return PASS, obs, "known before the fill, filled at the next minute"


def check_tp_net_ge_1pct(mk, e, k, p):
    """Net at the take-profit >= ``min_net`` of the entry notional after the taker entry fee and
    slippage, the maker exit fee and the funding expected over the holding time."""
    side, tp = e.side[k], e.take_profit[k]
    px = e.entry_price[k]
    if not np.isfinite(px):
        i = mk.minute(e.entry_ms[k])
        px = mk.m["o"][i] if i >= 0 else np.nan
    if not np.isfinite(px):
        return UNKNOWN, {}, "entry price known"
    if not np.isfinite(tp):
        return FAIL, {"take_profit": None}, "a take-profit that nets >= 1 %"
    taker, maker = p.get("taker", .00055), p.get("maker", .0002)
    slip = p.get("slip_bps", 2.0) / 1e4
    hold = e.hold_minutes[k] if np.isfinite(e.hold_minutes[k]) else p.get("hold_minutes", 1440)
    phi = p.get("funding_bps_per_8h", 1.0) / 1e4 * (int(hold * MIN) // FUNDING_MS + 1)
    x = tp / px
    net = (x - 1) * side - taker - slip - maker * x - phi * (x if side > 0 else 1.0)
    least = p.get("min_net", .01)
    obs = {"entry": _r(px), "take_profit": _r(tp), "net_at_tp_bps": _r(net * 1e4, 2)}
    return (PASS if net >= least - p.get("tolerance", 1e-5) else FAIL), obs, f"net at TP >= {least * 1e4:.0f} bp"


def check_sl_beyond_structure(mk, e, k, p):
    """The stop lies beyond the structure: ``structure="bar_extreme"`` the signal bar's low (long) /
    high (short), ``"level"`` the trade's level, ``"poc"`` the previous day's POC, ``"wall"`` the wall
    behind the trade in the last book row before the signal."""
    side, stop = e.side[k], e.stop[k]
    if not np.isfinite(stop):
        return UNKNOWN, {"stop": None}, "stop recorded"
    what = p.get("structure", "level")
    if what == "bar_extreme":
        b, i = _signal_bar(mk, e, k, p)
        if i < 0:
            return UNKNOWN, {"stop": _r(stop)}, "signal bar stored"
        ref = b["l"][i] if side > 0 else b["h"][i]
    elif what == "poc":
        ref = mk.day_poc((e.signal_ms[k] // DAY - 1) * DAY, p.get("bin_pct", .001),
                         p.get("tf") if p.get("definition") == "proxy" else None) if np.isfinite(e.signal_ms[k]) else None
        ref = np.nan if ref is None else ref
    elif what == "wall":
        ref = _wall_price(mk.book_row(e.signal_ms[k]), "bid" if side > 0 else "ask")
    else:
        ref = e.level[k]
    if not np.isfinite(ref):
        return UNKNOWN, {"stop": _r(stop)}, f"{what} known"
    obs = {"stop": _r(stop), "structure": _r(ref)}
    return (PASS if (ref - stop) * side > 0 else FAIL), obs, f"stop beyond the {what}"


def _entry_exact(e):
    """Entry times to the millisecond where recorded (``entry_ms`` names the minute row)."""
    return e.extra.get("entry_exact", e.entry_ms)


def check_no_overlap(mk, e, k, p):
    """One position at a time (per ``group``): the entry comes after the previous exit."""
    prev = e.extra.get("_prev_exit")
    entry = _entry_exact(e)[k]
    if prev is None or not np.isfinite(entry):
        return UNKNOWN, {}, "exit times recorded"
    x = prev[k]
    if x == -np.inf:
        return PASS, {"previous_exit": None}, "no open position"
    if not np.isfinite(x):
        return UNKNOWN, {}, "previous exit recorded"
    obs = {"previous_exit": _iso(x), "entry": _iso(entry)}
    return (PASS if entry >= x else FAIL), obs, "entry after the previous exit"


def _unbroken(b, a, z, L, kind):
    """No close beyond ``L`` (above a high / below a low) in bars [a, z)."""
    if z <= a:
        return True
    seg = b["c"][a:z]
    return not ((seg > L).any() if kind > 0 else (seg < L).any())


def check_level_present(mk, e, k, p):
    """A level of ``kind`` was known no later than the signal and lies within ``within_pct`` (or
    ``within_atr`` of the signal bar's ATR) of the reference price (``ref``: level / entry / stop).

    kind ``swing``: a confirmed swing extreme of ``tf`` bars (``which``: high, low, any);
    ``period``: the high / low of a completed period of ``tf`` minutes; ``claimed_period``: the
    trade's own level equals the high (``level_type`` HIGH) or low of the period that began at its
    ``level_start`` (``period_minutes``), and that period ended before the signal."""
    s = e.signal_ms[k] if np.isfinite(e.signal_ms[k]) else e.entry_ms[k]
    ref = _ref(e, k, p, mk)
    if not np.isfinite(s) or not np.isfinite(ref):
        return UNKNOWN, {"reference": _r(ref)}, "signal time and reference price"
    kind, tf = p.get("kind", "swing"), p.get("tf", 60)
    tol = p.get("within_pct", .001) * ref
    if "within_atr" in p:
        b, i = mk.bar_closing_at(p.get("atr_tf", tf), s)
        if i < 0 or not np.isfinite(b["atr"][i]):
            return UNKNOWN, {"reference": _r(ref)}, "ATR at the signal"
        tol = p["within_atr"] * b["atr"][i]
    if kind == "claimed_period":
        start, typ = e.get("level_start", k), e.get("level_type", k)
        minutes = e.get("period_minutes", k)
        if start is None or typ is None or minutes is None or not np.isfinite(float(start)) or not float(minutes) > 0:
            return UNKNOWN, {"level": _r(ref)}, "level start, type and period recorded"
        a, z = _search(mk.t, float(start)), _search(mk.t, float(start) + float(minutes) * MIN)
        if z - a != int(minutes):
            return UNKNOWN, {"level": _r(ref), "period_start": _iso(float(start))}, "the level's period stored complete"
        x = mk.m["h"][a:z].max() if str(typ).upper() == "HIGH" else mk.m["l"][a:z].min()
        end = float(start) + float(minutes) * MIN
        obs = {"level": _r(ref), "period_extreme": _r(x), "period_end": _iso(end), "signal": _iso(s)}
        if abs(x - ref) > max(tol, 1e-9 * ref):
            return FAIL, obs, f"the {typ} of the period equals the level"
        return (PASS if end <= s else FAIL), obs, "the period ended before the signal"
    if kind == "period":
        start, end, hi, lo = mk.period_extremes(tf)
        z = _search(end, s, "right")
        a = max(0, z - p.get("max_age", 300))
        which = p.get("which", "any")
        cand = []
        if which in ("any", "high"):
            cand.append((hi[a:z], end[a:z]))
        if which in ("any", "low"):
            cand.append((lo[a:z], end[a:z]))
    else:
        piv = mk.pivots(tf)
        cand = []
        for kk, name in ((1, "high"), (-1, "low")):
            if p.get("which", "any") not in ("any", name):
                continue
            price, known, _ = piv[kk]
            z = _search(known, s, "right")
            a = max(0, z - p.get("max_age", 300))
            cand.append((price[a:z], known[a:z]))
    best, when = np.nan, np.nan
    for price, known in cand:
        if len(price):
            j = int(np.argmin(np.abs(price - ref)))
            if not abs(price[j] - ref) >= abs(best - ref):
                best, when = price[j], known[j]
    obs = {"reference": _r(ref), "nearest_level": _r(best), "level_known": _iso(when), "signal": _iso(s)}
    if not np.isfinite(best):
        history = (s - mk.t[0]) / (tf * MIN) if len(mk.t) else 0
        enough = history >= p.get("min_history_bars", 50)
        return (FAIL if enough else UNKNOWN), obs, f"a {kind} level of {tf}m known before the signal"
    obs["distance_pct"] = _r(abs(best / ref - 1) * 100, 4)
    ok = abs(best - ref) <= max(tol, 1e-9 * ref)
    return (PASS if ok else FAIL), obs, f"a {kind} level of {tf}m within tolerance, known before the signal"


def _bar_or_unknown(mk, e, k, p):
    b, i = _signal_bar(mk, e, k, p)
    return b, i


def _swings_before(mk, tf, i, kind, lookback):
    """Pivots of ``kind`` confirmed before bar ``i`` opened: (price, confirmation bar index)."""
    price, known, idx = mk.pivots(tf)[kind]
    b = mk.bars(tf)
    z = int(np.searchsorted(known, b["t"][i], side="right"))
    a = max(0, z - lookback)
    return price[a:z], idx[a:z] + 2


def check_sweep_then_reclaim(mk, e, k, p):
    """The signal bar pierced a level against the trade and closed back: long -- low below the level,
    close at or above it. ``level_source="swing"``: any confirmed swing of ``tf`` not closed through
    since it was confirmed; ``"trade"``: the trade's level, pierced within the last ``window`` bars."""
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 0:
        return UNKNOWN, {"signal": _iso(e.signal_ms[k])}, "signal bar stored complete"
    side = e.side[k]
    lo, hi, c = b["l"][i], b["h"][i], b["c"][i]
    obs = {"bar_low": _r(lo), "bar_high": _r(hi), "close": _r(c)}
    if p.get("level_source", "swing") == "trade":
        L = e.level[k]
        if not np.isfinite(L):
            return UNKNOWN, obs, "trade level recorded"
        w = p.get("window", 1)
        a = max(0, i - w + 1)
        pierced = (b["l"][a:i + 1] < L).any() if side > 0 else (b["h"][a:i + 1] > L).any()
        back = c >= L if side > 0 else c <= L
        obs["level"] = _r(L)
        return (PASS if pierced and back else FAIL), obs, f"pierced the level within {w} bars, closed back"
    kind = -1 if side > 0 else 1
    price, conf = _swings_before(mk, p.get("tf", 60), i, kind, p.get("lookback", 200))
    for L, j in zip(price[::-1], conf[::-1]):
        if not _unbroken(b, j + 1, i, L, kind):
            continue
        if (lo < L <= c) if side > 0 else (c <= L < hi):
            obs["swept_level"] = _r(L)
            return PASS, obs, "swept a confirmed swing and closed back"
    obs["open_swings_checked"] = int(len(price))
    return FAIL, obs, "swept a confirmed swing and closed back"


def _broken_swings(mk, tf, i, side, wait, lookback):
    """Swings (against the trade's side: highs for a long) first closed through within ``wait`` bars before
    bar ``i``: list of (level, break bar)."""
    b = mk.bars(tf)
    kind = 1 if side > 0 else -1
    price, conf = _swings_before(mk, tf, i, kind, lookback)
    out = []
    step = tf * MIN
    for L, j in zip(price, conf):
        seg = b["c"][j + 1:i]
        beyond = np.flatnonzero(seg > L) if side > 0 else np.flatnonzero(seg < L)
        if len(beyond):
            q = j + 1 + int(beyond[0])
            if b["t"][i] - b["t"][q] <= wait * step:
                out.append((L, q))
    return out


def check_breakout_close_beyond(mk, e, k, p):
    """A bar closed beyond the level first, within ``wait`` bars before the signal bar (``at_signal``:
    the signal bar itself is that first close and the bar before closed on the other side).
    ``level_source="swing"``: a confirmed swing of ``tf``; ``"trade"``: the trade's level."""
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 0:
        return UNKNOWN, {"signal": _iso(e.signal_ms[k])}, "signal bar stored complete"
    side = e.side[k]
    if p.get("at_signal"):
        L = e.level[k]
        if not np.isfinite(L) or i == 0:
            return UNKNOWN, {}, "trade level and the bar before"
        now, before = (b["c"][i] - L) * side > 0, (b["c"][i - 1] - L) * side <= 0
        obs = {"level": _r(L), "close": _r(b["c"][i]), "previous_close": _r(b["c"][i - 1])}
        if b["t"][i] - b["t"][i - 1] != p.get("tf", 60) * MIN:
            return UNKNOWN, obs, "the bar before stored"
        return (PASS if now and before else FAIL), obs, "the signal bar is the first close beyond the level"
    wait = p.get("wait", 20)
    if p.get("level_source", "swing") == "trade":
        L = e.level[k]
        if not np.isfinite(L):
            return UNKNOWN, {}, "trade level recorded"
        a = max(0, i - wait)
        seg = b["c"][a:i]
        ok = (seg > L).any() if side > 0 else (seg < L).any()
        return (PASS if ok else FAIL), {"level": _r(L)}, f"a close beyond the level within {wait} bars before"
    got = _broken_swings(mk, p.get("tf", 60), i, side, wait, p.get("lookback", 200))
    obs = {"broken_swings": [_r(L) for L, _ in got][:5]}
    return (PASS if got else FAIL), obs, f"a confirmed swing closed through within {wait} bars before"


def check_retest_touch(mk, e, k, p):
    """The signal bar came back to the broken level and closed beyond it: long -- low <= L * (1 + tol)
    (or within ``tol_atr`` ATR) and close > L. The level is a swing closed through within ``wait`` bars
    before (``level_source="swing"``) or the trade's level."""
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 0:
        return UNKNOWN, {"signal": _iso(e.signal_ms[k])}, "signal bar stored complete"
    side = e.side[k]
    lo, hi, c = b["l"][i], b["h"][i], b["c"][i]
    if p.get("level_source", "swing") == "trade":
        levels = [e.level[k]] if np.isfinite(e.level[k]) else []
        if not levels:
            return UNKNOWN, {}, "trade level recorded"
    else:
        levels = [L for L, _ in _broken_swings(mk, p.get("tf", 60), i, side, p.get("wait", 20), p.get("lookback", 200))]
    obs = {"bar_low": _r(lo), "bar_high": _r(hi), "close": _r(c)}
    for L in levels:
        tol = p["tol_atr"] * b["atr"][i] if "tol_atr" in p else p.get("tol", .0015) * L
        if not np.isfinite(tol):
            continue
        if side > 0:
            ok = lo <= L + tol and c > L
        else:
            ok = hi >= L - tol and c < L
        if ok:
            obs["level"] = _r(L)
            return PASS, obs, "touched the broken level and closed beyond it"
    obs["levels_checked"] = [_r(L) for L in levels][:5]
    return FAIL, obs, "touched the broken level and closed beyond it"


def check_touch_without_pierce(mk, e, k, p):
    """Bounce: the signal bar came within ``near_atr`` ATR of the trade's level without trading through it."""
    b, i = _bar_or_unknown(mk, e, k, p)
    L = e.level[k]
    if i < 0 or not np.isfinite(L) or not np.isfinite(b["atr"][i]):
        return UNKNOWN, {}, "signal bar, its ATR and the trade level"
    side = e.side[k]
    ext = b["l"][i] if side > 0 else b["h"][i]       # long bounces off a level below
    gap = (ext - L) * side                            # >= 0: not pierced
    obs = {"level": _r(L), "extreme": _r(ext), "gap_atr": _r(gap / b["atr"][i], 4)}
    ok = 0 <= gap <= p.get("near_atr", .1) * b["atr"][i]
    return (PASS if ok else FAIL), obs, f"within {p.get('near_atr', .1)} ATR of the level, not through it"


def _mean_prev(x, i, n):
    seg = x[max(0, i - n):i]
    return seg.mean() if len(seg) == n and np.isfinite(seg).all() else np.nan


def check_volume_spike(mk, e, k, p):
    """Signal bar volume >= ``least`` x the mean of the ``n`` bars before it (``mode="minutes"``:
    the last ``window`` minutes before the fill against the day's average, as levels.Tape)."""
    if p.get("mode") == "minutes":
        i = mk.minute(e.entry_ms[k])
        w = p.get("window", 15)
        if i < 1440:
            return UNKNOWN, {}, "a day of minutes before the fill"
        v = mk.m["v"]
        x = v[i - w:i].sum() * (1440 / w) / v[i - 1440:i].sum()
        if not np.isfinite(x):
            return UNKNOWN, {}, "volume of the minutes before the fill"
        return (PASS if x >= p["least"] else FAIL), {"volume_x": _r(x, 3)}, f"{w}m volume >= {p['least']}x the day's pace"
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 0:
        return UNKNOWN, {}, "signal bar stored complete"
    base = _mean_prev(b["v"], i, p.get("n", 19))
    if not base > 0 or not np.isfinite(b["v"][i]):
        return UNKNOWN, {"volume": _r(b["v"][i])}, "volume of the bars before"
    x = b["v"][i] / base
    return (PASS if x >= p.get("least", 1.2) else FAIL), {"volume_x": _r(x, 3)}, f"volume >= {p.get('least', 1.2)}x"


def check_delta_sign(mk, e, k, p):
    """Taker delta (buy - sell) of the signal bar has the trade's sign (``mode="minutes"``: the delta of
    the last ``window`` minutes before the fill / their volume >= ``least``)."""
    if p.get("mode") == "minutes":
        i = mk.minute(e.entry_ms[k])
        w = p.get("window", 15)
        if i < w:
            return UNKNOWN, {}, "minutes before the fill"
        buy, sell = mk.m["buy"][i - w:i], mk.m["sell"][i - w:i]
        if not (np.isfinite(buy).all() and np.isfinite(sell).all()) or not (buy + sell).sum() > 0:
            return UNKNOWN, {}, "buy/sell split of the minutes before the fill"
        x = (buy - sell).sum() / (buy + sell).sum() * e.side[k]
        least = p.get("least", .1)
        return (PASS if x >= least else FAIL), {"delta_share": _r(x, 4)}, f"{w}m delta with the trade >= {least}"
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 0:
        return UNKNOWN, {}, "signal bar stored complete"
    a, z = b["first"][i], b["end"][i]
    buy, sell = mk.m["buy"][a:z], mk.m["sell"][a:z]
    if not (np.isfinite(buy).all() and np.isfinite(sell).all()):
        return UNKNOWN, {}, "buy/sell split of the signal bar"
    d = float((buy - sell).sum())
    return (PASS if d * e.side[k] > 0 else FAIL), {"delta": _r(d, 6)}, "delta with the trade"


def check_volatility_rank(mk, e, k, p):
    """ATR(20) of the signal bar ranks at or above ``least`` among the up to ``look`` values before it."""
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 0 or not np.isfinite(b["atr"][i]):
        return UNKNOWN, {}, "signal bar and 20 bars before it"
    atr = b["atr"] / b["c"]
    first = int(np.argmax(np.isfinite(atr)))
    a = max(first, i - p.get("look", 252))
    seg = atr[a:i]
    rank = .5 if not len(seg) else float((seg <= atr[i]).mean())
    return (PASS if rank >= p.get("least", .6) else FAIL), {"atr_rank": _r(rank, 4)}, f"ATR rank >= {p.get('least', .6)}"


def check_body_atr(mk, e, k, p):
    """The signal bar's body is at least ``least`` ATR and points the trade's way."""
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 0 or not np.isfinite(b["atr"][i]):
        return UNKNOWN, {}, "signal bar and its ATR"
    body = b["c"][i] - b["o"][i]
    x = body / b["atr"][i]
    obs = {"body_atr": _r(x, 4)}
    return (PASS if x * e.side[k] >= p.get("least", .5) else FAIL), obs, f"body >= {p.get('least', .5)} ATR with the trade"


def check_poc_reclaimed(mk, e, k, p):
    """The signal bar's close crossed the previous complete UTC day's POC in the trade's direction:
    long -- previous close below POC + tol, close at or above POC - tol, and the close rose.
    ``definition="profile"`` (default): the binned volume profile of the day's minutes;
    ``"proxy"``: the volume-heaviest typical price of the day's ``tf`` bars, crossed exactly."""
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 1:
        return UNKNOWN, {}, "signal bar and the bar before"
    s = e.signal_ms[k]
    proxy = p.get("definition") == "proxy"
    day = (s // DAY - 1) * DAY
    poc = mk.day_poc(day, p.get("bin_pct", .001), p.get("tf") if proxy else None)
    if poc is None:
        a, z = np.searchsorted(mk.t, [day, day + DAY])
        if z == a:                       # nothing of that day exists: no POC of it could be known
            return FAIL, {"previous_day": _iso(day), "stored_minutes": 0}, "the previous day's POC known at the signal"
        return UNKNOWN, {"previous_day": _iso(day), "stored_minutes": int(z - a)}, "the previous day complete"
    tol = (0.0 if proxy else p.get("tol_pct", .001)) * poc
    prev, c, side = b["c"][i - 1], b["c"][i], e.side[k]
    obs = {"poc": _r(poc), "previous_close": _r(prev), "close": _r(c)}
    if side > 0:
        ok = prev < poc + tol and c >= poc - tol and c > prev
    else:
        ok = prev > poc - tol and c <= poc + tol and c < prev
    return (PASS if ok else FAIL), obs, "close crossed the previous day's POC with the trade"


def check_wall_present(mk, e, k, p):
    """A resting wall on the trade's ``which`` side ("back": bids for a long) in the last book row before
    the signal: at least ``min_usd``, at least ``min_left`` of its largest size left, its price within
    ``within_pct`` of the reference (``ref``)."""
    s = e.signal_ms[k] if np.isfinite(e.signal_ms[k]) else e.entry_ms[k]
    row = mk.book_row(s)
    if row is None:
        return UNKNOWN, {}, "order book rows at the signal"
    long = e.side[k] > 0
    back = p.get("which", "back") == "back"
    side = "bid" if long == back else "ask"
    usd, bps, mid = row.get(f"wall_{side}_usd"), row.get(f"wall_{side}_bps"), row.get("mid")
    if row.get("resolved") != 1.0 or mid is None or not np.isfinite(mid):
        return UNKNOWN, {}, "a resolved book row"
    if usd is None or not np.isfinite(usd) or bps is None or not np.isfinite(bps):
        return FAIL, {"wall": None}, f"a {side} wall"
    price = mid * (1 - bps / 1e4 if side == "bid" else 1 + bps / 1e4)
    left = row.get(f"wall_{side}_left")
    obs = {"wall_price": _r(price), "wall_usd": _r(usd, 0), "left": _r(left, 3)}
    ok = usd >= p.get("min_usd", 0.0) and (left is None or not np.isfinite(left) or left >= p.get("min_left", 0.0))
    if "within_pct" in p:
        ref = _ref(e, k, p, mk)
        if not np.isfinite(ref):
            return UNKNOWN, obs, "reference price"
        obs["distance_pct"] = _r(abs(price / ref - 1) * 100, 4)
        ok = ok and abs(price / ref - 1) <= p["within_pct"]
    return (PASS if ok else FAIL), obs, f"a {side} wall near the level"


def _wall_price(row, side):
    if row is None or row.get("resolved") != 1.0:
        return np.nan
    return row["mid"] * (1 + (-1 if side == "bid" else 1) * row.get(f"wall_{side}_bps", np.nan) / 1e4)


def check_book_imbalance(mk, e, k, p):
    """Resting notional within ``band`` bps of mid leans to the trade in the last book row before the signal."""
    row = mk.book_row(e.signal_ms[k])
    band = p.get("band", 20)
    b, a = (np.nan, np.nan) if row is None else (row.get(f"bid_{band}", np.nan), row.get(f"ask_{band}", np.nan))
    if not b + a > 0:
        return UNKNOWN, {}, "order book rows at the signal"
    x = (b - a) / (b + a)
    return (PASS if x * e.side[k] > 0 else FAIL), {"imbalance": _r(x, 4)}, f"the book within {band} bps leans to the trade"


def check_band_change(mk, e, k, p):
    """Notional within ``band`` bps on the trade's ``which`` side ("back": bids for a long) in the last book row
    of the signal bar / of the ``tf`` bar before it: at most ``most``, at least ``least``."""
    s, band = e.signal_ms[k], p.get("band", 20)
    side = "bid" if (e.side[k] > 0) == (p.get("which", "back") == "back") else "ask"
    then, now = mk.book_row(s - p["tf"] * MIN), mk.book_row(s)
    x, y = (np.nan if r is None else r.get(f"{side}_{band}", np.nan) for r in (then, now))
    if not x > 0 or not np.isfinite(y):
        return UNKNOWN, {}, "order book rows of the signal bar and of the bar before it"
    return (PASS if p.get("least", 0.0) <= y / x <= p.get("most", np.inf) else FAIL), {"left": _r(y / x, 4)}, \
        f"{side} notional within {band} bps against the bar before: {p.get('least', 0)}..{p.get('most', 'any')}"


def check_absorbed_delta(mk, e, k, p):
    """The signal bar's taker delta is against the trade, at least ``least`` times the mean |delta| of the last
    ``window`` bars, and its body is at most ``still`` ATR(``atr``)."""
    b, i = _bar_or_unknown(mk, e, k, p)
    w, n = p.get("window", 20), p.get("atr", 14)
    if i < max(w - 1, n):
        return UNKNOWN, {}, "signal bar and the bars before it"
    d = (b["buy"] - b["sell"])[i - w + 1:i + 1]
    j = np.arange(i - n + 1, i + 1)
    true_range = np.maximum(b["h"][j], b["c"][j - 1]) - np.minimum(b["l"][j], b["c"][j - 1])
    if not np.isfinite(d).all() or not np.abs(d).mean() > 0:
        return UNKNOWN, {}, "buy/sell split of the bars"
    x, body = -d[-1] * e.side[k] / np.abs(d).mean(), abs(b["c"][i] - b["o"][i]) / true_range.mean()
    return (PASS if x >= p.get("least", 2.0) and body <= p.get("still", .3) else FAIL), \
        {"delta_x": _r(x, 4), "body_atr": _r(body, 4)}, f"delta against the trade >= {p.get('least', 2.0)}x, body <= {p.get('still', .3)} ATR"


def _wall_fate(mk, e, k, p):
    s = e.signal_ms[k] if np.isfinite(e.signal_ms[k]) else e.entry_ms[k]
    row = mk.book_row(s)
    if row is None or row.get("resolved") != 1.0:
        return None, None, {}
    long = e.side[k] > 0
    side = p.get("book_side") or ("ask" if long else "bid")
    pp, left = row.get(f"wall_{side}_prev_price"), row.get(f"wall_{side}_prev_left")
    if pp is None or left is None or not np.isfinite(pp) or not np.isfinite(left):
        return 0, side, {"previous_wall": None}
    lost = left <= 1 - p.get("drop", .5)
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 0:
        return None, side, {}
    reached = b["l"][i] <= pp if side == "bid" else b["h"][i] >= pp
    obs = {"previous_wall": _r(pp), "left": _r(left, 3), "reached": bool(reached)}
    return (1 if lost and reached else -1 if lost else 0), side, obs


def check_wall_eaten(mk, e, k, p):
    """The wall in the trade's way (asks for a long) lost >= ``drop`` of its size and price reached it."""
    fate, side, obs = _wall_fate(mk, e, k, p)
    if fate is None:
        return UNKNOWN, obs, "order book rows at the signal"
    return (PASS if fate == 1 else FAIL), obs, f"the {side} wall was eaten"


def check_wall_pulled(mk, e, k, p):
    """The wall that carried the move lost >= ``drop`` of its size without price reaching it
    (``book_side`` names it; default the side behind a fade: bids for a short)."""
    q = dict(p)
    q.setdefault("book_side", "bid" if e.side[k] < 0 else "ask")
    fate, side, obs = _wall_fate(mk, e, k, q)
    if fate is None:
        return UNKNOWN, obs, "order book rows at the signal"
    return (PASS if fate == -1 else FAIL), obs, f"the {side} wall was pulled"


def check_derivative(mk, e, k, p):
    """``field`` ``op`` ``value`` at the signal: ``funding`` the last settled rate, ``oi_change`` the
    relative change of open interest over ``window`` minutes, ``basis`` the last premium."""
    s = e.signal_ms[k] if np.isfinite(e.signal_ms[k]) else e.entry_ms[k]
    j = _search(mk.t, s) - 1
    name = p["field"]
    if j < 0:
        return UNKNOWN, {}, f"{name} at the signal"
    if name == "funding":
        f = mk.m["funding"][:j + 1]
        ok = np.flatnonzero(np.isfinite(f))
        x = f[ok[-1]] if len(ok) else np.nan
    elif name == "oi_change":
        w = p.get("window", 60)
        oi = mk.m["oi"]
        x = oi[j] / oi[j - w] - 1 if j >= w and mk.t[j] - mk.t[j - w] == w * MIN else np.nan
    else:
        x = mk.m.get(name, np.full(len(mk.t), np.nan))[j]
    if not np.isfinite(x):
        return UNKNOWN, {name: None}, f"{name} at the signal"
    x = x * (e.side[k] if p.get("signed") else 1)
    ops = {">": x > p["value"], ">=": x >= p["value"], "<": x < p["value"], "<=": x <= p["value"]}
    return (PASS if ops[p["op"]] else FAIL), {name: _r(x, 8)}, f"{name} {p['op']} {p['value']}"


def _robust_z(x, i, window, warm):
    seg = x[:i]
    seg = seg[np.isfinite(seg)][-window:]
    if len(seg) < warm or not np.isfinite(x[i]):
        return np.nan
    c = np.median(seg)
    mad = np.median(np.abs(seg - c))
    scale = max(1.4826 * mad or 1.2533 * np.mean(np.abs(seg - c)), 1e-12)
    return (x[i] - c) / scale


def check_robust_z(mk, e, k, p):
    """The signal bar's ``field`` (``delta_ratio`` = delta / volume, or ``volume``) has a robust z of at
    least ``z`` against the last ``window`` bars (median and MAD) and the direction of the trade
    (delta's sign). ``agents`` > 1: that many of the fields are excited at this or the previous bar."""
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 0:
        return UNKNOWN, {}, "signal bar stored complete"
    with np.errstate(invalid="ignore", divide="ignore"):
        delta = b["buy"] - b["sell"]
        vol = b["buy"] + b["sell"]
        series = {"delta_ratio": delta / np.maximum(np.abs(vol), 1e-12), "volume": vol}
    if not np.isfinite(delta[i]):
        return UNKNOWN, {}, "buy/sell split of the signal bar"
    w, warm, z0 = p.get("window", 600), p.get("warm", 30), p.get("z", 3.0)
    fields = p.get("fields", (p.get("field", "delta_ratio"),))
    obs, excited, signed = {}, 0, 0.0
    for f in fields:
        x = series[f]
        for j in (i, i - 1) if p.get("agents", 1) > 1 else (i,):
            if j < 0:
                continue
            z = _robust_z(x, j, w, warm)
            if j == i:
                obs[f"z_{f}"] = _r(z, 3)
            if np.isfinite(z) and abs(z) >= z0:
                excited += 1
                signed += np.sign(delta[j]) * abs(z)
                break
    if all(obs.get(f"z_{f}") is None for f in fields):
        return UNKNOWN, obs, "the warm-up of the window"
    ok = excited >= p.get("agents", 1) and np.sign(signed) == e.side[k]
    return (PASS if ok else FAIL), obs, f"|z| >= {z0} on {p.get('agents', 1)} of {list(fields)} with the trade's sign"


def check_field_rule(mk, e, k, p):
    """A ``rule_replay`` ``when`` tree evaluated again on the signal minute from the minutes alone.
    Fields that cannot be computed from minutes (the book) are UNKNOWN."""
    rule = p["when"]
    i = mk.minute(e.signal_ms[k] - MIN) if np.isfinite(e.signal_ms[k]) else -1
    if i < 0:
        return UNKNOWN, {}, "signal minute stored"
    ctx = _rule_context(mk, i, p, e, k)
    result = _match(rule, ctx)
    obs = {f: _r(ctx.get(f), 6) if isinstance(ctx.get(f), float) else ctx.get(f) for f in _fields(rule)}
    if result is None:
        return UNKNOWN, obs, "every field of the rule computable"
    return (PASS if result else FAIL), obs, "the rule's when holds on the signal minute"


OPS = {">": lambda a, b: a > b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b,
       "==": lambda a, b: a == b, "!=": lambda a, b: a != b}


def _fields(rule):
    if isinstance(rule, dict):
        return sorted({f for r in next(iter(rule.values())) for f in _fields(r)})
    out = {rule[0]}
    if isinstance(rule[2], str):
        out.add(rule[2])
    return sorted(out)


def _match(rule, ctx):
    """True / False / None (a field unknown; an ``any`` with one true part is true)."""
    if isinstance(rule, dict):
        key, parts = next(iter(rule.items()))
        got = [_match(r, ctx) for r in parts]
        if key == "all":
            return False if False in got else (None if None in got else True)
        return True if True in got else (None if None in got else False)
    left, op, right = rule
    a = ctx.get(left)
    b = ctx.get(right) if isinstance(right, str) else right
    if a is None or b is None:
        return None
    return bool(OPS[op](a, b))


def _rule_context(mk, i, p, e, k):
    """Values at the close of minute ``i`` known from minutes: OHLCV, deltas, trade count, POC,
    completed-week levels, the day range of yesterday and a fixed level of the rule."""
    m = mk.m
    f = lambda name: (float(m[name][i]) if name in m and np.isfinite(m[name][i]) else None)  # noqa: E731
    ctx = {"open": f("o"), "high": f("h"), "low": f("l"), "close": f("c"), "volume": f("v"),
           "trade_count": f("n"), "poc": f("poc")}
    t = int(mk.t[i])
    d = (m["buy"] - m["sell"])
    ctx["delta_1m"] = float(d[i]) if np.isfinite(d[i]) else None

    def delta5(end_minute):              # 5-minute sum ending with the minute that closes at a 5m mark
        z = _search(mk.t, end_minute) if end_minute >= 0 else -1
        if z < 4 or z >= len(mk.t) or mk.t[z] != end_minute or mk.t[z] - mk.t[z - 4] != 4 * MIN:
            return None
        seg = d[z - 4:z + 1]
        return float(seg.sum()) if np.isfinite(seg).all() else None
    last5 = (t + MIN) // (5 * MIN) * (5 * MIN) - MIN          # the minute that closed the last 5m mark
    ctx["delta_5m"] = delta5(last5)
    ctx["delta_5m_prev"] = delta5(last5 - 5 * MIN)
    c = ctx["close"]
    week = (t - MONDAY) // WEEK
    start, end, hi, lo = mk.period_extremes(10080)
    done = end <= week * WEEK + MONDAY
    levels = np.r_[hi[done], lo[done]]
    if len(levels) and c is not None:
        L = float(levels[np.argmin(np.abs(levels - c))])
        ctx["weekly_distance_pct"] = 100 * abs(c - L) / L
        prev = float(m["c"][i - 1]) if i > 0 and mk.t[i - 1] == t - MIN else None
        ctx["weekly_approach"] = None if prev is None else int(abs(c - L) < abs(prev - L))
    level = p.get("level")
    if level and c is not None and t + MIN >= level["available_ms"]:
        L = level["price"]
        ctx["level_distance_pct"] = 100 * abs(c - L) / L
        prev = float(m["c"][i - 1]) if i > 0 and mk.t[i - 1] == t - MIN else None
        if prev is not None and t >= level["available_ms"]:
            ctx.update(level_approach=int(abs(c - L) < abs(prev - L)), level_cross_up=int(prev <= L < c),
                       level_cross_down=int(prev >= L > c))
    tech = p.get("technical")
    if tech:                              # averages of closed bars, known at the close of their last minute only
        b, j = mk.bar_closing_at(tech["minutes"], t + MIN)
        n = tech["slow"] + 1
        if j >= n - 1 and b["t"][j] - b["t"][j - n + 1] == (n - 1) * tech["minutes"] * MIN:
            closes = b["c"][j - n + 1:j + 1]
            now, before = ((x[-tech["fast"]:].mean() - x[-tech["slow"]:].mean()) for x in (closes[1:], closes[:-1]))
            ctx.update(sma_fast=float(closes[-tech["fast"]:].mean()), sma_slow=float(closes[1:].mean()),
                       sma_cross_up=int(before <= 0 < now), sma_cross_down=int(before >= 0 > now))
    day = t // DAY - 1                    # the last complete UTC day
    a, z = np.searchsorted(mk.t, [day * DAY, (day + 1) * DAY])
    if z - a == 1440:
        ctx["day_range_pct"] = 100 * (m["h"][a:z].max() - m["l"][a:z].min()) / m["o"][a]
    return {k2: v for k2, v in ctx.items() if v is not None}


def check_zone_retest(mk, e, k, p):
    """Smart Money first retest: the signal bar (``tf``) opened after the zone was known, touched
    [``zone_low``, ``zone_high``], closed beyond the zone's middle with the trade and was a bar of the
    trade's colour."""
    lo, hi, known = (e.get(n, k) for n in ("zone_low", "zone_high", "zone_known_ms"))
    if lo is None or hi is None or known is None or not np.isfinite(float(lo)) or not np.isfinite(float(hi)):
        return UNKNOWN, {}, "zone recorded"
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 0:
        return UNKNOWN, {}, "signal bar stored complete"
    lo, hi, known, side = float(lo), float(hi), float(known), e.side[k]
    obs = {"zone": [_r(lo), _r(hi)], "zone_known": _iso(known), "bar_open": _iso(b["t"][i]), "close": _r(b["c"][i])}
    if not b["t"][i] >= known:
        return FAIL, obs, "zone known before the signal bar opened"
    touched = b["l"][i] <= hi and b["h"][i] >= lo
    beyond = side * (b["c"][i] - (lo + hi) / 2) > 0 and side * (b["c"][i] - b["o"][i]) > 0
    return (PASS if touched and beyond else FAIL), obs, "touched the zone, closed beyond its middle with the trade"


def check_poc_level_untouched(mk, e, k, p):
    """``poc_reversion``: the take-profit is the POC of the minute that opened at ``level_start``
    (the minute rows' ``poc``), that minute ended before the entry, it is younger than ``life_minutes``,
    and no later minute -- nor the jump from a close to the next open -- traded through it before the entry."""
    start = e.get("level_start", k)
    L = e.take_profit[k]
    if start is None or not np.isfinite(float(start)) or not np.isfinite(L):
        return UNKNOWN, {}, "level start and take-profit recorded"
    start = float(start)
    a = mk.minute(start)
    z = mk.minute(e.entry_ms[k])
    if a < 0 or z < 0 or "poc" not in mk.m:
        return UNKNOWN, {"level_start": _iso(start)}, "the level's minute and the entry minute stored"
    obs = {"level": _r(L), "level_start": _iso(start), "minute_poc": _r(mk.m["poc"][a])}
    if not np.isfinite(mk.m["poc"][a]):
        return UNKNOWN, obs, "trade-derived POC of the level's minute"
    if abs(mk.m["poc"][a] - L) > 1e-9 * L:
        return FAIL, obs, "the take-profit is that minute's POC"
    if not start + MIN <= e.entry_ms[k] or e.entry_ms[k] - start >= p.get("life_minutes", 7 * 1440) * MIN:
        return FAIL, obs, "the level's minute ended before the entry and is not too old"
    seg = slice(a + 1, z)
    lo, hi = mk.m["l"][seg], mk.m["h"][seg]
    if z - a - 1 != (mk.t[z] - mk.t[a]) // MIN - 1:
        return UNKNOWN, obs, "every minute between the level and the entry stored"
    through = ((lo <= L) & (hi >= L)).any()
    closes, opens = mk.m["c"][a:z], mk.m["o"][a + 1:z + 1]
    jumped = ((np.minimum(closes, opens) <= L) & (np.maximum(closes, opens) >= L)).any()
    obs.update(traded_through=bool(through), gapped_through=bool(jumped))
    return (FAIL if through or jumped else PASS), obs, "nobody traded at the level since it formed"


def check_limit_away(mk, e, k, p):
    """A limit entry at least ``min_pct`` beyond the previous minute's close against the trade (a long buys
    below it)."""
    i = mk.minute(e.entry_ms[k])
    px = e.entry_price[k]
    if i < 1 or mk.t[i - 1] != mk.t[i] - MIN or not np.isfinite(px):
        return UNKNOWN, {}, "the previous minute and the entry price"
    prev = mk.m["c"][i - 1]
    x = (prev - px) / prev * e.side[k]
    return (PASS if x >= p.get("min_pct", .002) - 1e-12 else FAIL), {"previous_close": _r(prev), "away_pct": _r(100 * x, 4)}, \
        f"limit >= {100 * p.get('min_pct', .002):.2f} % beyond the previous close"


def check_contiguous_before(mk, e, k, p):
    """The signal bar and the ``bars`` bars of ``tf`` before it follow each other without a hole in the
    data: a decision across a hole compares prices hours or months apart."""
    b, i = _bar_or_unknown(mk, e, k, p)
    if i < 0:
        return UNKNOWN, {}, "signal bar stored complete"
    n = p.get("bars", 20)
    step = p.get("tf", 1) * MIN
    a = max(0, i - n)
    gaps = np.flatnonzero(np.diff(b["t"][a:i + 1]) != step)
    if i - a < n and not len(gaps):
        return UNKNOWN, {"bars_before": int(i - a)}, f"{n} bars before the signal"
    if len(gaps):
        j = a + int(gaps[-1])
        return FAIL, {"hole_after": _iso(b["close"][j]), "hole_until": _iso(b["t"][j + 1]),
                      "hours": _r((b["t"][j + 1] - b["close"][j]) / 3_600_000, 1)}, f"{n} contiguous bars before the signal"
    return PASS, {}, f"{n} contiguous bars before the signal"


CHECKS = {
    "signal_known_before_fill": check_signal_known_before_fill,
    "tp_net_ge_1pct": check_tp_net_ge_1pct,
    "sl_beyond_structure": check_sl_beyond_structure,
    "no_overlap": check_no_overlap,
    "level_present": check_level_present,
    "sweep_then_reclaim": check_sweep_then_reclaim,
    "breakout_close_beyond": check_breakout_close_beyond,
    "retest_touch": check_retest_touch,
    "touch_without_pierce": check_touch_without_pierce,
    "volume_spike": check_volume_spike,
    "delta_sign": check_delta_sign,
    "volatility_rank": check_volatility_rank,
    "body_atr": check_body_atr,
    "poc_reclaimed": check_poc_reclaimed,
    "wall_present": check_wall_present,
    "wall_eaten": check_wall_eaten,
    "wall_pulled": check_wall_pulled,
    "book_imbalance": check_book_imbalance,
    "band_change": check_band_change,
    "absorbed_delta": check_absorbed_delta,
    "derivative": check_derivative,
    "robust_z": check_robust_z,
    "field_rule": check_field_rule,
    "zone_retest": check_zone_retest,
    "poc_level_untouched": check_poc_level_untouched,
    "limit_away": check_limit_away,
    "contiguous_before": check_contiguous_before,
}


# ---------------------------------------------------------------- verification

def _previous_exits(e):
    """Exit of the previous entry of the same group (-inf: none before; NaN: unknown)."""
    n = len(e)
    out = np.full(n, -np.inf)
    group = e.extra.get("group", np.zeros(n, "i8"))
    last = {}
    for k in np.argsort(_entry_exact(e), kind="stable"):
        g = group[k].item() if hasattr(group[k], "item") else group[k]
        if g in last:
            out[k] = last[g]
        last[g] = e.exit_ms[k]
    return out


def verify(entries, market, contract, *, examples=EXAMPLES, keep_rows=True):
    """Status of every condition of ``contract`` for every entry, and the summary.

    A condition with ``approximate`` in its parameters is looked at on coarser data than the strategy
    used (minutes instead of seconds): not seeing it there proves nothing, so FAIL becomes UNKNOWN.
    ``keep_rows=False``: only the summary (millions of journal trades).

    Returns {"rows": [{condition: status}...], "observed": [...], "summary": {...}}; the rows are in the
    order of ``entries``."""
    entries.extra["_prev_exit"] = _previous_exits(entries)
    try:
        rows, observed = [], []
        stats = {c.label: {"pass": 0, "fail": 0, "unknown": 0, "examples": [], "unknown_examples": []}
                 for c in contract.conditions}
        for k in range(len(entries)):
            row, obs = {}, {}
            for c in contract.conditions:
                status, seen, expected = CHECKS[c.check](market, entries, k, c.params)
                if status == FAIL and c.params.get("approximate"):
                    status = UNKNOWN
                row[c.label] = status
                obs[c.label] = seen
                st = stats[c.label]
                st[{"PASS": "pass", "FAIL": "fail"}.get(status, "unknown")] += 1
                bucket = "examples" if status == FAIL else "unknown_examples" if status == UNKNOWN else None
                if bucket and len(st[bucket]) < examples:
                    st[bucket].append({"entry": _iso(entries.entry_ms[k]), "signal": _iso(entries.signal_ms[k]),
                                       "side": "LONG" if entries.side[k] > 0 else "SHORT",
                                       "price": _r(entries.entry_price[k]) if np.isfinite(entries.entry_price[k]) else None,
                                       "expected": expected, "observed": seen})
            if keep_rows:
                rows.append(row)
                observed.append(obs)
    finally:
        entries.extra.pop("_prev_exit", None)
    return {"rows": rows, "observed": observed, "summary": summarize(contract, stats, len(entries))}


def summarize(contract, stats, n):
    table = []
    for c in contract.conditions:
        st = stats[c.label]
        known = st["pass"] + st["fail"]
        table.append({"condition": c.label, "check": c.check, "policy": c.policy, "source": c.source, "claim": c.claim,
                      "entries": n, "pass": st["pass"], "fail": st["fail"], "unknown": st["unknown"],
                      "violation_share": round(st["fail"] / known, 4) if known else None,
                      "violation_share_of_all": round(st["fail"] / n, 4) if n else None,
                      "unknown_share": round(st["unknown"] / n, 4) if n else None,
                      "examples": st["examples"], "unknown_examples": st["unknown_examples"]})
    claims = [r for r in table if not r["policy"]]
    policy = [r for r in table if r["policy"]]
    out = {"strategy": contract.strategy, "entries": n, "conditions": table,
           "verdict": verdict(claims, n), "policy_verdict": verdict(policy, n) if policy else None}
    out["verdict_ru"] = VERDICT_RU[out["verdict"]]
    if policy:
        out["policy_verdict_ru"] = VERDICT_RU[out["policy_verdict"]]
    return out


def verdict(rows, n):
    """VIOLATIONS when any condition failed for any entry; MATCH when none failed and every condition
    was decided for at least MIN_KNOWN_SHARE of the entries; otherwise INSUFFICIENT_DATA."""
    if not n or not rows:
        return INSUFFICIENT
    if any(r["fail"] for r in rows):
        return VIOLATIONS
    if all((r["pass"] + r["fail"]) >= MIN_KNOWN_SHARE * n for r in rows):
        return MATCH
    return INSUFFICIENT


def report_markdown(summaries):
    """Short Markdown of several summaries: one table row per strategy and condition."""
    lines = ["| Стратегия | Условие | Вход. | PASS | FAIL | НЕТ ДАННЫХ | Доля нарушений | Вердикт |",
             "|---|---|---:|---:|---:|---:|---:|---|"]
    for s in summaries:
        for r in s["conditions"]:
            share = "—" if r["violation_share"] is None else f"{100 * r['violation_share']:.1f} %"
            v = s["policy_verdict_ru"] if r["policy"] else s["verdict_ru"]
            lines.append(f"| {s['strategy']} | {r['condition']}{' (политика)' if r['policy'] else ''} | {r['entries']} | "
                         f"{r['pass']} | {r['fail']} | {r['unknown']} | {share} | {v} |")
    return "\n".join(lines)

