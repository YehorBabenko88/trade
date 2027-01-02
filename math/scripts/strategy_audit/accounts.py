"""Strategies that are not "one signal, one trade": a position that follows a trend with a wanted risk, quotes on both sides,
spot against the perpetual, other exchanges that move first, the payment of the funding (``accounts 1.0``).

    python -m strategy_audit.accounts assess|publish <directory>

A position is held in equal STEPS of 100 $. A step that is opened and later closed (first in, first out) is one trade, so the
results, the walk-forward, the sealed 2026 and the journal are those of every other strategy. Positions are flat at the turn of
each half year: no result reaches from one period of the choice into the next. Market orders fill at the open of a minute and
pay taker and slippage; quotes fill only when the price traded THROUGH them, pay the maker's fee, and when both were passed in
one minute only the one that hurts counts.

    TREND_LS, TREND_LONG    once a day: the mean sign of the moves over several horizons, sized to a yearly volatility
    DONCHIAN                once a day, long only: the share of Donchian's channels that are on, each with its own following stop, sized alike
    MAKER                   quotes round the last close, their distance in volatilities, moved against the inventory; older than a day: at market
    LEAD_BINANCE, LEAD_SPOT, LEAD_COINBASE
                            the other place moved more than Bybit within 1 or 3 minutes, by so many usual differences: with it
    PREMIUM                 the price of Coinbase over Binance's spot against its last seven days: with or against it
    FUNDING_SNIPE           a large payment expected from the premium so far: in before it on the side that receives, out after it
    CARRY                   long spot, short perpetual while the mean payment is above a bound; results only, the journal knows one instrument
    HOLD, DCA, DCA_DIP, REBALANCE   for comparison: bought and held, weekly buys, weekly buys under the mean of 200 days, half of the account

Closes of other exchanges are taken as known when their minute ends; the real delay would make LEAD worse, never better.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, outside, stats
from .engine import njit

STRATEGY = ("accounts", "1.0")
DAY = data.DAY // data.MIN
LATER = 5                                                    # minutes after midnight or a settlement: on which side of the payment the order fell is then certain
STEP = .25                                                   # of the account
MOST = 8                                                     # steps: twice the account
HORIZONS = {"7": (7,), "28": (28,), "90": (90,), "7+28+90": (7, 28, 90), "28+90+365": (28, 90, 365)}
CHANNELS = {"5-30": (5, 10, 20, 30), "60-360": (60, 90, 150, 250, 360), "all": (5, 10, 20, 30, 60, 90, 150, 250, 360)}
SPOT_FEE = .001
CHECKS = ("signal_before_fill", "fill_is_next_open", "result_adds_up")
SLIP, TAKER, MAKER = engine.COSTS.slip_bps / 1e4, engine.COSTS.taker, engine.COSTS.maker
DEFAULTS = {"TREND_LS": "7+28+90/0.3", "TREND_LONG": "7+28+90/0.3", "DONCHIAN": "all/0.3", "MAKER": "4/3/0.5", "LEAD_BINANCE": "1/5/5", "LEAD_SPOT": "1/5/5", "LEAD_COINBASE": "1/5/5",
            "PREMIUM": "with/2/24", "FUNDING_SNIPE": "5/5/15", "CARRY": "21/1"}
LEADERS = {"LEAD_BINANCE": "futures", "LEAD_SPOT": "spot", "LEAD_COINBASE": "coinbase"}


# ------------------------------------------------------------------ steps

@njit(cache=True)
def _steps(at, want):
    """Orders that bring the position to ``want[k]`` steps at row ``at[k]``: (entry, exit, side) per step, first in first out; exit -1: open."""
    most = 0
    for k in range(len(want)):
        most += abs(want[k] - (want[k - 1] if k else 0))
    a, b, s = np.empty(most, np.int64), np.full(most, -1), np.empty(most, np.int64)
    first, last, have = 0, 0, 0
    for k in range(len(at)):
        while have != want[k]:
            w = 1 if want[k] > have else -1
            if have * w < 0:
                b[first] = at[k]
                first += 1
            else:
                a[last], s[last] = at[k], w
                last += 1
            have += w
    return a[:last], b[:last], s[:last]


def turns(m):
    """Rows at which every position is flat: the halves of the years."""
    first, last = (datetime.fromtimestamp(int(x) / 1000, timezone.utc).year for x in (m["t"][0], m["t"][-1]))
    marks = [evaluate.ms(f"{y}-{q}-01") for y in range(first, last + 1) for q in ("01", "07")]
    return np.array([i for i in np.searchsorted(m["t"], np.array(marks) - LATER * data.MIN) if 0 < i < len(m["t"])], "i8")


def trades(m, a, b, s, entry=None, out=None, fee_in=TAKER + SLIP, fee_out=TAKER + SLIP):
    """``engine.Trades`` of steps; prices default to the opens of their minutes."""
    px, leave = m["o"][a] if entry is None else entry, m["o"][b] if out is None else out
    F = np.cumsum(np.nan_to_num(m["funding"]) * m["o"])
    gross, paid = s * (leave / px - 1), s * (F[b] - F[a]) / px
    net = gross - fee_in - fee_out * leave / px - paid
    full = lambda v: np.broadcast_to(np.asarray(v), px.shape).copy()                                  # noqa: E731
    # no stop: .99 away; no target: where the quote was filled, against the open of its minute, takes its place
    away = np.full(len(px), np.nan) if entry is None else entry / m["o"][a] - 1
    return engine.Trades(a, b, s, full(engine.TIME), gross, net, paid, np.maximum(gross, 0), np.minimum(gross, 0), np.arange(len(a)), full(.99), away, np.maximum(b - a, 1))


def follow(m, at, want):
    """Trades of a wanted position; a step still open at the end is closed at the last open."""
    flat = turns(m)                                                                                    # the next order, ten minutes later, opens what is wanted anew
    rows, keep = np.r_[at, flat], np.r_[want, np.zeros(len(flat), "i8")]
    order = np.argsort(rows, kind="stable")
    a, b, s = _steps(rows[order], keep[order].astype("i8"))
    b = np.where(b < 0, len(m["t"]) - 1, b)
    ok = b > a
    return trades(m, a[ok], b[ok], s[ok])


def account(m, tr):
    """The same money counted another way: the position of every minute times its move, less what was paid. Sum of the nets, in steps."""
    n, px = len(m["t"]), m["o"]
    coins, cash = np.zeros(n + 1), 0.0
    q = tr.side / px[tr.entry]
    np.add.at(coins, tr.entry, q)
    np.add.at(coins, tr.exit, -q)
    held = np.cumsum(coins)[:n]
    cash += (held[:-1] * np.diff(px)).sum()
    before = np.r_[0, held[:-1]]
    cash -= (before * np.nan_to_num(m["funding"]) * px).sum()                                         # paid by who came into the minute with it
    return cash - (TAKER + SLIP) * (1 + px[tr.exit] / px[tr.entry]).sum()


# ------------------------------------------------------------------ once a day

def midnight(m):
    """Rows just after midnight and the closes of the days before them, whole days alone."""
    d = data.resample(m, 1440)
    at = np.searchsorted(m["t"], d["t"] + data.DAY + LATER * data.MIN)
    ok = at < len(m["t"])
    return d, at, ok


def sized(c, signal, target):
    """Steps for a signal of -1 to 1 and a wanted yearly volatility, from the daily moves of the last 30 days."""
    r = np.r_[np.nan, np.diff(np.log(c))]
    sd = np.full(len(c), np.nan)
    sd[30:] = np.lib.stride_tricks.sliding_window_view(r[1:], 30).std(1)
    with np.errstate(invalid="ignore", divide="ignore"):
        w = np.nan_to_num(signal * target / (sd * np.sqrt(365)))
    return np.clip(np.rint(w / STEP), -MOST, MOST).astype("i8")


def trend(m, long_only):
    d, at, ok = midnight(m)
    out = {}
    for name, days in HORIZONS.items():
        votes = [np.r_[np.full(min(k, len(d["c"])), np.nan), np.sign(d["c"][k:] / d["c"][:-k] - 1)] for k in days]
        y = np.nan_to_num(np.mean(votes, 0))                                                          # silent until the longest horizon is known
        y = np.maximum(y, 0) if long_only else y
        for target in (.3, .6):
            out[f"{name}/{target}"] = follow(m, at[ok], sized(d["c"], y, target)[ok])
    return out


@njit(cache=True)
def _channel(c, k):
    """Long from the highest close of ``k`` days until the close falls under a stop that follows the middle of the channel."""
    on, held, stop = np.zeros(len(c)), False, 0.0
    for i in range(k - 1, len(c)):
        top, low = c[i - k + 1:i + 1].max(), c[i - k + 1:i + 1].min()
        mid = (top + low) / 2
        if held:
            if c[i] < stop:
                held = False
            else:
                stop = max(stop, mid)
        elif c[i] >= top:
            held, stop = True, mid
        on[i] = held
    return on


def donchian(m):
    d, at, ok = midnight(m)
    return {f"{name}/{target}": follow(m, at[ok], sized(d["c"], np.mean([_channel(d["c"], k) for k in ks], 0), target)[ok]) for name, ks in CHANNELS.items() for target in (.3, .6)}


# ------------------------------------------------------------------ quotes on both sides

@njit(cache=True)
def _quotes(t, o, h, l, c, vol, flat, wide, most, lean, old, tick):
    """Steps bought and sold by quotes: (entry, exit, side, price in, price out, 1 when the exit was at market)."""
    size = 1 << 16
    a, b, s = np.empty(size, np.int64), np.empty(size, np.int64), np.empty(size, np.int64)
    p, q, how = np.empty(size), np.empty(size), np.empty(size, np.int64)
    done, side = 0, 0
    row, price = np.empty(most, np.int64), np.empty(most)                                            # the open steps, oldest first
    have, turn = 0, 0
    for i in range(1, len(t)):
        while turn < len(flat) and flat[turn] < i:
            turn += 1
        if done + most + 2 >= size:
            size *= 2
            a, b, s, p, q, how = _grow(a, size), _grow(b, size), _grow(s, size), _growf(p, size), _growf(q, size), _grow(how, size)
        out = turn < len(flat) and flat[turn] == i or t[i] - t[i - 1] != 60000 or i == len(t) - 1
        while have and (out or i - row[0] >= old):                                                   # at market, at the open
            a[done], b[done], s[done], p[done], q[done], how[done] = row[0], i, side, price[0], o[i], 1
            done += 1
            have -= 1
            for k in range(have):
                row[k], price[k] = row[k + 1], price[k + 1]
        if out or not vol[i] > 0:
            continue
        mid, gap = c[i - 1], vol[i] * wide
        middle = mid * (1 - lean * gap * have * side / most)
        bid, ask = min(middle * (1 - gap), mid - tick), max(middle * (1 + gap), mid + tick)
        buy, sell = l[i] < bid - tick and o[i] > bid, h[i] > ask + tick and o[i] < ask                # a quote beyond the open would not have rested
        if buy and sell:                                                                              # which came first is not known: the one that hurts
            buy, sell = c[i] < o[i], c[i] >= o[i]
        if not (buy or sell):
            continue
        way, px = (1, bid) if buy else (-1, ask)
        if have and side != way:
            a[done], b[done], s[done], p[done], q[done], how[done] = row[0], i, side, price[0], px, 0
            done += 1
            have -= 1
            for k in range(have):
                row[k], price[k] = row[k + 1], price[k + 1]
        elif have < most:
            side = way
            row[have], price[have] = i, px
            have += 1
    return a[:done], b[:done], s[:done], p[:done], q[:done], how[:done]


@njit(cache=True)
def _grow(x, n):
    y = np.empty(n, np.int64)
    y[:len(x)] = x
    return y


@njit(cache=True)
def _growf(x, n):
    y = np.empty(n)
    y[:len(x)] = x
    return y


def maker(m):
    r = np.r_[0, np.abs(np.diff(np.log(m["c"])))]
    vol = np.full(len(r), np.nan)
    total = np.cumsum(r)
    vol[61:] = (total[60:-1] - total[:-61]) / 60                                                       # of the 60 minutes before the quote
    out = {}
    for wide in (2, 4, 8):
        for most in (1, 3):
            for lean in (0., .5):
                a, b, s, p, q, how = _quotes(m["t"], m["o"], m["h"], m["l"], m["c"], vol, turns(m), float(wide), most, lean, DAY, .1)
                order = np.argsort(a, kind="stable")
                a, b, s, p, q, how = (x[order] for x in (a, b, s, p, q, how))
                out[f"{wide}/{most}/{lean:g}"] = trades(m, a, b, s, p, q, MAKER, np.where(how == 1, TAKER + SLIP, MAKER))
    return out


# ------------------------------------------------------------------ signals with an end by the clock

def rolling(x, n):
    """Mean and deviation of the ``n`` values BEFORE each one; missing ones are left out."""
    ok = np.isfinite(x)
    y = np.where(ok, x, 0)
    k, a, b = (np.r_[0, np.cumsum(v)] for v in (ok.astype("f8"), y, y * y))
    i = np.arange(len(x))
    lo = np.maximum(i - n, 0)
    with np.errstate(invalid="ignore", divide="ignore"):
        cnt = k[i] - k[lo]
        mean = (a[i] - a[lo]) / cnt
        sd = np.sqrt(np.maximum((b[i] - b[lo]) / cnt - mean ** 2, 0))
    few = cnt < .8 * n
    return np.where(few, np.nan, mean), np.where(few, np.nan, sd)


def timed(m, at, side, hold):
    """Market orders at rows ``at``, out after ``hold`` minutes; a stop three per cent away for the worst."""
    px = m["o"][at]
    return engine.simulate(m, at, side, px * (1 - .03 * side), np.full(len(at), np.nan), hold, floor=False)


def lead(m, other):
    c = np.log(m["c"])
    out = {}
    for back in (1, 3):
        gap = np.full(len(c), np.nan)
        gap[back:] = (other[back:] - other[:-back]) - (c[back:] - c[:-back])
        gap[back:][m["t"][back:] - m["t"][:-back] != back * data.MIN] = np.nan
        _, sd = rolling(gap, DAY)
        with np.errstate(invalid="ignore", divide="ignore"):
            z = gap / sd
        for k in (3, 5, 8):
            i = np.flatnonzero(np.abs(z) >= k)
            i = i[i + 1 < len(c)]
            for hold in (1, 5, 15):
                out[f"{back}/{k}/{hold}"] = timed(m, i + 1, np.sign(z[i]).astype("i8"), hold)
    return out


def premium(m, coinbase, spot):
    """Once an hour: the mean premium of the last hour against the 7 days before it."""
    y = coinbase - spot
    hour, _ = rolling(np.r_[y, np.nan], 60)                                                            # at row i: of the minutes before i
    at = np.flatnonzero(m["t"] % 3_600_000 == 0)
    mean, sd = rolling(hour[at], 168)
    with np.errstate(invalid="ignore", divide="ignore"):
        z = (hour[at] - mean) / sd
    out = {}
    for way, name in ((1, "with"), (-1, "against")):
        for k in (1, 2, 3):
            i = np.flatnonzero(np.abs(z) >= k)
            for hold in (4, 24, 72):
                out[f"{name}/{k}/{hold}"] = timed(m, at[i], way * np.sign(z[i]).astype("i8"), hold * 60)
    return out


def expected(premiums):
    """Bybit's rule: the mean premium and an interest of 0.01 %, their difference held within 0.05 %."""
    return premiums + np.clip(1e-4 - premiums, -5e-4, 5e-4)


