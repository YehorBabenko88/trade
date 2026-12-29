"""Neural networks on levels, candles, tape and book, taught again and again on the past only.

    python -m strategy_audit.run_neural features <directory>            (neural-inputs.npz)
    python -m strategy_audit.run_neural learn <directory> [model ...]   (neural-<model>.npz with forecasts, .pt weights)
    python -m strategy_audit.run_neural assess <directory>              (audit-neural.json, neural-trades.npz)

Needs PyTorch (CPU). Two questions are learned:

A. WHERE DOES THE PRICE GO, asked every 30 minutes for 1 h, 4 h and 24 h ahead, in units of the usual move:
   ``LINEAR`` ridge regression on the table of indicators (the yardstick every network has to beat);
   ``MLP``    a network on that table: tape, order book, clusters, candle patterns, OI, funding, basis, volatility,
              hour, distances to the nearest untouched levels and POCs on both sides;
   ``CNN``    a network that sees the last 96 five-minute and 96 one-hour bars: returns, ranges, volume, delta, trade
              size, book imbalance, depth, eaten orders, open interest;
   ``MIX``    both inputs together;
   ``SELF``   MIX that is never started anew: every quarter it goes on learning from the last year and a replay of older
              times (self-learning), where MIX is taught from the beginning on all of the past every half year;
   ``POLICY`` MIX that is not taught forecasts but its own profit: a position in [-1, 1] every 4 hours, rewarded with
              the return less the costs of each change, over the volatility of that (direct reinforcement);
   ``SHUFFLED`` MIX taught on returns in the wrong order: whatever it earns is chance or a leak.
B. WHICH LEVEL SIGNALS ARE WORTH IT (``META``, ``METASELF``): of the situations of ``run_situations`` (levels of 4 h and
   more, about a million signals) the net result of a trade with stop 1 % / target 2 % / one day, and of one without a
   stop, target 1.15 %, at most 7 days.

Each model is the mean of ``SEEDS`` networks. A test period of half a year is forecast by networks that saw only
results finished two days before it; the last half year before that is held back to stop the training. Trades: market
order at the next open when the forecast exceeds a threshold (0, 5, 10, 20, 40 bp after costs), one position at a
time, closed after the horizon; the threshold of each half year is chosen on the forecasts already lived through.
2026 is sealed. Written before any result was looked at.
"""
from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path

import numpy as np

from . import books, data, engine, evaluate, levels as lv, run_clusters as rc, run_situations as rs, run_untouched as ut, stats
from .run_new import past_ranks
from .seconds import pace

STRATEGY = ("neural_walk", "1.0")
EVERY, HORIZONS = 30, (60, 240, 1440)
LENGTH, SCALES = 96, (5, 60)
CHANNELS = ("move", "range", "volume", "delta", "trade_size", "imbalance", "depth", "eaten", "oi", "has_book")
FIRST = "2021-07-01"
SEEDS, THREADS = 3, 2
EDGES = (0.0, .0005, .001, .002, .004)
PRICE_MODELS = ("LINEAR", "MLP", "CNN", "MIX", "SELF", "POLICY", "SHUFFLED")
META_MODELS = ("META", "METASELF")
META_SOURCES = tuple(s for s in rs.SOURCES if s not in ("LVL_1H", "POC_1H"))
META_EXITS = {"SL": (.02, .01, DAY := 1440), "FREE": (.0115, 0.0, 7 * DAY)}
ROUND_TRIP = 2 * (engine.COSTS.taker + engine.COSTS.slip_bps / 1e4)
NEAREST = ("LVL_4H", "LVL_1D", "LVL_1W", "POC_4H", "POC_1D")
NOT_USED = ("age_h", "density", "volume_of_target_x", "distance")


# ------------------------------------------------------------------ inputs

def day_volatility(m):
    """Volatility of the 1440 minutes before each row."""
    r = np.r_[0.0, np.diff(np.log(m["c"]))]
    total = np.cumsum(np.r_[0.0, r * r])
    i = np.arange(len(r))
    return np.where(i > 1440, np.sqrt(np.maximum(total[i] - total[np.maximum(i - 1440, 0)], 0)), np.nan)


