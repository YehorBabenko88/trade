"""Who earns when everybody trades like this? Accounts of the real market, and a closed market in which only our strategies trade.

    python -m strategy_audit.players run <directory>       (audit-players.json; needs journal/*.npz and fluid-cells.npz)

THE ACCOUNT. Every trade has two sides, so before fees the results of all players add up to zero, whatever they do; after fees to minus the
fees. A strategy can only earn what another player loses. Three measurements:

* ``ledger``  our own journals: result before and after costs of every family; how much of the loss is fees;
* ``takers``  all market orders on Bybit BTCUSDT since 2023 against all resting ones: what the takers' side had earned after ten seconds to
              a day, per 100 $ traded, and the fees both sides paid at the exchange's basic rates;
* ``crowd``   our strategies as a crowd: do they stand on the same side, and does the price go with or against them afterwards.

THE CLOSED MARKET (``world``). Eight kinds of players with the rules of our journals (trend, breakout, return to the mean, bounce from a level,
grid, acceleration of the tape, scalping against the last move, coin), 24 of each with other lengths, 5-minute steps. The price moves ONLY because of
orders: the sum of all orders of a step moves it by ``Y * sigma * sqrt(orders / daily volume)``, the law measured on real markets, a part of which
decays; a market maker takes the other side. ``news`` moves it without orders and ``outsiders`` buy and sell for reasons of their own (they need
the coin or the money). The size of all this is measured on BTC, so that the made price moves like the real one (the first trial used rounder numbers, its
price was 2.6 times too wild; the players' results took no part in the change). All orders of a step are filled at the price after the move, so results add up to zero exactly; this is checked.

SCENARIOS, fixed before the first run: ``still`` only strategies that read the chart (no coins), nothing ever pushed the price; ``pushed`` the same after a day of outside orders;
``one kind`` each kind alone after that day; ``real`` outsiders and news as large as in BTC, our crowd small; ``crowd`` the same with the crowd's
capital from a thousandth of the daily volume to all of it; ``free`` without fees; ``evolution`` every month money moves to the kinds that
earned. Sources: Farmer 2002 (market force, ecology and evolution); Scholl, Calinescu, Farmer 2021 (market ecology); Donier et al. 2015.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np

from . import data, evaluate, journal_export, stats
from .engine import njit

SPANS_ = SPANS = np.array([6, 12, 24, 48, 96, 144, 288, 576])
HOLDS_ = HOLDS = np.array([3, 12, 48])
KINDS = ("TREND", "BREAK", "REVERT", "LEVEL", "GRID", "TAPE", "SCALP", "COIN")
EACH = len(SPANS) * len(HOLDS)
DAY = 288
TAKER, MAKER = 5.5e-4, 2.0e-4
# Measured on 2023-2025 (``fluid.physics`` and rows of five minutes): volatility of a day; Y of the root law; what an hour takes back of a push
# and how fast; mean |net flow| of a step over the daily volume (outsiders) and the part of the variance that no orders explain (news).
SIGMA_DAY, Y, FADING, DECAY, FLOW, NEWS = .0255, 1.17, .09, .75, .00124, .78
YEAR = 365 * DAY
CROWDS = (.001, .01, .05, .2, 1.0)
MONTH = 30 * DAY


@njit(cache=True)
def _world(steps, seed, size, outside, news, push_until, monthly, fee, price, volume, gross, fees, turned, sizes_out):
    """One history. ``size[kind]``: capital of a kind over the daily volume; results in the same unit. Returns the largest error of the account."""
    np.random.seed(seed)
    n = len(size) * 24
    size = size.copy()
    pos, since, entry = np.zeros(n), np.zeros(n, np.int64), np.zeros(n)
    maker = out_pos = 0.0
    warm = 600
    total = np.zeros(steps + warm + 1)
    p, fade, sigma, usual = 0.0, 0.0, 1e-6, 0.0
    lp = np.zeros(steps + warm + 1)
    worst = 0.0
    month_net = np.zeros(len(size))
    last_flow = 0.0
    step_sigma = SIGMA_DAY / math.sqrt(288)
    for t in range(1, steps + warm + 1):
        orders, bulk, traded = 0.0, 0.0, 0.0
        live = t > warm
        old = lp[t - 1]
        move = old - lp[t - 2] if t > 1 else 0.0
        want_all = np.zeros(n)
        for a in range(8):
            span = SPANS_[a]
            lo, hi = old, old
            mean = old
            if t > span + 1:
                part = lp[t - 1 - span:t - 1]
                lo, hi, mean = part.min(), part.max(), part.mean()
            wide = max(sigma, 1e-7) * math.sqrt(span)
            for kind in range(len(size)):
                for h in range(3):
                    i = kind * 24 + a * 3 + h
                    now, hold = pos[i], HOLDS_[h]
                    want = now
                    if not live or size[kind] == 0:
                        want_all[i] = 0.0
                        continue
                    aged = t - since[i] >= hold
                    if kind == 0:
                        if old > mean + .25 * wide:
                            want = 1.0
                        elif old < mean - .25 * wide:
                            want = -1.0
                    elif kind == 1:
                        if aged:
                            want = 0.0
                        if old > hi:
                            want = 1.0
                        elif old < lo:
                            want = -1.0
                    elif kind == 2:
                        z = (old - mean) / wide * 2
                        if z > 1:
                            want = -1.0
                        elif z < -1:
                            want = 1.0
                        elif now * z >= 0:
                            want = 0.0
                    elif kind == 3:
                        if now != 0 and (abs(old - entry[i]) > .5 * wide):
                            want = 0.0
                        if now == 0 and hi > lo:
                            if old <= lo + .05 * wide:
                                want = 1.0
                            elif old >= hi - .05 * wide:
                                want = -1.0
                    elif kind == 4:
                        want = min(1.0, max(-1.0, -round(5 * (old - mean) / wide) / 5))
                    elif kind == 5:
                        if aged:
                            want = 0.0
                        if usual > 0 and total[t - 1] > 2.5 * usual and last_flow != 0:
                            want = 1.0 if last_flow > 0 else -1.0
                    elif kind == 6:
                        if aged:
                            want = 0.0
                        if abs(move) > 1.5 * sigma:
                            want = -1.0 if move > 0 else 1.0
                    else:
                        if aged:
                            want = 0.0
                        if now == 0 and np.random.random() < 1 / span:
                            want = 1.0 if np.random.random() < .5 else -1.0
                    want_all[i] = want
        for i in range(n):
            d = (want_all[i] - pos[i]) * size[i // 24] / 24
            orders += d
            traded += abs(d)
        foreign = 0.0
        if outside > 0 and (push_until < 0 or t < warm + push_until):
            foreign = np.random.normal() * outside * FLOW
            bulk = outside / 288
        orders += foreign
        jump = 0.0
        if news > 0 and (push_until < 0 or t < warm + push_until):
            jump = news * step_sigma * np.random.standard_t(4) / math.sqrt(2)
        push = Y * SIGMA_DAY * math.copysign(math.sqrt(abs(orders)), orders) if orders != 0 else 0.0
        before_fade = fade
        fade = fade * DECAY + FADING * push
        p_new = old + jump + (1 - FADING) * push + fade - before_fade
        change = math.exp(p_new) / math.exp(old) - 1
        # everybody holds the old position through the move, then trades at the new price
        balance = 0.0
        for i in range(n):
            k = i // 24
            g = pos[i] * size[k] / 24 * change
            f = abs(want_all[i] - pos[i]) * size[k] / 24 * fee
            gross[k] += g
            fees[k] += f
            turned[k] += abs(want_all[i] - pos[i]) * size[k] / 24
            month_net[k] += g - f
            balance += g
            if want_all[i] != pos[i]:
                since[i], entry[i] = t, p_new
                pos[i] = want_all[i]
        gross[len(size)] += out_pos * change                                     # outsiders
        gross[len(size) + 1] += maker * change
        balance += (out_pos + maker) * change
        worst = max(worst, abs(balance))
        fees[len(size)] += abs(foreign) * fee
        turned[len(size)] += abs(foreign)
        fees[len(size) + 1] += abs(orders) * fee * (2.0 / 5.5)
        # positions are worth ``size`` dollars again after each step: what the price added is settled at once, for all alike
        out_pos += foreign
        maker -= orders
        lp[t] = p_new
        total[t] = traded + abs(foreign) + bulk
        usual = total[t] if t == 1 else usual * .99 + .01 * total[t]
        sigma = math.sqrt(sigma ** 2 * .99 + .01 * (p_new - old) ** 2)
        last_flow = orders
        if monthly > 0 and live and (t - warm) % monthly == 0:
            s, earlier = size.sum(), size.copy()
            for k in range(len(size)):
                r = month_net[k] / max(size[k], 1e-12)
                size[k] = max(size[k] * math.exp(min(1.0, max(-1.0, r))), .002 * s)
                month_net[k] = 0
            size *= s / size.sum()
            for i in range(n):                                                   # open positions grow or shrink with the capital: the maker takes the other side
                d = pos[i] * (size[i // 24] - earlier[i // 24]) / 24
                maker -= d
                fees[i // 24] += abs(d) * fee
                turned[i // 24] += abs(d)
            m = (t - warm) // monthly - 1
            if m < len(sizes_out):
                sizes_out[m] = size
    price[:] = lp[warm:warm + len(price)]
    volume[:] = total[warm:warm + len(volume)]
    return worst




def world(steps=YEAR, seed=0, capital=.01, kinds=None, outside=1.0, news=NEWS, push_until=-1, monthly=0, fee=TAKER):
    size = np.zeros(len(KINDS))
    chosen = range(len(KINDS)) if kinds is None else kinds
    size[list(chosen)] = capital / len(list(chosen))
    price, volume = np.zeros(steps), np.zeros(steps)
    k = len(KINDS)
    gross, fees, turned, sizes = np.zeros(k + 2), np.zeros(k + 2), np.zeros(k + 2), np.zeros((max(1, steps // monthly if monthly else 1), k))
    worst = _world(steps, seed, size, outside, news, push_until, monthly, fee, price, volume, gross, fees, turned, sizes)
    return {"price": price, "volume": volume, "gross": gross, "fees": fees, "turned": turned, "sizes": sizes, "error": worst, "capital": size}


def looks(price):
    """How a series looks: daily volatility, tails, memory of the size of moves (one hour and one day later) and of their direction."""
    r = np.diff(price)
    if r.std() < 1e-9:
        return {"daily_volatility": 0.0}
    a = np.abs(r)
    lag = lambda v, k: float(np.corrcoef(v[:-k], v[k:])[0, 1])                   # noqa: E731
    return {"daily_volatility": round(float(r.std() * math.sqrt(DAY)), 4), "kurtosis": round(float(((r - r.mean()) ** 4).mean() / r.var() ** 2), 1), "size_memory_1h": round(lag(a, 12), 3), "size_memory_1d": round(lag(a, DAY), 3),
            "direction_memory": round(lag(r, 1), 3)}


def _mean(v):
    v = v[np.isfinite(v)]
    return round(float(v.mean()), 2) if len(v) else None


def many(runs=12, steps=YEAR // 2, **how):
    """Averages over histories: result of every kind in % of its capital per year, and who took what."""
    got = [world(steps, seed, **how) for seed in range(runs)]
    k, years = len(KINDS), steps / YEAR
    cap = got[0]["capital"]
    share = lambda f: np.array([f(g) for g in got])                              # noqa: E731
    with np.errstate(invalid="ignore", divide="ignore"):
        gross, net = (share(lambda g: f(g)[:k] / cap / years * 100) for f in (lambda g: g["gross"], lambda g: g["gross"] - g["fees"]))
        per = share(lambda g: (g["gross"][:k] / g["turned"][:k] * 2e4))
        cost = share(lambda g: ((g["gross"] - g["fees"])[:k] / g["turned"][:k] * 2e4))
    crowd = share(lambda g: np.array([(g["gross"][:k]).sum(), (g["gross"] - g["fees"])[:k].sum(), g["gross"][k], g["gross"][k + 1], (g["gross"] - g["fees"])[k + 1], g["fees"].sum()]) / cap.sum() / years * 100)
    out = {"kinds": {n: {"gross_year_pct": round(float(gross[:, i].mean()), 1), "net_year_pct": round(float(net[:, i].mean()), 1), "gross_bp_per_trade": _mean(per[:, i]), "net_bp_per_trade": _mean(cost[:, i]),
                         "years_in_profit": round(float((net[:, i] > 0).mean()), 2)} for i, n in enumerate(KINDS) if cap[i] > 0},
           "per_year_pct_of_crowd_capital": dict(zip(("crowd_before_fees", "crowd", "outsiders_before_fees", "maker_before_fees", "maker", "exchange"), np.round(crowd.mean(0), 1).tolist())),
           "crowd_share_of_turnover": round(float(share(lambda g: g["turned"][:k].sum() / max(g["volume"].sum(), 1e-12)).mean()), 4),
           "price": {k_: round(float(np.mean([looks(g["price"]).get(k_, 0) for g in got])), 4) for k_ in ("daily_volatility", "kurtosis", "size_memory_1h", "size_memory_1d", "direction_memory")},
           "account_error": float(max(g["error"] for g in got))}
    last = share(lambda g: np.diff(g["price"][-steps // 4:]).std() * math.sqrt(DAY))
    out["volatility_at_the_end"] = round(float(last.mean()), 5)
    return out


# ------------------------------------------------------------------ the real accounts

def ledger(directory):
    """Per family of our journals, trades closed before 2026: result before and after costs."""
    sealed, out = evaluate.ms(evaluate.HOLDOUT), {}
    for (strategy, version), x in journal_export.load(directory).items():
        ok = np.isfinite(x["gross"]) & np.isfinite(x["net"]) & (x["entry_ms"] < sealed)
        if ok.sum() < 100:
            continue
        g, n = x["gross"][ok], x["net"][ok]
        by = np.bincount(x["variant"][ok], n) / np.maximum(np.bincount(x["variant"][ok]), 1)
        by = by[np.bincount(x["variant"][ok]) >= 100]
        out[f"{strategy} {version}"] = {"trades": int(ok.sum()), "gross_bp": round(float(g.mean() * 1e4), 2), "cost_bp": round(float((g - n).mean() * 1e4), 2), "net_bp": round(float(n.mean() * 1e4), 2),
                                        "variants": len(by), "variants_in_profit": int((by > 0).sum())}
    return out


def takers(directory):
    """All market orders against all resting orders, from rows of ten seconds."""
    from .fluid import Cells
    with np.load(Path(directory) / "fluid-cells.npz") as z:
        c = Cells(z["x"], int(z["start"]))
    dollars = c.volume * c.mid
    out = {"days": round(float(c.ok.sum() / 8640)), "turnover_billion": round(float(dollars[c.ok].sum() / 1e9), 1), "fees_million_per_day": round(float(dollars[c.ok].sum() * (TAKER + MAKER) / 1e6 / (c.ok.sum() / 8640)), 2), "after": {}}
    before = np.r_[0.0, c.mid[:-1]]
    paid = np.where(c.flow > 0, np.maximum(before, c.mid), np.minimum(before, c.mid)) * .5 + (before + c.mid) / 4       # between the middle of the row and its end in the direction of the orders
    for name, k in (("10s", 1), ("1m", 6), ("10m", 60), ("1h", 360), ("4h", 1440), ("1d", 8640)):
        e = np.flatnonzero(c.ok[1:c.n - k] & c.ok[:c.n - k - 1] & c.ok[k + 1:]) + 1
        won = c.flow[e] * (c.mid[e + k] - paid[e])
        day = (c.t[e] // 86_400_000).astype(int)
        total, base = np.bincount(day - day[0], won), np.bincount(day - day[0], dollars[e])
        good = base > 0
        r = total[good] / base[good] * 1e4
        out["after"][name] = {"takers_bp": round(float(total.sum() / base.sum() * 1e4), 3), "t": round(float(r.mean() / r.std() * math.sqrt(len(r))), 1)}
    return out


def crowd(directory):
    """Net position of all families at every hour, how one-sided it is, and what the price does next."""
    m = data.load(directory)
    hours = np.arange(evaluate.ms("2020-04-01"), int(m["t"][-1]), 3_600_000)
    at = np.minimum(np.searchsorted(m["t"], hours), len(m["t"]) - 1)
    price, sealed = np.log(m["o"][at]), evaluate.ms(evaluate.HOLDOUT)
    parts, sided = [], {}
    for (strategy, version), x in journal_export.load(directory).items():
        a, b = (np.searchsorted(hours, x[k], side="right") for k in ("entry_ms", "exit_ms"))
        ok = b > a                                                               # held over at least one full hour; known then
        if ok.sum() < 2000:
            continue
        net, both = (np.cumsum(np.bincount(a[ok], w[ok], len(hours) + 1) - np.bincount(b[ok], w[ok], len(hours) + 1))[:-1] for w in (x["side"].astype("f8"), np.ones(len(a))))
        active = both > 0
        sided[f"{strategy} {version}"] = round(float((np.abs(net[active]) / both[active]).mean()), 3)
        spread = np.sqrt(np.maximum(np.r_[np.zeros(1), np.cumsum(net ** 2)[:-1]] / np.maximum(np.arange(len(net)), 1), 1e-9))
        parts.append(np.where(active, net / np.maximum(spread, 1e-6), 0.0))
    z = np.clip(np.array(parts), -5, 5)
    total = z.mean(0)
    pairs = np.corrcoef(z[:, 8760:])
    out = {"families": len(z), "one_sidedness": sided, "correlation_between_families": round(float(np.nanmean(pairs[np.triu_indices(len(z), 1)])), 3), "cancelled": round(float(1 - (np.abs(z.sum(0)) / np.maximum(np.abs(z).sum(0), 1e-9))[8760:].mean()), 3), "after": {}}
    edges = np.quantile(total[8760:np.searchsorted(hours, evaluate.ms("2023-01-01"))], (.05, .95))
    back = np.r_[np.full(24, np.nan), price[24:] - price[:-24]]
    good = np.isfinite(back) & (np.arange(len(hours)) >= 8760)
    out["follows_last_day"] = round(float(np.corrcoef(total[good], back[good])[0, 1]), 3)
    for name, k in (("1h", 1), ("4h", 4), ("24h", 24)):
        row = {}
        for part, lo, hi in (("before_2026", hours[8760], sealed), ("2026", sealed, hours[-1])):
            e = np.flatnonzero((hours >= lo) & (hours < hi) & (np.arange(len(hours)) < len(hours) - k))
            y = price[e + k] - price[e]
            week = ((hours[e] - hours[0]) // (7 * 86_400_000)).astype(int)
            w = np.bincount(week - week[0], total[e] * (y - y.mean()))
            tail = np.where(total[e] >= edges[1], 1, np.where(total[e] <= edges[0], -1, 0))
            picks, free = [], -1
            for i in np.flatnonzero(tail):
                if e[i] >= free:
                    picks.append(i)
                    free = e[i] + k
            r = -(tail[picks] * y[picks])                                        # against the crowd at its extremes, one position at a time
            row[part] = {"correlation": round(float(np.corrcoef(total[e], y)[0, 1]), 4), "t": round(float(w.mean() / w.std() * math.sqrt(len(w))), 1), "against_trades": len(picks), "against_gross_bp": round(float(r.mean() * 1e4), 2),
                         "against_ci": [round(v * 1e4, 1) for v in stats.ratio_interval(hours[e][picks] // 86_400_000, r)]}
        out["after"][name] = row
    return out


def half_life(turnover_per_day, fee=TAKER):
    """Days until half of the money of a closed group is at the exchange when each dollar is traded so many times a day."""
    return round(math.log(2) / (turnover_per_day * fee), 0)


def real_looks(directory):
    m = data.load(directory)
    keep = m["t"] >= evaluate.ms("2023-01-01")
    return looks(np.log(m["c"][keep][::5]))


def games():
    out = {"still": many(4, outside=0.0, news=0.0, capital=.2, kinds=range(7)), "pushed": many(push_until=DAY, capital=.2)}
    out["one_kind"] = {}
    for i, n in enumerate(KINDS):
        g = many(6, kinds=[i], push_until=DAY, capital=.2)
        out["one_kind"][n] = {**g["kinds"][n], "volatility_at_the_end": g["volatility_at_the_end"], "exchange": g["per_year_pct_of_crowd_capital"]["exchange"]}
    out["real"] = many(24, capital=.01)
    out["crowd"] = {str(c): many(12, capital=c) for c in CROWDS}
    out["free"] = many(24, capital=.01, fee=0.0)
    runs = [world(3 * YEAR, s, capital=.05, monthly=MONTH) for s in range(12)]
    shares = np.mean([g["sizes"] / g["sizes"].sum(1, keepdims=True) for g in runs], 0)
    out["evolution"] = {"months": len(shares), "shares": {n: np.round(shares[[0, 5, 11, 23, -1], i], 3).tolist() for i, n in enumerate(KINDS)}, "at_month": [1, 6, 12, 24, len(shares)],
                        "crowd_net_pct_of_capital_per_year": round(float(np.mean([(g["gross"] - g["fees"])[:len(KINDS)].sum() / .05 / 3 * 100 for g in runs])), 1), "account_error": float(max(g["error"] for g in runs))}
    out["half_life_days"] = {str(t): half_life(t) for t in (1, 5, 20)}
    return out


def run(directory):
    from .books import low_priority
    low_priority()
    out = {"ledger": ledger(directory), "takers": takers(directory), "crowd": crowd(directory), "real_price": real_looks(directory), "games": games()}
    (Path(directory) / "audit-players.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "run":
        raise SystemExit(__doc__)
    run(sys.argv[2])