def snipe(m):
    """Before each settlement, from the premium of the hours since the last one."""
    pay = np.flatnonzero(np.isfinite(m["funding"]) & (m["funding"] != 0))
    out = {}
    for early in (1, 5):
        at = pay - early
        at = at[at >= 480]
        mean, _ = rolling(np.r_[m["basis"], np.nan], 480 - early)
        rate = expected(mean[at])
        for bound in (3, 5, 10):
            i = np.flatnonzero(np.abs(rate) >= bound / 1e4)
            for late in (1, 15, 60):
                out[f"{bound}/{early}/{late}"] = timed(m, at[i], -np.sign(rate[i]).astype("i8"), early + late)
    return out


# ------------------------------------------------------------------ spot against the perpetual

def carry(m, spot):
    """Pairs of 100 $ long spot and 100 $ short perpetual; one trade is the pair, its side that of the perpetual."""
    pay = np.flatnonzero(np.isfinite(m["funding"]))
    at = pay + LATER
    ok = (at < len(m["t"])) & np.isfinite(spot[np.minimum(at, len(spot) - 1)])
    at = at[ok]
    F, flat, out = np.cumsum(np.nan_to_num(m["funding"]) * m["o"]), turns(m), {}
    rate = np.nan_to_num(m["funding"][pay])
    for n in (3, 21, 90):
        mean = np.full(len(pay), np.nan)
        mean[n - 1:] = np.lib.stride_tricks.sliding_window_view(rate, n).mean(1)
        for bound in (0., .5, 1., 2.):
            on = np.r_[(mean[ok] > bound / 1e4).astype("i8"), np.zeros(len(flat), "i8")]
            rows = np.r_[at, flat]
            order = np.argsort(rows, kind="stable")
            a, b, _ = _steps(rows[order], on[order])
            b = np.where(b < 0, at[-1], b)
            keep = (b > a) & np.isfinite(spot[b])
            a, b = a[keep], b[keep]
            p, q = m["o"][a], np.exp(spot[a])
            gross = np.exp(spot[b]) / q - m["o"][b] / p
            paid = -(F[b] - F[a]) / p
            net = gross - paid - (SPOT_FEE + SLIP) * (1 + np.exp(spot[b]) / q) - (TAKER + SLIP) * (1 + m["o"][b] / p)
            tr = trades(m, a, b, np.full(len(a), -1))
            tr.gross, tr.net, tr.funding, tr.mfe, tr.mae = gross, net, paid, np.maximum(gross, 0), np.minimum(gross, 0)
            out[f"{n}/{bound:g}"] = tr
    return out