def channels(m, book, width):
    """(rows, channels): what the ``width`` minutes BEFORE each row looked like."""
    n = len(m["t"])
    i = np.arange(n)
    back = np.maximum(i - width, 0)
    log = np.log(m["c"])
    vol = day_volatility(m) * math.sqrt(width / 1440)
    last = np.maximum(i - 1, 0)
    mean = lambda x, w: lv.trailing(x, w)[:n] / np.maximum(lv.trailing(np.isfinite(x), w)[:n], 1)        # noqa: E731
    size = m["v"] / np.maximum(m["n"], 1)
    out = np.zeros((n, len(CHANNELS)), "f4")
    with np.errstate(invalid="ignore", divide="ignore"):
        v, day = lv.trailing(m["v"], width)[:n], lv.trailing(m["v"], 10_080)[:n] * width / 10_080
        traded = lv.trailing(m["buy"] + m["sell"], width)[:n]
        columns = [(log[last] - log[np.maximum(back - 1, 0)]) / vol,
                   lv.trailing(np.log(m["h"] / m["l"]), width)[:n] / (vol * math.sqrt(width)),
                   np.log(v / day), lv.trailing(m["buy"] - m["sell"], width)[:n] / traded, np.log(mean(size, width) / mean(size, 10_080))]
        if book is not None:
            bid, ask = (mean(book.x[f"near_{s}_avg"], width) for s in ("bid", "ask"))
            slow = mean(book.x["near_bid_avg"], 1440) + mean(book.x["near_ask_avg"], 1440)
            seen = lv.trailing(np.isfinite(book.x["near_bid_avg"]), width)[:n] >= .8 * width
            columns += [np.where(seen, x, np.nan) for x in ((bid - ask) / (bid + ask), np.log((bid + ask) / slow),
                                                           (mean(book.x["eaten_ask"], width) - mean(book.x["eaten_bid"], width)) / (bid + ask))]
        else:
            seen = np.zeros(n, bool)
            columns += [np.full(n, np.nan)] * 3
        columns += [np.log(m["oi"][last] / m["oi"][np.maximum(back - 1, 0)]) / vol, seen.astype("f4")]
        for k, x in enumerate(columns):
            out[:, k] = np.clip(np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0), -5, 5)
    out[:10_080] = 0
    return out


def distances(m, sets, fill):
    """Distance to the nearest untouched level above and below, in volatilities of a day; and how many are within one."""
    px, vol, out = m["o"][fill], day_volatility(m)[fill], {}
    for name in NEAREST:
        s = sets[name]
        dead = ut.first_touch(m, s["price"], s["start"]) + 1
        for word, side in (("above", 1), ("below", -1)):
            best = np.full(len(fill), np.nan)
            lv._next_beyond(fill, px, np.full(len(fill), side), s["price"], s["start"], dead, 90 * 1440, best)
            out[f"{name}_{word}"] = np.abs(np.log(best / px)) / vol
    return out


def table(known, fill, side, level, start, volume_x=None):
    x = known.at(fill, side, level, start, np.zeros(len(fill)), np.ones(len(fill)))
    return {k: np.asarray(v, "f4") for k, v in x.items() if k not in NOT_USED}


