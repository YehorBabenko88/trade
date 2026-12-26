"""Which conditions at the entry go with the profitable and the losing trades of a strategy.

Input: EVERY trade of a strategy without filters (its net result after costs) and
the features known when its order was placed. ``search`` builds conditions from
the features (a quantile bin, a sign, a category), tries them one at a time, then
in pairs and triples (beam search: only the best of a level are extended), and
judges what it chose out of sample:

* walk-forward: bin edges, the search and the choice are made on the trades of
  the training span only (a trade must have ENDED an embargo before the test span
  begins: purge); the chosen conditions are evaluated on the next span;
* everything reported as a result is out of sample; the sealed last part of
  history is opened once, only for the final winners (and the base beside them);
* Benjamini-Hochberg over EVERY condition evaluated in every fold (the untested
  rest counts as p = 1), the deflated Sharpe ratio with that same number of
  trials, Hansen's SPA over the chosen ones, against zero and against the base;
* a random-filter control: random subsets of the same test trades of the same
  size give the null distribution of what a filter adds;
* stability: the share of folds in which the training span chose the condition.

A condition is "possibly positive" only when its out-of-sample net is above zero
after costs AND it passes all of the above; one that is better only in sample is
never reported as positive. The same machinery run downwards gives the conditions
under which losses concentrate (to be excluded).

``Context.at`` computes the features from minute rows BEFORE the fill row only.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from . import data, levels as lv, stats
from .engine import njit

DAY = data.DAY
NO_DATA = "нет данных"
PROXY = "прокси"
SESSIONS = ("азия", "европа", "сша", "поздняя")         # UTC 0-8, 8-13, 13-21, 21-24


# ------------------------------------------------------------------ features

def _z_last(x, n):
    """``x[i]`` against the ``n`` values before it (row ``i`` excluded); NaN with too few."""
    x = np.asarray(x, "f8")
    ok = np.isfinite(x)
    v = np.where(ok, x, 0.0)
    c, s, q = (np.cumsum(np.r_[0.0, a]) for a in (ok.astype("f8"), v, v * v))
    i = np.arange(len(x))
    a = np.maximum(i - n, 0)
    k = c[i] - c[a]
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = (s[i] - s[a]) / k
        sd = np.sqrt(np.maximum((q[i] - q[a]) / k - mean ** 2, 0))
        return np.where(ok & (k >= n / 4) & (sd > 1e-12 * np.abs(mean) + 1e-300), (x - mean) / sd, np.nan)


@njit(cache=True)
def _rank_past(x, at, step, count):
    """Share of ``x[at - step*j]``, j = 1..count, not above ``x[at]`` (NaN: fewer than a quarter)."""
    out = np.full(len(at), np.nan)
    for k in range(len(at)):
        i = at[k]
        if i < 0 or i >= len(x) or not np.isfinite(x[i]):
            continue
        below = 0
        seen = 0
        for j in range(1, count + 1):
            p = i - step * j
            if p < 0:
                break
            if np.isfinite(x[p]):
                seen += 1
                below += x[p] <= x[i]
        if seen * 4 >= count:
            out[k] = below / seen
    return out


@njit(cache=True)
def _extremes(h, l, at, n):
    """Highest high and lowest low of the ``n`` rows before each ``at`` (row ``at`` excluded)."""
    hi, lo = np.full(len(at), np.nan), np.full(len(at), np.nan)
    for k in range(len(at)):
        a, b = max(0, at[k] - n), min(at[k], len(h))
        if b - a < n // 2:
            continue
        x, y = -np.inf, np.inf
        for i in range(a, b):
            x, y = max(x, h[i]), min(y, l[i])
        hi[k], lo[k] = x, y
    return hi, lo


def _sum(p, at, k):
    """Sum of the ``k`` rows before ``at`` from a prefix sum ``p`` (length rows + 1)."""
    return p[at] - p[np.maximum(at - k, 0)]


def _prefix(x):
    return np.cumsum(np.r_[0.0, np.nan_to_num(np.asarray(x, "f8"))])


def candles(b, bar, side):
    """Closed-bar patterns of bar ``bar`` (signed to the trade: +1 with it, -1 against, 0 none)."""
    o, h, l, c = (b[k] for k in "ohlc")
    ok = (bar >= 1) & (bar < len(c))
    i = np.clip(bar, 1, max(len(c) - 1, 1))
    rng = np.maximum(h[i] - l[i], 1e-12)
    body = np.abs(c[i] - o[i])
    low_wick, high_wick = np.minimum(o[i], c[i]) - l[i], h[i] - np.maximum(o[i], c[i])
    pin = np.where((low_wick >= 2 * body) & (low_wick >= .6 * rng), 1, np.where((high_wick >= 2 * body) & (high_wick >= .6 * rng), -1, 0))
    j = i - 1
    up = (c[i] > o[i]) & (c[j] < o[j]) & (c[i] >= o[j]) & (o[i] <= c[j])
    down = (c[i] < o[i]) & (c[j] > o[j]) & (c[i] <= o[j]) & (o[i] >= c[j])
    engulf = np.where(up, 1, np.where(down, -1, 0))
    inside = ((h[i] <= h[j]) & (l[i] >= l[j])).astype("f8")
    where = (c[i] - l[i]) / rng
    out = {"pin_bar": pin * side, "engulfing": engulf * side, "inside_bar": inside,
           "close_in_bar": np.where(side > 0, where, 1 - where), "bar_body_share": body / rng}
    return {k: np.where(ok, np.asarray(v, "f8"), np.nan) for k, v in out.items()}


class Context:
    """Per-market sums from which features at any fill row are computed.

    ``m``: minutes of ``strategy_audit.data``; ``sources``: {column: "прокси" / "нет данных"}."""

    def __init__(self, m, *, levels=None, book=None, sources=None):
        self.m, self.levels, self.book = m, levels, book
        self.sources = dict(sources or {})
        buy, sell = m["buy"], m["sell"]
        self.p = {"d": _prefix(buy - sell), "bs": _prefix(buy + sell), "v": _prefix(m["v"]), "n": _prefix(m["n"]),
                  "known": _prefix(np.isfinite(buy) & np.isfinite(sell)), "nk": _prefix(np.isfinite(m["n"]))}
        r = np.r_[0.0, np.diff(np.log(m["c"]))]
        r[1:][np.diff(m["t"]) != data.MIN] = 0.0
        self.p["r2"] = _prefix(r * r)
        with np.errstate(invalid="ignore", divide="ignore"):
            i = np.arange(len(m["t"]) + 1)
            v15, n15 = _sum(self.p["v"], i, 15), _sum(self.p["n"], i, 15)
            self.volume_z = _z_last(np.log(np.where(v15 > 0, v15, np.nan)), 7 * 1440)
            self.v15 = np.where(v15 > 0, v15, np.nan)
            self.trades_z = _z_last(np.log(np.where(n15 > 0, n15, np.nan)), 7 * 1440)
            self.size_z = _z_last(np.log(np.where(n15 > 0, v15 / n15, np.nan)), 7 * 1440)
            self.speed_z = _z_last(np.log(np.where(_sum(self.p["n"], i, 5) > 0, _sum(self.p["n"], i, 5), np.nan)), 1440)
            self.rv60 = np.sqrt(_sum(self.p["r2"], i, 60))
        with np.errstate(invalid="ignore", divide="ignore"):
            self.run = lv._runs(np.nan_to_num((buy - sell) / (buy + sell)), .2)
        self.regime = stats.regimes(m)
        self.lsr_z = _z_last(m["lsr"], 30 * 1440) if np.isfinite(m["lsr"]).any() else None
        at = np.flatnonzero(np.isfinite(m["funding"]))
        self.settled = at

    def at(self, fill, side, *, bars=None, bar=None):
        """{feature: values} at fill rows ``fill`` for trades of ``side``; signed features are
        turned to the trade (+: with it). Only rows before ``fill`` are read."""
        m = self.m
        fill = np.asarray(fill, "i8")
        side = np.asarray(side, "f8")
        n = len(m["t"])
        good = (fill >= 1) & (fill <= n)
        f = np.clip(fill, 1, n)
        last = f - 1
        x = {}
        P = self.p
        with np.errstate(invalid="ignore", divide="ignore"):
            tape = _sum(P["known"], f, 15) >= 15
            for k in (1, 5, 15, 60, 240):
                d, v = _sum(P["d"], f, k), _sum(P["bs"], f, k)
                x[f"delta_{k}m" if k <= 15 else f"cvd_{k}m"] = np.where(tape & (v > 0), d / v * side, np.nan)
            for k in (15, 60):
                a = np.maximum(f - k, 0)
                x[f"move_{k}m"] = (m["c"][last] / m["o"][a] - 1) * side
            dl, mv = np.sign(x["delta_15m"]), np.sign(x["move_15m"])
            x["divergence_15m"] = np.where(np.isfinite(x["delta_15m"]), np.where((dl * mv < 0), dl, 0), np.nan)
            x["absorption"] = np.where(np.isfinite(x["delta_15m"]), ((x["delta_15m"] <= -.1) & (x["move_15m"] >= 0)).astype("f8"), np.nan)
            x["imbalance_run"] = np.where(tape, self.run[last] * side, np.nan)
            x["volume_z"] = self.volume_z[f]
            x["volume_pct_7d"] = _rank_past(self.v15, f, 15, 7 * 96)
            x["trades_z"] = self.trades_z[f]
            x["trade_size_z"] = self.size_z[f]
            speed, day = _sum(P["n"], f, 5) / 5, _sum(P["n"], f, 1440) / 1440
            x["tape_speed_x"] = np.where(_sum(P["nk"], f, 1440) >= 720, speed / day, np.nan)
            x["tape_speed_z"] = self.speed_z[f]
            if "large" in m:
                x["large_share"] = _sum(_prefix(m["large"]), f, 15) / _sum(P["v"], f, 15)
            else:
                x["large_share"] = np.full(len(f), np.nan)
            x["atr_pct_30d"] = _rank_past(self.rv60, f, 60, 720)
            oi = m["oi"]
            for k in (5, 15, 60):
                x[f"oi_change_{k}m"] = oi[last] / oi[np.maximum(last - k, 0)] - 1
            x["oi_with_move_60m"] = np.where(np.isfinite(x["oi_change_60m"]), np.sign(x["oi_change_60m"]) * np.sign(x["move_60m"]), np.nan)
            k = np.searchsorted(self.settled, last, side="right") - 1
            rate = np.where(k >= 0, m["funding"][self.settled[np.maximum(k, 0)]] if len(self.settled) else np.nan, np.nan)
            x["funding_paid"] = rate * side
            x["lsr_z_30d"] = self.lsr_z[last] * side if self.lsr_z is not None else np.full(len(f), np.nan)
            x["basis"] = m["basis"][last] * side
            px = m["c"][last]
            for name, k in (("vwap_day", None), ("vwap_24h", 1440)):
                x[name] = _vwap(m, f, k) * side
            hi, lo = _extremes(m["h"], m["l"], f, 1440)
            x["room_to_1d_extreme"] = np.where(side > 0, hi / px - 1, 1 - lo / px)
            x["from_1d_extreme"] = np.where(side > 0, px / lo - 1, 1 - px / hi)
            back = np.maximum(last - 7 * 1440, 0)
            x["ret_7d"] = np.where(last >= 7 * 1440, (px / m["c"][back] - 1) * side, np.nan)
            vol, trend = self.regime
            x["regime_vol"] = vol[last].astype("f8")
            x["regime_trend_with"] = trend[last] * side
            x["market_trend"] = trend[last].astype("f8")
            now = m["t"][last] + data.MIN
            hour = now // 3_600_000 % 24
            x["session"] = np.select([hour < 8, hour < 13, hour < 21], [0, 1, 2], 3).astype("f8")
            x["hour_utc_3h"] = (hour // 3).astype("f8")
            x["weekday"] = ((now // DAY + 3) % 7).astype("f8")
            x["side"] = side.copy()
        if self.book is not None:
            y = self.book.at(f, side)
            for k in ("imbalance", "front_left", "back_left", "eaten_front", "pulled_front", "pulled_back", "refill"):
                x[f"book_{k}"] = y[k]
            x["book_wall_front"] = np.where(np.isfinite(y["imbalance"]), y["wall_front"], np.nan)
            x["book_wall_back"] = np.where(np.isfinite(y["imbalance"]), y["wall_back"], np.nan)
            x["book_spread_bps"] = np.where(np.isfinite(y["imbalance"]), self.book.x["spread_avg"][last] / px * 1e4, np.nan)
        else:
            for k in ("imbalance", "front_left", "eaten_front", "pulled_front", "wall_front", "spread_bps"):
                x[f"book_{k}"] = np.full(len(f), np.nan)
        if self.levels is not None:
            order = np.argsort(f, kind="stable")
            for name in ("swing_1h", "period_1d"):
                if name not in self.levels.sets:
                    continue
                s = self.levels.sets[name]
                best = np.full(len(f), np.nan)
                lv._next_beyond(now[order], px[order], side[order].astype("i8"), s["price"], s["known"], s["dead"], s["span"], best)
                room = np.empty(len(f))
                room[order] = np.abs(best / px[order] - 1)
                x[f"room_to_{name}"] = room
        if bars is not None and bar is not None:
            x.update(candles(bars, np.asarray(bar, "i8"), side))
        return {k: np.where(good, np.asarray(v, "f8"), np.nan) for k, v in x.items()}


def _vwap(m, fill, minutes):
    from .catalogue import vwap_distance
    return vwap_distance(m, fill, minutes)


CATEGORICAL = {"divergence_15m", "absorption", "oi_with_move_60m", "regime_vol", "regime_trend_with", "market_trend", "session",
               "hour_utc_3h", "weekday", "side", "pin_bar", "engulfing", "inside_bar", "book_wall_front", "book_wall_back",
               "level_tf", "level_poc", "level_round", "level_first_touch"}
SIGNED = {"delta_1m", "delta_5m", "delta_15m", "cvd_60m", "cvd_240m", "move_15m", "move_60m", "imbalance_run", "funding_paid",
          "lsr_z_30d", "basis", "vwap_day", "vwap_24h", "ret_7d", "oi_change_5m", "oi_change_15m", "oi_change_60m", "book_imbalance"}
# Columns of the minutes a feature needs: its "no data" / "proxy" mark comes from them.
NEEDS = {"oi": ("oi_change_5m", "oi_change_15m", "oi_change_60m", "oi_with_move_60m"), "funding": ("funding_paid",),
         "lsr": ("lsr_z_30d",), "basis": ("basis",), "large": ("large_share",),
         "book": tuple(f"book_{k}" for k in ("imbalance", "front_left", "back_left", "eaten_front", "pulled_front", "pulled_back",
                                             "refill", "wall_front", "wall_back", "spread_bps"))}


def availability(features, sources=None):
    """{feature: "есть" / "прокси" / "нет данных"} and the share of trades that have a value."""
    sources = sources or {}
    out = {}
    for k, v in features.items():
        share = float(np.isfinite(v).mean()) if len(v) else 0.0
        mark = "есть" if share > 0 else NO_DATA
        for col, names in NEEDS.items():
            if k in names and share > 0 and sources.get(col) == PROXY:
                mark = PROXY
        out[k] = {"mark": mark, "share": round(share, 4)}
    return out


# ------------------------------------------------------------------ conditions

@dataclass
class TradeSet:
    """One row per base trade, in any order: entry / exit times (ms), net after costs (fraction)."""
    entry_ms: np.ndarray
    exit_ms: np.ndarray
    net: np.ndarray
    symbol: np.ndarray | None = None

    def __len__(self):
        return len(self.net)


@dataclass
class Config:
    holdout_from_ms: int | None = None   # sealed from here; None: the last ``holdout`` share of the time span
    holdout: float = .2
    folds: int = 4                       # test spans of the development period (expanding training)
    embargo_ms: int = 2 * DAY
    min_trades: int = 30                 # a condition needs this many trades ...
    min_days: int = 10                   # ... on this many different days, in training and out of sample
    beam: int = 12                       # combinations of a level that are extended to the next
    depth: int = 3
    max_conditions: int = 30_000         # evaluated per fold and direction, all levels
    select: int = 8                      # chosen per fold
    runs: int = 300                      # random-filter control
    q: float = .10
    stable: float = .5
    dsr: float = .95
    seed: int = 0


@dataclass
class Predicate:
    label: str                           # "feature T3", "feature >0", "feature = 1"; the same in every fold
    feature: str
    lo: float = -np.inf                  # value in (lo, hi]
    hi: float = np.inf
    eq: float | None = None

    def mask(self, v):
        with np.errstate(invalid="ignore"):
            if self.eq is not None:
                return v == self.eq
            return (v > self.lo) & (v <= self.hi)


def predicates(features, train, min_trades, categorical=CATEGORICAL):
    """Predicates whose cut points come ONLY from the rows ``train``."""
    out = []
    for name, v in features.items():
        ok = np.isfinite(v) & train
        if ok.sum() < min_trades:
            continue
        x = v[ok]
        if name in categorical:
            for c in np.unique(x):
                out.append(Predicate(f"{name} = {c + 0.0:g}", name, eq=float(c)))
            continue
        for parts, tag in ((3, "T"), (5, "Q")):
            edges = np.quantile(x, np.arange(1, parts) / parts)
            if len(np.unique(edges)) < parts - 1:
                continue
            cuts = np.r_[-np.inf, edges, np.inf]
            for k in range(parts):
                out.append(Predicate(f"{name} {tag}{k + 1}/{parts}", name, cuts[k], cuts[k + 1]))
        if name in SIGNED and (x > 0).any() and (x < 0).any():
            out += [Predicate(f"{name} >0", name, 0.0, np.inf), Predicate(f"{name} <=0", name, -np.inf, 0.0)]
    return out


def _days(day, mask):
    return len(np.unique(day[mask]))


def _score(M, y, base, cnt_least, direction=1):
    """t of the mean of ``y`` inside each column of ``M`` against ``base`` (times ``direction``);
    -inf below ``cnt_least``."""
    cnt = M.sum(0)
    s1, s2 = y @ M, (y * y) @ M
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = s1 / cnt
        sd = np.sqrt(np.maximum(s2 / cnt - mean * mean, 1e-18))
        t = direction * (mean - base) / (sd / np.sqrt(cnt))
    return np.where(cnt >= cnt_least, t, -np.inf), cnt, mean


def beam_search(P, labels, feats, y, day, cfg, direction=1):
    """Candidates of the training rows: [(key, score, count, mean)] best first, and how many were evaluated.

    ``P``: (rows, predicates) 0/1; ``direction`` -1 looks for where results are WORST."""
    base = float(y.mean())
    Pf = P.astype("f8")
    t, cnt, mean = _score(Pf, y, base, cfg.min_trades, direction)
    tested = int((cnt >= cfg.min_trades).sum())
    found = {}

    def keep(keys, scores, counts, means, masks):
        chosen = []
        for j in np.argsort(-scores, kind="stable"):
            if not np.isfinite(scores[j]) or len(chosen) >= cfg.beam:
                break
            m = masks(j)
            if _days(day, m) < cfg.min_days:
                continue
            chosen.append((keys[j], m))
            found[keys[j]] = (float(scores[j]), int(counts[j]), float(means[j]))
        return chosen

    singles = [(labels[j],) for j in range(len(labels))]
    beam = keep(singles, t, cnt, mean, lambda j: P[:, j].astype(bool))
    for _ in range(cfg.depth - 1):
        if not beam or tested >= cfg.max_conditions:
            break
        keys, sc, cn, mn, src = [], [], [], [], []
        seen = set()
        for key, m in beam:
            used = {feats[labels.index(k)] for k in key}
            w = m.astype("f8")
            tt, cc, mm = _pair(Pf, w, y, base, cfg.min_trades, direction)
            for j in np.flatnonzero(np.isfinite(tt)):
                if feats[j] in used:
                    continue
                new = tuple(sorted(key + (labels[j],)))
                if new in seen:
                    continue
                seen.add(new)
                keys.append(new), sc.append(tt[j]), cn.append(cc[j]), mn.append(mm[j]), src.append((m, j))
            tested += int(np.isfinite(tt).sum())
            if tested >= cfg.max_conditions:
                break
        if not keys:
            break
        sc = np.array(sc)
        beam = keep(keys, sc, np.array(cn), np.array(mn), lambda k: src[k][0] & P[:, src[k][1]].astype(bool))
    ranked = sorted(found.items(), key=lambda kv: -kv[1][0])
    return ranked, tested


def _pair(Pf, w, y, base, least, direction=1):
    """``_score`` of every predicate AND the mask ``w`` without building the product matrix."""
    cnt = w @ Pf
    s1, s2 = (w * y) @ Pf, (w * y * y) @ Pf
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = s1 / cnt
        sd = np.sqrt(np.maximum(s2 / cnt - mean * mean, 1e-18))
        t = direction * (mean - base) / (sd / np.sqrt(cnt))
    return np.where(cnt >= least, t, -np.inf), cnt, mean


def apply(key, preds, features):
    """Mask of the combination ``key`` with the cut points of ``preds`` (those of one training span)."""
    by = {p.label: p for p in preds}
    out = np.ones(len(next(iter(features.values()))), bool)
    for k in key:
        p = by.get(k)
        if p is None:
            return np.zeros_like(out)
        out &= p.mask(features[p.feature])
    return out


def spans(entry_ms, cfg):
    """(holdout start, [(test lo, test hi)]): the sealed last ``holdout`` share of the trades (or from
    ``holdout_from_ms``), and spans of time with equal numbers of trades before it (the first is only trained on)."""
    t = np.sort(np.asarray(entry_ms, "i8"))
    sealed = cfg.holdout_from_ms if cfg.holdout_from_ms is not None else int(t[min(int((1 - cfg.holdout) * len(t)), len(t) - 1)])
    dev = t[t < sealed]
    if not len(dev):
        return sealed, []
    edges = np.r_[np.quantile(dev, np.arange(1, cfg.folds + 1) / (cfg.folds + 1)).astype("i8"), sealed]
    return sealed, [(int(edges[k]), int(edges[k + 1])) for k in range(cfg.folds) if edges[k + 1] > edges[k]]


def training(trades, lo, embargo):
    """Rows that may train for a span beginning at ``lo``: ENDED an embargo before it (purge)."""
    return trades.exit_ms < lo - embargo


def _one_sided(day, x, sign=1):
    if len(x) < 2:
        return 1.0, float("nan")
    from .catalogue import cluster
    mean, t = cluster(day, sign * x)
    if not np.isfinite(t) or t == 0:
        return (0.5 if mean == 0 else (0.0 if mean > 0 else 1.0)), sign * mean
    return .5 * math.erfc(t / math.sqrt(2)), sign * mean


def _describe(net, day, base_mean=None):
    n = len(net)
    if not n:
        return {"trades": 0}
    pos, neg = net[net > 0].sum(), -net[net < 0].sum()
    lo, hi = stats.ratio_interval(day, net)
    out = {"trades": n, "days": int(len(np.unique(day))), "net_bps": round(float(net.mean()) * 1e4, 2),
           "net_ci": [None if not np.isfinite(lo) else round(lo * 1e4, 2), None if not np.isfinite(hi) else round(hi * 1e4, 2)],
           "win_rate": round(float((net > 0).mean()), 4), "profit_factor": round(float(pos / neg), 3) if neg > 0 else None}
    if base_mean is not None:
        out["lift_bps"] = round((float(net.mean()) - base_mean) * 1e4, 2)
    return out


def _daily(day, net, first, last):
    return np.bincount(day - first, net, last - first + 1)


def search(trades, features, cfg=None, *, categorical=CATEGORICAL, sources=None):
    """The whole record of one strategy; see the module's text. ``features``: {name: value per trade}."""
    cfg = cfg or Config()
    order = np.argsort(trades.entry_ms, kind="stable")
    tr = TradeSet(trades.entry_ms[order], trades.exit_ms[order], trades.net[order])
    X = {k: np.asarray(v, "f8")[order] for k, v in features.items()}
    day = (tr.entry_ms // DAY).astype("i8")
    sealed, folds = spans(tr.entry_ms, cfg)
    rec = {"trades": len(tr), "config": {k: v for k, v in cfg.__dict__.items()}, "features": availability(X, sources),
           "sealed_from": int(sealed), "folds": []}
    dev = tr.entry_ms < sealed
    rec["base_dev"] = _describe(tr.net[dev & training(tr, sealed, cfg.embargo_ms)], day[dev & training(tr, sealed, cfg.embargo_ms)])
    total = 0
    chosen = {1: {}, -1: {}}                         # key -> {fold: mask of its test rows}
    top = {1: [], -1: []}                            # per fold: the first choice and its test rows
    test_rows = []
    for f, (lo, hi) in enumerate(folds):
        train = training(tr, lo, cfg.embargo_ms)
        test = (tr.entry_ms >= lo) & (tr.entry_ms < hi)
        test_rows.append(test)
        fold = {"from": int(lo), "to": int(hi), "train": int(train.sum()), "test": int(test.sum())}
        rec["folds"].append(fold)
        if train.sum() < 2 * cfg.min_trades or test.sum() < cfg.min_trades // 3 + 1:
            fold["skipped"] = "мало сделок"
            continue
        preds = predicates(X, train, cfg.min_trades, categorical)
        if not preds:
            fold["skipped"] = "нет условий"
            continue
        labels, feats = [p.label for p in preds], [p.feature for p in preds]
        P = np.stack([p.mask(X[p.feature]) for p in preds], 1)
        for direction in (1, -1):
            ranked, tested = beam_search(P[train], labels, feats, tr.net[train], day[train], cfg, direction)
            total += tested
            fold[f"tested_{'up' if direction > 0 else 'down'}"] = tested
            picks = []
            for key, (score, count, mean) in ranked[:cfg.select]:
                mask = apply(key, preds, X)
                chosen[direction].setdefault(key, {})[f] = mask & test
                picks.append({"key": " & ".join(key), "train_t": round(score * direction, 2), "train_trades": count,
                              "train_net_bps": round(mean * 1e4, 2)})
            fold["chosen_up" if direction > 0 else "chosen_down"] = picks
            if ranked:
                top[direction].append((f, apply(ranked[0][0], preds, X) & test, ranked[0][0]))
    rec["conditions_tested"] = total
    used = [k for k, t in enumerate(test_rows) if "skipped" not in rec["folds"][k]]
    rec["folds_used"] = len(used)
    if not used:
        rec["verdict"] = "мало данных"
        rec["summary"] = summary(rec)
        return rec
    oos_all = np.zeros(len(tr), bool)
    for k in used:
        oos_all |= test_rows[k]
    first, last = int(day[oos_all].min()), int(day[oos_all].max())
    base_daily = _daily(day[oos_all], tr.net[oos_all], first, last)
    rec["base_oos"] = _describe(tr.net[oos_all], day[oos_all])
    rng = np.random.default_rng(cfg.seed)
    for direction in (1, -1):
        rows = []
        for key, by_fold in chosen[direction].items():
            mask = np.zeros(len(tr), bool)
            base_rows = np.zeros(len(tr), bool)
            for f, m in by_fold.items():
                mask |= m
                base_rows |= test_rows[f]
            got = _describe(tr.net[mask], day[mask], float(tr.net[base_rows].mean()))
            got.update(key=" & ".join(key), depth=len(key), stability=round(len(by_fold) / len(used), 3),
                       folds_better=round(float(np.mean([(tr.net[m].mean() - tr.net[test_rows[f]].mean()) * direction > 0
                                                          for f, m in by_fold.items() if m.any()] or [0])), 3))
            if got["trades"] >= 2:
                got["p"], _ = _one_sided(day[mask], tr.net[mask], direction)
                got["p_random"] = _random_filter(tr.net, test_rows, by_fold, direction, cfg.runs, rng)
                d = _daily(day[mask], tr.net[mask], first, last)
                got["dsr"] = round(stats.deflated_sharpe(d * direction, max(total, 1)), 4)
                got["_daily"] = d
            else:
                got.update(p=1.0, p_random=1.0, dsr=0.0)
            rows.append(got)
        q = _bh([r["p"] for r in rows], total)
        for r, v in zip(rows, q):
            r["q"] = float(v)
        series = [r["_daily"] for r in rows if "_daily" in r and r["trades"] >= cfg.min_trades]
        name = "positive" if direction > 0 else "negative"
        if series:
            S = np.array(series) * direction
            rec[f"spa_{name}_vs_zero"] = round(stats.spa(S), 4)
            rec[f"spa_{name}_vs_base"] = round(stats.spa(S - base_daily * direction), 4)
        for r in rows:
            r.pop("_daily", None)
            r["passes"] = _passes(r, cfg, direction)
        rows.sort(key=lambda r: (not r["passes"], -r["stability"], r["q"], -direction * r.get("net_bps", 0)))
        rec[name] = rows
        wf = np.zeros(len(tr), bool)
        for f, m, key in top[direction]:
            wf |= m
        rec[f"walk_forward_{name}"] = dict(_describe(tr.net[wf], day[wf], float(tr.net[oos_all].mean())),
                                           choices=[" & ".join(k) for _, _, k in top[direction]])
    winners = [r for r in rec["positive"] if r["passes"]]
    if winners:                                       # the sealed span, opened once
        rec["holdout"] = holdout(tr, X, day, sealed, cfg, categorical, [r["key"] for r in winners])
    rec["regimes"] = regimes(tr.net[dev], day[dev], {k: v[dev] for k, v in X.items()})
    rec["profile"] = profile(tr.net[dev], day[dev], {k: v[dev] for k, v in X.items()}, categorical)
    rec["verdict"] = verdict(rec)
    rec["summary"] = summary(rec)
    return rec


def _passes(r, cfg, direction):
    if r["trades"] < cfg.min_trades or r.get("days", 0) < cfg.min_days:
        return False
    if r["q"] > cfg.q or r["stability"] < cfg.stable or r["p_random"] > .05:
        return False
    if direction > 0:
        return r["net_bps"] > 0 and (r["net_ci"][0] or -1) > 0 and r["dsr"] >= cfg.dsr
    return r["lift_bps"] < 0


def _bh(p, total):
    """Benjamini-Hochberg adjusted p-values of ``p`` when ``total`` hypotheses were tested (the rest p = 1)."""
    p = np.asarray(p, "f8")
    if not len(p):
        return p
    full = np.r_[p, np.ones(max(int(total) - len(p), 0))]
    return stats.benjamini_hochberg(full)[:len(p)]


def _random_filter(net, test_rows, by_fold, direction, runs, rng):
    """Share of random subsets (per fold the same size) whose mean is as good as the condition's."""
    real, null = [], np.zeros(runs)
    total = 0
    for f, m in by_fold.items():
        k = int(m.sum())
        if not k:
            continue
        pool = net[test_rows[f]]
        real.append(net[m].sum())
        idx = np.argsort(rng.random((runs, len(pool))), axis=1)[:, :k]
        null += pool[idx].sum(1)
        total += k
    if not total:
        return 1.0
    obs = sum(real) / total
    null /= total
    return float((1 + ((null - obs) * direction >= 0).sum()) / (runs + 1))


def holdout(tr, X, day, sealed, cfg, categorical, keys):
    """The sealed span for the final ``keys``: cut points from the whole development period."""
    train = training(tr, sealed, cfg.embargo_ms)
    late = tr.entry_ms >= sealed
    preds = predicates(X, train, cfg.min_trades, categorical)
    out = {"base": _describe(tr.net[late], day[late])}
    base = float(tr.net[late].mean()) if late.any() else None
    for key in keys:
        m = apply(tuple(key.split(" & ")), preds, X) & late
        out[key] = _describe(tr.net[m], day[m], base)
    return out


def regimes(net, day, X):
    """Result by volatility, trend, session, funding and the side (development period, descriptive)."""
    out = {}
    names = {"regime_vol": {0: "низкая", 1: "средняя", 2: "высокая"}, "regime_trend_with": {-1: "против тренда", 0: "флэт", 1: "по тренду"},
             "market_trend": {-1: "рынок вниз", 0: "рынок флэт", 1: "рынок вверх"}, "session": dict(enumerate(SESSIONS)),
             "side": {-1: "шорт", 1: "лонг"}}
    for f, labels in names.items():
        if f not in X:
            continue
        out[f] = {lab: _describe(net[X[f] == k], day[X[f] == k]) for k, lab in labels.items() if (X[f] == k).sum() >= 5}
    fp = X.get("funding_paid")
    if fp is not None and np.isfinite(fp).any():
        out["funding_paid"] = {lab: _describe(net[m], day[m]) for lab, m in
                               (("сделка платит", fp > 0), ("сделка получает", fp < 0), ("ноль", fp == 0)) if m.sum() >= 5}
    return out


def profile(net, day, X, categorical):
    """Winners against losers per feature (development period): AUC of the feature for net > 0,
    the same in the first and the second half, BH over the features."""
    win = net > 0
    half = np.arange(len(net)) < len(net) // 2
    rows = []
    for k, v in X.items():
        ok = np.isfinite(v)
        if ok.sum() < 40 or win[ok].all() or not win[ok].any() or len(np.unique(v[ok])) < 2:
            continue
        auc, p = _auc(v[ok], win[ok])
        a1 = _auc(v[ok & half], win[ok & half])[0] if (ok & half).sum() >= 20 else float("nan")
        a2 = _auc(v[ok & ~half], win[ok & ~half])[0] if (ok & ~half).sum() >= 20 else float("nan")
        rows.append({"feature": k, "n": int(ok.sum()), "auc": round(auc, 4), "p": p, "auc_first_half": round(a1, 4),
                     "auc_second_half": round(a2, 4), "median_winners": _r(np.median(v[ok & win])),
                     "median_losers": _r(np.median(v[ok & ~win])),
                     "same_sign_halves": bool(np.isfinite(a1) and np.isfinite(a2) and (a1 - .5) * (a2 - .5) > 0)})
    for r, q in zip(rows, stats.benjamini_hochberg([r["p"] for r in rows]) if rows else []):
        r["q"] = float(q)
    rows.sort(key=lambda r: (r["q"], -abs(r["auc"] - .5)))
    return rows


def _r(x):
    return None if not np.isfinite(x) else float(f"{x:.4g}")


def _auc(v, y):
    """AUC (Mann-Whitney) of ``v`` for ``y`` and its two-sided normal p-value (ties averaged)."""
    _, inv, cnt = np.unique(v, return_inverse=True, return_counts=True)
    ranks = (np.cumsum(np.r_[0, cnt[:-1]]) + (cnt + 1) / 2)[inv]
    n1, n0 = int(y.sum()), int((~y).sum())
    u = ranks[y].sum() - n1 * (n1 + 1) / 2
    se = math.sqrt(n1 * n0 * (n1 + n0 + 1) / 12)
    z = (u - n1 * n0 / 2) / se if se > 0 else 0.0
    return float(u / (n1 * n0)), math.erfc(abs(z) / math.sqrt(2))


def closed_bar(bars, fill):
    """Index of the last bar of ``bars`` that closed before the fill row (-1: none)."""
    return np.searchsorted(bars["i1"], fill, side="right") - 1


def verdict(rec):
    pos = [r for r in rec.get("positive", []) if r["passes"]]
    if pos:
        return "возможно прибыльная комбинация"
    base = rec.get("base_oos") or {}
    if base.get("trades", 0) < 30:
        return "мало данных"
    return "прибыльной комбинации не найдено"


def best_candidate(rec):
    """The passing positive combination, else the most stable (then best) one with the minimum support."""
    pos = [r for r in rec.get("positive", []) if r.get("passes")]
    if pos:
        return pos[0]
    least = (rec.get("config") or {}).get("min_trades", 30)
    cand = [r for r in rec.get("positive", []) if r.get("trades", 0) >= least]
    return max(cand, key=lambda r: (r["stability"], r.get("net_bps", -1e9))) if cand else None


def summary(rec):
    """3-5 lines in Russian."""
    out = []
    b = rec.get("base_oos") or rec.get("base_dev") or {}
    out.append(f"База вне выборки: {b.get('trades', 0)} сделок, net {b.get('net_bps')} бп {b.get('net_ci')}, "
               f"winrate {b.get('win_rate')}, PF {b.get('profit_factor')}; проверено условий: {rec.get('conditions_tested', 0)}.")
    pos = [r for r in rec.get("positive", []) if r["passes"]]
    if pos:
        r = pos[0]
        h = (rec.get("holdout") or {}).get(r["key"], {})
        out.append(f"Возможно прибыльно: {r['key']} — вне выборки {r['trades']} сделок, net {r['net_bps']} бп {r['net_ci']}, "
                   f"q={r['q']:.3g}, стабильность {r['stability']}, DSR {r['dsr']}; закрытый период: {h.get('trades', 0)} сделок, net {h.get('net_bps')} бп.")
    else:
        r = best_candidate(rec)
        if r:
            out.append(f"Прибыльной комбинации не найдено; лучшая — {r['key']}: вне выборки {r['trades']} сделок, net {r['net_bps']} бп "
                       f"{r['net_ci']}, lift {r.get('lift_bps')} бп, q={r['q']:.3g}, стабильность {r['stability']} — поправку не проходит.")
        else:
            out.append("Прибыльной комбинации не найдено: вне выборки нет комбинаций с достаточной поддержкой.")
    neg = [r for r in rec.get("negative", []) if r["passes"]]
    if neg:
        out.append("Исключать: " + "; ".join(f"{r['key']} (net {r['net_bps']} бп, lift {r['lift_bps']}, стаб. {r['stability']})" for r in neg[:3]) + ".")
    else:
        out.append("Устойчивых условий концентрации убытков (после поправки) не найдено.")
    reg = rec.get("regimes", {}).get("regime_vol", {})
    if reg:
        out.append("Режим волатильности (dev): " + ", ".join(f"{k} {v.get('net_bps')} бп/{v.get('trades')}" for k, v in reg.items()) + ".")
    return out