def references(m):
    """What needs no skill: [name, years, money put in, money at the end, deepest fall of the account]. Coins are bought on the spot market
    (at the price here, the fee there): on the perpetual the funding of six years would take most of it."""
    d, at, ok = midnight(m)
    at, c = at[ok], d["c"][ok]
    px, t = m["o"][at], d["t"][ok]
    monday = (t // data.DAY - 4) % 7 == 6                                                            # the day that ended was a Sunday
    mean = np.full(len(c), np.nan)
    mean[199:] = np.lib.stride_tricks.sliding_window_view(c, 200).mean(1)
    plans = {"HOLD": np.arange(len(c)) == 0, "DCA": monday, "DCA_DIP": monday & (c < mean)}
    cost, out = SPOT_FEE + SLIP, []
    years = (t[-1] - t[0]) / data.DAY / 365.25
    for name, buy in plans.items():
        q = np.cumsum(buy / px)
        put = np.cumsum(buy.astype("f8"))
        value = q * px - cost * put
        worth = value - put                                                                          # the gain; what was put in is no gain
        whole = put[-1] + worth
        out.append({"strategy": f"PF_{name}", "years": round(years, 2), "put_in": round(float(put[-1]), 2), "end": round(float(value[-1] - cost * q[-1] * px[-1]), 2),
                    "deepest_fall_pct": round(float((1 - whole / np.maximum.accumulate(whole)).max()) * 100, 1)})
    cash, coins, track = .5, .5 / px[0], []
    cash -= .5 * cost
    for i in range(len(px)):
        value = cash + coins * px[i]
        if value > 0 and abs(coins * px[i] / value - .5) > .05:
            move = .5 * value / px[i] - coins
            cash -= move * px[i] + abs(move) * px[i] * cost
            coins += move
        track.append(cash + coins * px[i])
    track = np.array(track)
    out.append({"strategy": "PF_REBALANCE", "years": round(years, 2), "put_in": 1.0, "end": round(float(track[-1]), 2), "deepest_fall_pct": round(float((1 - track / np.maximum.accumulate(track)).max()) * 100, 1)})
    return out


# ------------------------------------------------------------------ everything together

def others(directory, m):
    got = {k: outside.on(m["t"], outside.load(directory, k), "c")[0] for k in ("futures", "spot", "coinbase")}
    return {k: np.log(np.where(v > 0, v, np.nan)) for k, v in got.items()}


def strategies(m, away):
    yield "TREND_LS", trend(m, False)
    yield "TREND_LONG", trend(m, True)
    yield "DONCHIAN", donchian(m)
    yield "MAKER", maker(m)
    for name, source in LEADERS.items():
        yield name, lead(m, away[source])
    yield "PREMIUM", premium(m, away["coinbase"], away["spot"])
    yield "FUNDING_SNIPE", snipe(m)
    yield "CARRY", carry(m, np.r_[np.nan, away["spot"][:-1]])                                          # the last close of the spot at the open of the minute


def verify(m, name, tr):
    """{check: failures} of trades read again from the raw minutes."""
    a, b, s = tr.entry, tr.exit, tr.side
    px, n = m["o"], len(m["t"])
    bad = {"order": int(((b < a) | (a < 0) | (b >= n)).sum())}
    if name in ("TREND_LS", "TREND_LONG", "DONCHIAN"):
        bad["account"] = int(abs(account(m, tr) - tr.net.sum()) > 1e-6 * max(1, len(tr)))
        marks = np.sort(turns(m))
        bad["half_year"] = int((np.searchsorted(marks, a, side="right") != np.searchsorted(marks, b - 1, side="right")).sum())
    elif name not in ("MAKER", "CARRY"):
        last = np.where(tr.reason == engine.SL, np.nan, m["c"][b])
        bad["prices"] = int((np.abs(np.nan_to_num(px[a] * (1 + s * tr.gross) - last)) > 1e-6 * px[a]).sum())
    return {k: v for k, v in bad.items() if v}


def assess(directory):
    from .run_known import MORE, looks
    from .run_neural import settings_row
    sys.stdout.reconfigure(encoding="utf-8")
    m = data.load(directory)
    labels, sealed = stats.regimes(m), evaluate.ms(evaluate.HOLDOUT)
    found = dict(strategies(m, others(directory, m)))
    trials = evaluate.TRIALS + looks(MORE) + sum(map(len, found.values()))
    records, configs, save, failed = [], {}, {}, {}
    for short, v in found.items():
        name, v, kept = f"PF_{short}", {k: t for k, t in v.items() if len(t)}, {}
        for k, tr in v.items():
            failed.update({f"{name}|{k}|{c}": n for c, n in verify(m, short, tr).items()})
        rec = evaluate.assess(m, name, v, DEFAULTS[short], trials, labels, runs=20, keep=kept)
        if short in ("CARRY", "MAKER"):
            rec["random_control"] = None                                                              # random market orders say nothing about pairs and quotes
        records.append(rec)
        configs[name] = [settings_row(m, k, t, sealed) for k, t in v.items()]
        for role, tr in kept.get(name, {}).items():
            save[f"{name}|{role}"] = np.column_stack([tr.entry, tr.exit, tr.side, tr.reason, tr.gross, tr.net, tr.stop_dist, tr.tp_dist])
        print(evaluate.line(rec), flush=True)
    refs = references(m)
    for r in refs:
        print(r)
    np.savez_compressed(Path(directory) / "accounts-trades.npz", **save)
    (Path(directory) / "audit-accounts.json").write_text(json.dumps({"records": records, "configs": configs, "references": refs, "failed_checks": failed, "trials": trials,
                                                                     "minutes_until": int(m["t"][-1])}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("failed checks:", failed or "none")


def publish(directory, symbol="BTCUSDT"):
    from .publish_research import NOTIONAL, WHY, Store
    m = data.load(directory)
    found = json.loads((Path(directory) / "audit-accounts.json").read_text(encoding="utf-8"))
    if found["failed_checks"] or found["minutes_until"] != int(m["t"][-1]):
        raise SystemExit("failed checks or other minutes: nothing stored")
    with Store(STRATEGY, symbol, m, replace=True) as store, np.load(Path(directory) / "accounts-trades.npz") as f:
        told = {}

        def rows():
            number = 0
            for key in f.files:
                name, role = key.split("|")
                for i, j, s, why, gross, net, stop, away in f[key].tolist() if name != "PF_CARRY" else ():
                    number, i, j, s = number + 1, int(i), int(j), int(s)
                    px = float(m["o"][i]) * (1 + (away if away == away else 0))
                    told[number] = {"signal_ms": int(m["t"][i]), "side": s, "method": name[3:], "part": role, "values": {}, "checks": list(CHECKS)}
                    yield (f"{name}_{'BASE' if role == 'BASE' else 'WF'}", number, "-", name[3:].split("_")[0], px, store.at(i), "LONG" if s > 0 else "SHORT", store.at(i), px, NOTIONAL,
                           None, None if stop >= .9 else px * (1 - s * stop), store.at(j), px * (1 + s * gross), WHY[int(why)], NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
        store.write(rows())
        store.explain(told.items())
        store.settings(found["records"] + [{**r, "verdict": "контроль", "whole_history": {"trades": 0}} for r in found["references"]], found["configs"])


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("assess", "publish"):
        raise SystemExit(__doc__)
    {"assess": assess, "publish": publish}[sys.argv[1]](sys.argv[2])