def inputs(m, known, sets):
    """Decision rows, the table and the returns that follow (NaN: a hole or the end)."""
    n = len(m["t"])
    fill = np.flatnonzero((m["t"] // data.MIN % EVERY == 0) & (np.arange(n) > 40 * 1440))
    fill = fill[engine.unbroken(m["t"], fill)]
    x = {**table(known, fill, np.ones(len(fill), "i8"), m["o"][fill], fill), **distances(m, sets, fill)}
    y = np.full((len(fill), len(HORIZONS)), np.nan)
    for k, hold in enumerate(HORIZONS):
        j = np.minimum(fill + hold - 1, n - 1)
        ok = m["t"][j] - m["t"][fill] == (hold - 1) * data.MIN
        y[ok, k] = m["c"][j[ok]] / m["o"][fill[ok]] - 1
    return fill, np.column_stack(list(x.values())), list(x), y


def known_of(m, directory):
    events, bars = rc.load(directory)
    keep = np.isin(events["tf"], ("15m", "1h"))
    labels = stats.regimes(m)
    book = books.load(directory)
    return ut.Known(m, {k: v[keep] for k, v in events.items()}, book, ut.candle_signals(m, directory), labels), bars


def features(directory):
    m = data.load(directory)
    known, bars = known_of(m, directory)
    fill, x, names, y = inputs(m, known, ut.targets(m, bars))
    np.savez(Path(directory) / "neural-inputs.npz", fill=fill, x=x.astype("f4"), names=np.array(names), y=y, **{f"seq{w}": channels(m, known.book, w) for w in SCALES})
    print(len(fill), "moments,", len(names), "indicators")
    sig = rs.signals(m, rs.sources(m, bars))
    market = rs.Market(m)
    parts = []
    for key, q in sig.items():
        if key[0] not in META_SOURCES or not len(q["fill"]):
            continue
        t = table(known, q["fill"], q["side"], q["level"], q["start"])
        names = list(t)
        x = np.column_stack([*t.values(), np.log1p(q["fill"] - q["start"]), np.abs(q["goal"] / q["px"] - 1), q["side"]]).astype("f4")
        j, why, price = market.exits(q, tuple(META_EXITS.values()))
        net = np.column_stack([market.result(q, j[:, c], why[:, c], price[:, c])[1] for c in range(len(META_EXITS))])
        who = np.tile([list(rs.SOURCES).index(key[0]), rs.SITUATIONS.index(key[1]), "FT".index(key[2])], (len(x), 1))
        parts.append((q["fill"], x, who.astype("i2"), j.astype("i4"), why, price, net, q["side"].astype("i1"), q["px"]))
    order = np.argsort(np.concatenate([p[0] for p in parts]), kind="stable")
    fields = ("fill", "x", "who", "exit", "why", "price", "net", "side", "px")
    out = {f: np.concatenate([p[k] for p in parts])[order] for k, f in enumerate(fields)}
    np.savez(Path(directory) / "neural-signals.npz", names=np.array([*names, "age", "next_level", "side"]), **out)
    print(len(order), "level signals")


# ------------------------------------------------------------------ networks

def networks():
    import torch
    from torch import nn

    class Net(nn.Module):
        """A table, two sequences, or both; ``out`` numbers."""

        def __init__(self, columns, sequences, out, width=64):
            super().__init__()
            self.columns, self.sequences = columns, sequences
            size = 0
            if columns:
                self.flat = nn.Sequential(nn.Linear(columns, width), nn.SiLU(), nn.Dropout(.3), nn.Linear(width, width), nn.SiLU(), nn.Dropout(.3))
                size += width
            if sequences:
                self.look = nn.ModuleList(nn.Sequential(nn.Conv1d(len(CHANNELS), 24, 5, 2), nn.SiLU(), nn.Conv1d(24, 32, 5, 2), nn.SiLU(), nn.Conv1d(32, 32, 5, 2), nn.SiLU(),
                                                        nn.Flatten(), nn.Dropout(.3), nn.LazyLinear(32), nn.SiLU()) for _ in SCALES)
                size += 32 * len(SCALES)
            self.end = nn.Linear(size, out)
            nn.init.zeros_(self.end.weight)
            nn.init.zeros_(self.end.bias)

        def forward(self, x, *seq):
            parts = [self.flat(x)] if self.columns else []
            if self.sequences:
                parts += [f(s) for f, s in zip(self.look, seq)]
            return self.end(torch.cat(parts, 1))
    return torch, nn, Net


class Learner:
    """Batches, training with early stop, forecasts. ``seqs``: channels by minute row, cut out when needed."""

    def __init__(self, z, fill, seqs, target, use, seed, out=None, lr=1e-3):
        self.torch, self.nn, Net = networks()
        self.torch.manual_seed(seed)
        self.rng = np.random.default_rng(seed)
        self.z, self.fill, self.seqs, self.y, self.use = z.astype("f4"), fill, seqs, target, use
        self.net = Net(z.shape[1] if "table" in use else 0, "seq" in use, out or target.shape[1])
        self.lr = lr
        self.net(*self.batch(np.arange(4)))                      # sizes the lazy layer

    def batch(self, k):
        pace()                                                   # the live collector on this machine comes first
        t = self.torch
        parts = [t.from_numpy(self.z[k])]
        if "seq" in self.use:
            back = np.arange(LENGTH)[::-1]
            for width, x in zip(SCALES, self.seqs):
                rows = np.maximum(self.fill[k][:, None] - back * width, 0)
                parts.append(t.from_numpy(x[rows].transpose(0, 2, 1).copy()))
        return parts

    def loss(self, k):
        y = self.torch.from_numpy(self.y[k])
        ok = self.torch.isfinite(y)
        d = self.net(*self.batch(k)) - self.torch.nan_to_num(y)
        return (self.nn.functional.huber_loss(d, self.torch.zeros_like(d), reduction="none") * ok).sum() / ok.sum().clamp(min=1)

    def fit(self, train, check, epochs=8, size=1024, lr=None, patience=2):
        t = self.torch
        opt = t.optim.AdamW(self.net.parameters(), lr=lr or self.lr, weight_decay=.05)
        best, state, bad = self.score(check), {k: v.clone() for k, v in self.net.state_dict().items()}, 0
        for _ in range(epochs):
            self.net.train()
            order = self.rng.permutation(train)
            for a in range(0, len(order) - size // 2, size):
                opt.zero_grad()
                self.loss(order[a:a + size]).backward()
                self.nn.utils.clip_grad_norm_(self.net.parameters(), 1.0)
                opt.step()
            now = self.score(check)
            if now < best - 1e-6:
                best, state, bad = now, {k: v.clone() for k, v in self.net.state_dict().items()}, 0
            else:
                bad += 1
                if bad >= patience:
                    break
        self.net.load_state_dict(state)
        return self

    def score(self, k):
        self.net.eval()
        with self.torch.no_grad():
            parts = [k[a:a + 8192] for a in range(0, len(k), 8192)]
            return sum(float(self.loss(p)) * len(p) for p in parts) / max(len(k), 1)

    def forecast(self, k):
        self.net.eval()
        with self.torch.no_grad():
            return np.concatenate([self.net(*self.batch(k[a:a + 8192])).numpy() for a in range(0, len(k), 8192)])


class Policy(Learner):
    """Learns a position from its own profit: windows of consecutive 4 hour decisions, costs of every change included."""
    STEP, WINDOW, MANY = 240 // EVERY, 90, 12

    def fit(self, train, check, epochs=8, size=None, lr=None, patience=3):
        t = self.torch
        opt = t.optim.AdamW(self.net.parameters(), lr=lr or self.lr, weight_decay=.05)
        best, state, bad = self.score(check), {k: v.clone() for k, v in self.net.state_dict().items()}, 0
        span = self.STEP * self.WINDOW
        for _ in range(epochs):
            self.net.train()
            for _ in range(max(1, len(train) // (self.WINDOW * self.MANY * 2))):
                first = self.rng.integers(0, len(train) - span, self.MANY)
                opt.zero_grad()
                self.reward(train[first[:, None] + np.arange(0, span, self.STEP)]).neg().backward()
                self.nn.utils.clip_grad_norm_(self.net.parameters(), 1.0)
                opt.step()
            now = self.score(check)
            if now < best - 1e-6:
                best, state, bad = now, {k: v.clone() for k, v in self.net.state_dict().items()}, 0
            else:
                bad += 1
                if bad >= patience:
                    break
        self.net.load_state_dict(state)
        return self

    def reward(self, k):
        """Mean profit of the windows ``k`` (many, decisions) over its deviation."""
        t = self.torch
        move = t.nan_to_num(t.from_numpy(self.y[k.ravel(), 0])).reshape(k.shape)
        p = t.tanh(self.net(*self.batch(k.ravel()))[:, 0]).reshape(k.shape)
        change = t.abs(t.diff(p, dim=1, prepend=t.zeros_like(p[:, :1])))
        gain = p * move - change * ROUND_TRIP / 2
        return gain.mean() / (gain.std() + 1e-4)

    def score(self, k):
        self.net.eval()
        with self.torch.no_grad():
            whole = len(k) // self.STEP * self.STEP
            return -float(self.reward(k[:whole].reshape(-1, self.STEP).T))


def marks(end):
    """Half years to forecast: [lo, hi)."""
    first = [x for y in range(2021, 2100) for x in (evaluate.ms(f"{y}-01-01"), evaluate.ms(f"{y}-07-01")) if evaluate.ms(FIRST) <= x < end]
    return list(zip(first, [*first[1:], end]))


HALF, YEAR = 182 * data.DAY, 365 * data.DAY


def split(t, done, lo):
    """(taught, held back) before ``lo``: every result finished two days before the next part begins."""
    gap = evaluate.EMBARGO_MS
    cut = lo - HALF
    return np.flatnonzero(done < cut - gap), np.flatnonzero((t >= cut) & (done < lo - gap))


def shuffled(y, rng, block=336):
    """Whole weeks of results in another order; none stays in its place (one that did would teach the real rule)."""
    n = len(y) // block
    circle = rng.permutation(n)
    source = np.empty(n, "i8")
    source[circle] = np.roll(circle, 1)
    order = np.concatenate([np.arange(b * block, (b + 1) * block) for b in source])
    out = y.copy()
    out[:n * block] = y[order]
    return out


def walk(model, t, done, fill, raw, seqs, y, scale, end, seeds=SEEDS, log=print):
    """Forecasts of every row from ``FIRST`` on (same units as ``y`` times ``scale``) and the last networks."""
    out = np.full(y.shape, np.nan, "f4")
    target = np.clip(y / scale, -4, 4).astype("f4")
    use = {"MLP": "table", "META": "table", "METASELF": "table", "CNN": "seq"}.get(model, "table+seq")
    # a position is judged on real returns, not on scaled ones
    kind, big = (Policy, 0) if model == "POLICY" else (Learner, 4096 if model.startswith("META") else 1024)
    if model == "POLICY":
        target = y[:, HORIZONS.index(240)][:, None].astype("f4")
        out = np.full((len(y), 1), np.nan, "f4")
    if model == "SHUFFLED":
        target = shuffled(target, np.random.default_rng(99))
    pupils, went = {}, []
    fair = np.isfinite(y).any(1)
    for lo, hi in marks(end):
        began = time.time()
        now = np.flatnonzero((t >= lo) & (t < hi))
        teach, check = (k[fair[k]] for k in split(t, done, lo))
        if not len(now) or len(teach) < 2000 or len(check) < 500:
            continue
        seen = np.zeros(len(t), bool)
        seen[teach] = True
        z = past_ranks(raw, seen)
        if model == "LINEAR":
            both = np.r_[teach, check]
            for c in range(y.shape[1]):
                k = both[np.isfinite(target[both, c])]
                a, b = z[k], target[k, c]
                mean = a.mean(0)
                w = np.linalg.solve((a - mean).T @ (a - mean) / len(a) + .1 * np.eye(a.shape[1]), (a - mean).T @ (b - b.mean()) / len(a))
                out[now, c] = b.mean() + (z[now] - mean) @ w
        else:
            total = 0
            for seed in range(seeds):
                p = pupils.get(seed) if model.endswith("SELF") else None
                if p is None:
                    p = pupils[seed] = kind(z, fill, seqs, target, use, seed).fit(teach, check, **({"size": big} if big else {}))
                else:
                    p.z = z.astype("f4")
                parts = [now]
                if model.endswith("SELF"):                       # goes on learning at the start of each quarter
                    parts = [now[t[now] < lo + HALF // 2], now[t[now] >= lo + HALF // 2]]
                got = []
                for q in parts:
                    if not len(q):
                        continue
                    if model.endswith("SELF"):
                        past = np.flatnonzero(fair & (done < t[q[0]] - evaluate.EMBARGO_MS))
                        new = past[t[past] >= t[q[0]] - YEAR]
                        old = past[t[past] < t[q[0]] - YEAR]
                        held = new[-len(new) // 5:]
                        first = done[new[:-len(new) // 5]] < t[held[0]]                    # nothing taught overlaps what is held back
                        mix = np.r_[new[:-len(new) // 5][first], p.rng.choice(old, min(len(old), len(new) // 2), replace=False)]
                        p.fit(mix, held, epochs=3, lr=3e-4, size=big, patience=1)
                    got.append(p.forecast(q))
                total = total + np.concatenate(got)
            out[now] = total / seeds
        got, real = out[now, 0], target[now, 0]
        ok = np.isfinite(got) & np.isfinite(real)
        ic = float(np.corrcoef(np.argsort(np.argsort(got[ok])), np.argsort(np.argsort(real[ok])))[0, 1]) if ok.sum() > 99 and got[ok].std() > 0 else 0.0
        went.append({"from": str(np.datetime64(lo, "ms").astype("datetime64[D]")), "taught": len(teach), "rank_correlation": round(ic, 4), "seconds": round(time.time() - began, 1)})
        log(model, went[-1], flush=True)
    return (out if model == "POLICY" else out * scale), went, pupils


def learn(directory, models=()):
    import torch
    torch.set_num_threads(THREADS)
    m = data.load(directory)
    end = int(m["t"][-1]) + 1
    for model in models or PRICE_MODELS + META_MODELS:
        if model in META_MODELS:
            with np.load(Path(directory) / "neural-signals.npz") as f:
                fill, x, who, leave, y = (f[k] for k in ("fill", "x", "who", "exit", "net"))
            t, done = m["t"][fill], m["t"][leave.max(1)]
            hot = [(who[:, c] == v).astype("f4") for c, n in ((0, len(rs.SOURCES)), (1, len(rs.SITUATIONS))) for v in range(n)] + [who[:, 2].astype("f4")]
            x, seqs, scale = np.column_stack([x, *hot]), None, np.array([.01, .01])
        else:
            with np.load(Path(directory) / "neural-inputs.npz") as f:
                fill, x, y, seqs = f["fill"], f["x"], f["y"], [f[f"seq{w}"] for w in SCALES]
            t = m["t"][fill]
            done = t + max(HORIZONS) * data.MIN
            scale = np.maximum(day_volatility(m)[fill], .003)[:, None] * np.sqrt(np.array(HORIZONS) / 1440)
        out, went, pupils = walk(model, t, done, fill, x, seqs, y, scale, end)
        np.savez(Path(directory) / f"neural-{model}.npz", out=out, went=json.dumps(went))
        if pupils:
            torch.save({s: p.net.state_dict() for s, p in pupils.items()}, Path(directory) / f"neural-{model}.pt")


# ------------------------------------------------------------------ trades

def one_at_a_time(i, j):
    return rs.alone(i, j)


def trades_of(market, q, j, why, price, ids):
    gross, net, paid = market.result(q, j, why, price)
    n = len(j)
    best, worst = np.zeros(n), np.zeros(n)
    for s in (1, -1):
        k = np.flatnonzero(q["side"] == s)
        a, b = q["fill"][k].astype("i8"), j[k].astype("i8")
        worst[k] = np.minimum(rs._worst(market.dn[s], market.dnb[s], a, b, rs.WIDTH) / q["px"][k] - s, 0)
        best[k] = np.maximum(-rs._worst(-market.up[s], -market.upb[s], a, b, rs.WIDTH) / q["px"][k] - s, 0)
    nothing = np.full(n, np.nan)
    return engine.Trades(q["fill"].astype("i8"), j.astype("i8"), q["side"].astype("i8"), why.astype("i8"), gross, net, paid, best, worst, ids, nothing, nothing, j - q["fill"] + 1)


def price_trades(market, fill, forecast, hold, edge):
    """Market orders when the forecast beats the costs by ``edge``; closed at the horizon."""
    n = len(market.m["t"])
    with np.errstate(invalid="ignore"):
        k = np.flatnonzero((np.abs(forecast) > ROUND_TRIP + edge) & (fill + hold - 1 < n))
    k = k[one_at_a_time(fill[k], fill[k] + hold - 1)]
    i = fill[k]
    q = {"fill": i, "side": np.sign(forecast[k]).astype("i8"), "px": market.m["o"][i], "rests": False}
    j = i + hold - 1
    return trades_of(market, q, j, np.full(len(k), engine.TIME), market.m["c"][j], k)


def policy_trades(market, fill, position, least):
    """Runs of the same side with a position of at least ``least``, decided every 4 hours."""
    m = market.m
    k = np.flatnonzero((m["t"][fill] // data.MIN % 240 == 0) & np.isfinite(position))
    side = np.where(np.abs(position[k]) >= least, np.sign(position[k]), 0).astype("i8")
    change = np.flatnonzero(np.r_[True, side[1:] != side[:-1]])
    stop = np.r_[change[1:], len(side) - 1]
    ok = (side[change] != 0) & (stop > change)
    a, b = k[change[ok]], k[stop[ok]]
    i, j = fill[a], fill[b] - 1
    q = {"fill": i, "side": side[change[ok]], "px": m["o"][i], "rests": False}
    return trades_of(market, q, j, np.full(len(i), engine.TIME), m["c"][j], a)


def meta_trades(market, z, column, forecast, edge):
    with np.errstate(invalid="ignore"):
        k = np.flatnonzero(forecast > edge)
    k = k[np.lexsort((-forecast[k], z["fill"][k]))]
    k = k[one_at_a_time(z["fill"][k], z["exit"][k, column])]
    rests = np.isin(z["who"][k, 1], [rs.SITUATIONS.index(s) for s in rs.RESTING])
    q = {"fill": z["fill"][k], "side": z["side"][k].astype("i8"), "px": z["px"][k], "rests": False}
    tr = trades_of(market, q, z["exit"][k, column], z["why"][k, column], z["price"][k, column], k)
    tr.net = tr.net + rests * (engine.COSTS.taker + engine.COSTS.slip_bps / 1e4 - engine.COSTS.maker)
    return tr


def build(directory, m):
    market, found, went = rs.Market(m), {}, {}
    with np.load(Path(directory) / "neural-inputs.npz") as f:
        fill = f["fill"]
    for model in PRICE_MODELS:
        file = Path(directory) / f"neural-{model}.npz"
        if not file.exists():
            continue
        with np.load(file) as f:
            out, went[model] = f["out"], json.loads(str(f["went"]))
        if model == "POLICY":
            found["NN_POLICY_4H"] = {f"p{x:g}": policy_trades(market, fill, out[:, 0], x) for x in (.1, .25, .5, .75)}
            continue
        for c, hold in enumerate(HORIZONS):
            found[f"NN_{model}_{hold // 60}H"] = {f"e{e * 1e4:g}": price_trades(market, fill, out[:, c], hold, e) for e in EDGES}
    with np.load(Path(directory) / "neural-signals.npz") as f:
        z = {k: f[k] for k in ("fill", "who", "exit", "why", "price", "side", "px")}
    for model in META_MODELS:
        file = Path(directory) / f"neural-{model}.npz"
        if file.exists():
            with np.load(file) as f:
                out, went[model] = f["out"], json.loads(str(f["went"]))
            for c, name in enumerate(META_EXITS):
                found[f"NN_{model}_{name}"] = {f"e{e * 1e4:g}": meta_trades(market, z, c, out[:, c], e) for e in EDGES}
    return {k: {v: t for v, t in x.items() if len(t)} for k, x in found.items()}, went


def default(variants):
    """Fixed beforehand: 5 bp after costs, a quarter of a position."""
    return next((v for v in ("e5", "p0.25") if v in variants), min(variants))


def settings_row(m, name, t, sealed):
    when = m["t"][t.entry]
    old, new = t.net[when < sealed], t.net[when >= sealed]
    bp = lambda x: round(float(x.mean()) * 1e4, 2) if len(x) else None                                  # noqa: E731
    return {"config": name, "trades": len(old), "net_bps": bp(old), "win_rate": round(float((old > 0).mean()), 4) if len(old) else None,
            "worst_pct": round(float(t.mae.min()) * 100, 2), "sealed_trades": len(new), "sealed_bps": bp(new)}


def assess(directory):
    sys.stdout.reconfigure(encoding="utf-8")
    m = data.load(directory)
    found, went = build(directory, m)
    found = {k: v for k, v in found.items() if v}
    labels, trials = stats.regimes(m), evaluate.TRIALS + sum(map(len, found.values()))
    records, kept = [], {}
    for name, variants in found.items():
        rec = evaluate.assess(m, name, variants, default(variants), trials, labels, runs=0, keep=kept)
        records.append(rec)
        print(evaluate.line(rec), flush=True)
    fields = ut.TRADE_FIELDS
    np.savez_compressed(Path(directory) / "neural-trades.npz", **{f"{name}|{role}": np.column_stack([getattr(t, f).astype("f8") for f in fields])
                                                                 for name, roles in kept.items() for role, t in roles.items()})
    sealed = evaluate.ms(evaluate.HOLDOUT)
    configs = {name: [settings_row(m, v, t, sealed) for v, t in variants.items()] for name, variants in found.items()}
    (Path(directory) / "audit-neural.json").write_text(json.dumps({"records": records, "configs": configs, "learning": went}, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("features", "learn", "assess"):
        raise SystemExit(__doc__)
    {"features": features, "learn": lambda d, *x: learn(d, x), "assess": assess}[sys.argv[1]](*sys.argv[2:])
