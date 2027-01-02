"""A long and a short at the same time: with take-profit and stop, or without a stop until the exchange liquidates; and hedges.

    python -m strategy_audit.run_pairs assess <directory> [processes]     (audit-pairs.json, pairs-trades.npz)
    python -m strategy_audit.run_pairs publish <directory>                (POSTGRES_DSN; ``hedge_pairs 1.0``)

Everything below was written before any result was looked at.

A PAIR begins every four hours (00, 04 ... UTC), whether or not an earlier one is still open; each is a result of its own.
Each leg is an order of the same size (100 USD); results are fractions of ONE leg. ``ENTRIES``:
* ``MARKET``: both legs at the open of the minute (they cancel each other until one of them closes);
* ``STOP d``: a buy stop ``d`` above and a sell stop ``d`` below the price: whichever way it breaks;
* ``LIMIT d``: a buy ``d`` below and a sell ``d`` above: whichever way it returns. Orders wait four hours, each for itself.
EXITS. Take-profit ``tp`` is a resting order, filled when a minute trades THROUGH it. ``sl``: a stop. ``Nx``: no stop; the leg has
an isolated margin of ``1/N`` of the order and is liquidated when 0.5 % of the order is left: the whole margin is lost.
What is still open after 90 days is closed at the market; at the end of the data it is valued there and counted.
HEDGE: what happens to the rest when the first leg is gone.
* ``BOTH``    nothing: each leg goes to its own end;
* ``EVEN``    after a take-profit the other leg leaves without loss (the pair keeps the profit of the first);
* ``HALF``    after a take-profit the other leg leaves when the pair as a whole has half of that profit;
* ``TRAIL``   the other leg gives up its take-profit and is followed by a stop (at the stop's distance; without one at the take-profit's);
* ``REOPEN``  a leg that took its profit is opened again at once, at most ``REOPENS`` times, until the whole pair has earned ``tp`` net;
  then, or when any leg is lost, everything is closed;
* ``ADD``     a leg that was stopped is replaced by a second order on the side that is winning (only with stops).
WITHIN A MINUTE the stop and the liquidation come before the take-profit. An order that waited cannot win in the minute it was filled.
Costs: market orders 0.055 % and 0.02 % slippage, resting ones 0.02 %; funding at every settlement for every leg.
WHEN: always, or only by what was known before (``WHEN``): volatility, trend, a narrow last day, the session.
CHOICE. A strategy is (entry, stop or liquidation, hedge); distances and WHEN are chosen every half year by the t-value of the weekly results
of pairs that were over a week before. 2026 is sealed: one look with the choice made on everything before it.
"""
from __future__ import annotations

import itertools
import json
import sys
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, stats
from .engine import njit

STRATEGY = ("hedge_pairs", "1.0")
EVERY, LIFE, CAP, REOPENS, MAINTENANCE = 240, 240, 90 * 1440, 20, .005
MARKET, MAKER = engine.COSTS.taker + engine.COSTS.slip_bps / 1e4, engine.COSTS.maker
ENTRIES, HEDGES = ("MARKET", "STOP", "LIMIT"), ("BOTH", "EVEN", "HALF", "TRAIL", "REOPEN", "ADD")
AWAY, TPS, SLS, LEVERAGE = (.002, .005), (.003, .005, .01, .02, .04), (.003, .005, .01, .02), (5, 10, 20, 50, 100)
WHEN = ("ALL", "CALM", "MIDDLE", "WILD", "FLAT", "TREND", "NARROW", "ASIA", "EUROPE", "US")
TP, SL, TIME, END, LIQ, CLOSED = 1, 2, 3, 4, 5, 6      # CLOSED: by the rule of the hedge
WEEK = 7 * data.DAY
STORED = 1_000
CHECKS = ("fill_price", "exit_price", "no_earlier_exit", "margin_is_the_most_lost", "result_adds_up")


def configs():
    """(entry, away, tp, sl, leverage, hedge); sl 0: until liquidation."""
    out = []
    for entry, away in [("MARKET", 0.0), *itertools.product(ENTRIES[1:], AWAY)]:
        for tp, (sl, lev) in itertools.product(TPS, [(s, 0) for s in SLS] + [(0.0, x) for x in LEVERAGE]):
            out += [(entry, away, tp, sl, lev, hedge) for hedge in HEDGES if sl or hedge != "ADD"]
    return out


def label(c):
    entry, away, tp, sl, lev, hedge = c
    return f"{entry}{f'{away * 100:g}' if away else ''}/tp{tp * 100:g}/{f'sl{sl * 100:g}' if sl else f'{lev}x'}/{hedge}"


def name_of(c):
    return f"HP_{c[0]}_{'SL' if c[3] else 'LIQ'}_{c[5]}"


@njit(cache=True)
def _pairs(o, h, l, c, fund, starts, entry, away, tp, sl, lev, hedge, cap, record):
    """Per pair: last row, gross, net, legs, reason of the first exit, legs lost by stop or liquidation. And, when recorded, its legs:
    pair, side, entry row, price, exit row, price, reason, gross, net, entry was at market, first stop, first take-profit."""
    n = len(c)
    out = np.full((len(starts), 6), np.nan)
    legs, count = np.empty((4096 if record else 1, 12)), 0
    size = 2 + REOPENS
    side, state, at = np.zeros(size, np.int64), np.zeros(size, np.int64), np.zeros(size, np.int64)     # state 0 waits, 1 open, 2 over
    px, stop, goal, paid, best = np.zeros(size), np.zeros(size), np.zeros(size), np.zeros(size), np.zeros(size)
    trail, fee, order, stop0, goal0 = np.zeros(size), np.zeros(size), np.zeros(size), np.zeros(size), np.zeros(size)
    for p in range(len(starts)):
        i = starts[p]
        total_gross = total_net = 0.0
        used, opened, lost, first, closing, last = 2, 0, 0, 0, False, i
        fresh = 0                                                            # side of a leg to open at the next open, times 2 when it is an ADD
        for k in range(2):
            side[k], state[k], trail[k], paid[k] = 1 - 2 * k, 0, 0.0, 0.0
            order[k] = o[i] * (1 + side[k] * away * (1 if entry == 1 else -1))
        j = i
        while True:
            if fresh != 0 and used < size and not closing:
                k, s = used, 1 if fresh > 0 else -1
                used += 1
                side[k], state[k], at[k], px[k], trail[k], paid[k], fee[k], best[k] = s, 1, j, o[j], 0.0, 0.0, MARKET, o[j]
                stop[k] = px[k] * (1 - s * (sl if sl > 0 else 1 / lev - MAINTENANCE))
                goal[k] = px[k] * (1 + s * tp)
                stop0[k], goal0[k] = stop[k], goal[k]
                opened += 1
            fresh = 0
            closed, before, change, value = -1, first, -1, 0.0                       # a change of the other leg holds from the next minute
            over = j - i >= cap or j == n - 1
            for k in range(used):
                s = side[k]
                young = False
                if state[k] == 0:
                    if entry == 0:
                        state[k], px[k], fee[k] = 1, o[j], MARKET
                    elif j - i >= LIFE or closing or before > 0 and hedge != 0:
                        state[k] = 2
                        continue
                    elif entry == 1 and ((h[j] if s > 0 else l[j]) - order[k]) * s >= 0:
                        state[k], px[k], fee[k], young = 1, (o[j] if (o[j] - order[k]) * s > 0 else order[k]), MARKET, True
                    elif entry == 2 and ((l[j] if s > 0 else h[j]) - order[k]) * s < 0:
                        state[k], px[k], fee[k], young = 1, order[k], MAKER, True
                    else:
                        continue
                    at[k], best[k] = j, px[k]
                    stop[k] = px[k] * (1 - s * (sl if sl > 0 else 1 / lev - MAINTENANCE))
                    goal[k] = px[k] * (1 + s * tp)
                    stop0[k], goal0[k] = stop[k], goal[k]
                    opened += 1
                if state[k] != 1:
                    continue
                if at[k] < j and fund[j] == fund[j]:
                    paid[k] += s * fund[j] * o[j] / px[k]
                why, price, cost = 0, 0.0, MARKET
                if closing:
                    why, price = 6, o[j]
                elif at[k] < j and (o[j] - stop[k]) * s <= 0:
                    why, price = 2, o[j]
                elif ((l[j] if s > 0 else h[j]) - stop[k]) * s <= 0:
                    why, price = 2, stop[k]
                elif not young and goal[k] == goal[k] and ((h[j] if s > 0 else l[j]) - goal[k]) * s > 0:
                    why, price, cost = 1, goal[k], MAKER
                elif over:
                    why, price = (4 if j == n - 1 else 3), c[j]
                if why == 2 and sl == 0 and trail[k] == 0:
                    why, price = 5, px[k] * (1 - s / lev)
                if why == 0:
                    if trail[k] > 0:
                        best[k] = max(best[k], h[j]) if s > 0 else min(best[k], l[j])
                        x = best[k] * (1 - s * trail[k])
                        if (x - stop[k]) * s > 0:
                            stop[k] = x
                    continue
                gross = (price / px[k] - 1) * s
                net = gross - fee[k] - cost * price / px[k] - paid[k]
                total_gross += gross
                total_net += net
                state[k], last = 2, j
                if first == 0:
                    first = why
                lost += why == 2 or why == 5
                if record:
                    if count == len(legs):
                        legs = np.concatenate((legs, np.empty_like(legs)))
                    legs[count] = np.array([p, s, at[k], px[k], j, price, why, gross, net, fee[k] == MARKET, stop0[k], goal0[k]], np.float64)
                    count += 1
                if closing or over:
                    continue
                other = 1 - k if k < 2 else -1
                alive = other >= 0 and state[other] == 1
                if hedge in (1, 2) and why == 1 and alive:
                    change, value = other, (0.0 if hedge == 1 else -.5) * net      # what the other leg has to bring
                elif hedge == 3 and alive:
                    change = other
                elif hedge == 4:
                    if why == 1:
                        fresh = s
                    else:
                        closed = 1
                elif hedge == 5 and why == 2 and alive and used == 2:
                    fresh = side[other]
            if change >= 0 and state[change] == 1:
                q = change
                if hedge == 3:
                    goal[q], trail[q], best[q] = np.nan, (sl if sl > 0 else tp), c[j]
                    x = best[q] * (1 - side[q] * trail[q])
                    if (x - stop[q]) * side[q] > 0:
                        stop[q] = x
                else:
                    goal[q] = px[q] * (1 + (value + fee[q] + paid[q] + MAKER) / (side[q] - MAKER))
            if hedge == 4 and not closing:
                worth, some = total_net, False
                for k in range(used):
                    if state[k] == 1:
                        some = True
                        worth += (c[j] / px[k] - 1) * side[k] - fee[k] - MARKET * c[j] / px[k] - paid[k]
                if closed > 0 or some and first > 0 and worth >= tp:
                    closing, fresh = True, 0
            j += 1
            if over:
                break
            going = fresh != 0
            for k in range(used):
                going = going or state[k] == 1 or state[k] == 0 and not closing
            if not going:
                break
        if opened:
            out[p, 0], out[p, 1], out[p, 2], out[p, 3], out[p, 4], out[p, 5] = last, total_gross, total_net, opened, first, lost
    return out, legs[:count]


def run(m, starts, config, record=False, cap=CAP):
    entry, away, tp, sl, lev, hedge = config
    return _pairs(m["o"], m["h"], m["l"], m["c"], m["funding"], np.asarray(starts, "i8"), ENTRIES.index(entry), away, tp, sl, float(lev), HEDGES.index(hedge), cap, record)


# ------------------------------------------------------------------ when

def slots(m):
    t = m["t"]
    i = np.flatnonzero(t % (EVERY * data.MIN) == 0)
    return i[i > 30 * 1440]


def masks(m, starts):
    """{WHEN: pairs}, from minutes before the start only."""
    vol, trend = stats.regimes(m)                                                # known at the open of the minute
    day = np.array([m["h"][i - 1440:i].max() / m["l"][i - 1440:i].min() - 1 for i in starts])
    usual = np.array([np.median(day[max(0, k - 180):k]) if k >= 30 else np.nan for k in range(len(day))])        # a month of starts
    hour = m["t"][starts] // 3_600_000 % 24
    return {"ALL": np.ones(len(starts), bool), "CALM": vol[starts] == 0, "MIDDLE": vol[starts] == 1, "WILD": vol[starts] == 2, "FLAT": trend[starts] == 0,
            "TREND": trend[starts] != 0, "NARROW": day < .6 * usual, "ASIA": hour < 8, "EUROPE": hour == 8, "US": (hour >= 12) & (hour < 20)}


# ------------------------------------------------------------------ results

def describe(t, out, keep):
    """Of the pairs ``keep``: in basis points of one leg."""
    k = np.flatnonzero(keep & np.isfinite(out[:, 2]))
    if not len(k):
        return {"trades": 0}
    net, gross = out[k, 2], out[k, 1]
    lo, hi = stats.ratio_interval(t[k] // WEEK, net, block=4)
    year = 1970 + t[k].astype("datetime64[ms]").astype("datetime64[Y]").astype(int)
    b = evaluate._bps
    return {"trades": len(k), "win_rate": round(float((net > 0).mean()), 4), "gross_bps": b(gross.mean()), "net_bps": b(net.mean()), "net_ci": [b(lo), b(hi)], "median_bps": b(np.median(net)),
            "worst_bps": b(net.min()), "total_usd": round(float(net.sum()) * 100, 1), "legs": round(float(out[k, 3].mean()), 2), "lost_legs": round(float(out[k, 5].mean()), 3),
            "both_lost": round(float((out[k, 5] >= 2).mean()), 4), "years": {int(y): [int((year == y).sum()), b(net[year == y].mean())] for y in np.unique(year)}}


def weekly(m, out, over, n):
    """(sum of net, number) by the week in which the pair was over."""
    ok = np.isfinite(out[:, 2])
    w = (m["t"][out[ok, 0].astype("i8")] - m["t"][0]) // WEEK
    return np.stack([np.stack([np.bincount(w[k[ok]], out[ok, 2][k[ok]], n), np.bincount(w[k[ok]], minlength=n)]) for k in over])


def _start(directory):
    global M_, STARTS, WHERE, WEEKS
    from .seconds import low_priority
    low_priority()
    M_ = data.load(directory)
    STARTS = slots(M_)
    WHERE = list(masks(M_, STARTS).values())
    WEEKS = int((M_["t"][-1] - M_["t"][0]) // WEEK) + 1


def _job(config):
    from .seconds import pace
    pace()
    out, _ = run(M_, STARTS, config)
    t = M_["t"][STARTS]
    old = t < evaluate.ms(evaluate.HOLDOUT)
    return out[:, [0, 2]].astype("f8"), weekly(M_, out, WHERE, WEEKS), describe(t, out, old), describe(t, out, ~old)


def best_before(sums, week, least=100):
    """Row with the best t-value of the weekly results before ``week`` (None: nobody has enough pairs)."""
    x, many = sums[:, 0, :week], sums[:, 1, :week].sum(1)
    sd = x.std(1)
    t = np.where((many >= least) & (sd > 0), x.mean(1) / np.where(sd > 0, sd, 1), -np.inf)
    k = int(np.argmax(t))
    return k if np.isfinite(t[k]) else None


def verify(m, legs, config, starts, out, sample=300, seed=1):
    """{check: failures}: recorded legs against slices of the raw minutes; shares no code with the simulation."""
    entry, away, tp, sl, lev, hedge = config
    bad = dict.fromkeys(CHECKS, 0)
    for r in legs[np.random.default_rng(seed).permutation(len(legs))[:sample]]:
        p, s, i, px, j, price, why, gross, net, market, stop, goal = r
        p, i, j, s, why = int(p), int(i), int(j), int(s), int(why)
        hi, lo, eps = m["h"][i:j + 1], m["l"][i:j + 1], 1e-9 * px
        if market and entry != "STOP" or i > starts[p] + LIFE:
            good = px == m["o"][i]
        else:
            good = m["l"][i] - eps <= px <= m["h"][i] + eps
        bad["fill_price"] += not good
        if why == LIQ:
            good = abs(price / px - (1 - s / lev)) < 1e-9 and ((lo[-1] - stop) * s <= eps if s > 0 else (hi[-1] - stop) * s <= eps)
        elif why == CLOSED:
            good = price == m["o"][j]
        elif why in (TIME, END):
            good = price == m["c"][j]
        elif why == TP:                                                           # a minute that opens beyond the order would have paid more
            good = hi[-1] > price - eps if s > 0 else lo[-1] < price + eps
        else:
            good = lo[-1] - eps <= price <= hi[-1] + eps
        bad["exit_price"] += not good
        if hedge == "BOTH":                                                       # the others move their exits
            touched = (lo[:-1] <= stop) if s > 0 else (hi[:-1] >= stop)
            won = (hi[:-1] > goal) if s > 0 else (lo[:-1] < goal)
            won[:1] &= bool(entry == "MARKET")
            bad["no_earlier_exit"] += bool(touched.any() or won.any())
        bad["margin_is_the_most_lost"] += bool(lev and gross < -1 / lev - 1e-9)
        f = np.nansum(m["funding"][i + 1:j + 1] * m["o"][i + 1:j + 1]) * s / px
        fees = (MARKET if market else MAKER) + (MAKER if why == TP else MARKET) * price / px
        bad["result_adds_up"] += abs((price / px - 1) * s - fees - f - net) > 1e-7
    total = np.bincount(legs[:, 0].astype(int), legs[:, 8], len(starts))
    known = np.isfinite(out[:, 2])
    bad["result_adds_up"] += int((np.abs(total[known] - out[known, 2]) > 1e-9).sum())
    return {k: int(v) for k, v in bad.items() if v}


def assess(directory, workers=2):
    from concurrent.futures import ProcessPoolExecutor
    sys.stdout.reconfigure(encoding="utf-8")
    todo = configs()
    _start(directory)
    m, starts, t = M_, STARTS, M_["t"][STARTS]
    where = dict(zip(WHEN, WHERE))
    trials = evaluate.TRIALS + len(todo) * len(WHEN)
    print(len(todo), "settings,", len(WHEN), "conditions,", len(starts), "pairs each", flush=True)
    nets, sums, tables = [], [], []
    with ProcessPoolExecutor(workers, initializer=_start, initargs=(directory,)) as pool:
        for k, (net, w, old, new) in enumerate(pool.map(_job, todo, chunksize=4)):
            nets.append(net)
            sums.append(w)
            tables.append({"config": label(todo[k]), "before": old, "in_2026": new})
            if k % 100 == 99:
                print(k + 1, flush=True)
    sums = np.stack(sums)                                                        # (setting, when, 2, week)
    week_of = lambda ms: int((ms - int(m["t"][0])) // WEEK)                      # noqa: E731
    end, sealed = int(m["t"][-1]) + 1, evaluate.ms(evaluate.HOLDOUT)
    records, rows, keep, bad, checked = [], {}, {}, {}, 0
    for name in dict.fromkeys(name_of(c) for c in todo):
        own = [k for k, c in enumerate(todo) if name_of(c) == name]
        flat = sums[own].reshape(len(own) * len(WHEN), 2, -1)
        pick = lambda v: (own[v // len(WHEN)], WHEN[v % len(WHEN)])              # noqa: E731
        base = next(k for k in own if todo[k][1] in (0.0, .002) and todo[k][2] == .01 and (todo[k][3] == .005 or todo[k][4] == 10))
        folds, value, taken = [], np.full((len(starts), 3), np.nan), []

        def use(v, lo, hi, into):
            k, when = pick(v)
            now = where[when] & (t >= lo) & (t < hi) & np.isfinite(nets[k][:, 1])
            into[now, 0], into[now, 1], into[now, 2] = nets[k][now, 0], nets[k][now, 1], k
            return {"from": str(np.datetime64(lo, "ms").astype("datetime64[D]")), "setting": label(todo[k]), "when": when, "trades": int(now.sum()),
                    "net_bps": evaluate._bps(nets[k][now, 1].mean()) if now.any() else None}
        for lo, hi in evaluate.periods(end):
            v = best_before(flat, week_of(lo) - 1)
            if v is not None:
                folds.append(use(v, lo, hi, value))
        rec = {"strategy": name, "default": dict(tables[base]["before"], setting=label(todo[base])), "default_2026": tables[base]["in_2026"]}

        def told(x, at):
            ok = np.isfinite(x[:, 1]) & at
            net = x[ok, 1]
            if not len(net):
                return {"trades": 0}
            lo_, hi_ = stats.ratio_interval(t[ok] // WEEK, net, block=4)
            return {"trades": len(net), "win_rate": round(float((net > 0).mean()), 4), "net_bps": evaluate._bps(net.mean()), "net_ci": [evaluate._bps(lo_), evaluate._bps(hi_)],
                    "total_usd": round(float(net.sum()) * 100, 1)}
        rec["walk_forward"] = dict(told(value, t < sealed), folds=folds)
        ok = np.isfinite(value[:, 1])
        w = np.bincount((t[ok] - t[0]) // WEEK, value[ok, 1])
        rec["walk_forward"]["dsr"] = round(stats.deflated_sharpe(w[np.flatnonzero(w)[0]:] if w.any() else np.zeros(3), trials), 4)
        last = np.full((len(starts), 3), np.nan)
        v = best_before(flat, week_of(sealed) - 1)
        if v is not None:
            rec["holdout"] = {**use(v, sealed, end, last), **told(last, t >= sealed)}
        f, x = rec["walk_forward"], rec.get("holdout") or {}
        rec["verdict"] = stats.verdict(f["trades"], *(np.nan if q is None else q for q in (f.get("net_ci") or (None, None))), f["dsr"])
        if rec["verdict"] == stats.VERDICTS[0] and not (x.get("net_bps") or 0) > 0:
            rec["verdict"] = stats.VERDICTS[3]
        for role, plan in (("BASE", [(base, np.ones(len(starts), bool))]), ("WF", [(int(k), (value[:, 2] == k) | (last[:, 2] == k)) for k in np.unique(np.r_[value[ok, 2], last[np.isfinite(last[:, 2]), 2]])])):
            for k, which in plan:
                here = np.flatnonzero(which)
                out, legs = run(m, starts[here], todo[k], True)
                for c, count in verify(m, legs, todo[k], starts[here], out).items():
                    bad[f"{name}|{role}:{c}"] = bad.get(f"{name}|{role}:{c}", 0) + count
                checked += min(300, len(legs))
                legs[:, 0] = here[legs[:, 0].astype(int)]
                keep[f"{name}|{role}|{k}"] = legs[legs[:, 0] >= (np.sort(here)[-STORED:][0] if role == "BASE" else 0)]
        records.append(rec)
        rows[name] = [{"config": tables[k]["config"], **{q: tables[k]["before"].get(q) for q in ("trades", "win_rate", "gross_bps", "net_bps", "worst_bps", "total_usd", "legs", "lost_legs", "both_lost")},
                       "sealed_bps": tables[k]["in_2026"].get("net_bps")} for k in own]
        print(f"{name:<22} base n{rec['default']['net_bps']} {rec['default']['net_ci']} win{rec['default']['win_rate']} | wf {f['trades']} n{f.get('net_bps')} {f.get('net_ci')} dsr{f['dsr']}"
              f" | 2026 {x.get('trades')} n{x.get('net_bps')} {x.get('setting')} {x.get('when')} | {rec['verdict']}", flush=True)
    total = sums[..., 0, :week_of(sealed) - 1].sum(-1) / np.maximum(sums[..., 1, :week_of(sealed) - 1].sum(-1), 1)
    after = sums[..., 0, week_of(sealed):].sum(-1) / np.maximum(sums[..., 1, week_of(sealed):].sum(-1), 1)
    enough = (sums[..., 1, :week_of(sealed) - 1].sum(-1) >= 100) & (sums[..., 1, week_of(sealed):].sum(-1) >= 20)
    summary = {"variants": int(enough.sum()), "plus_before": int((enough & (total > 0)).sum()), "plus_both": int((enough & (total > 0) & (after > 0)).sum()),
               "plus_2026": int((enough & (after > 0)).sum()), "median_before_bps": evaluate._bps(np.median(total[enough])), "median_2026_bps": evaluate._bps(np.median(after[enough]))}
    found = {"records": records, "configs": rows, "summary": summary, "tables": tables, "checked": checked, "failed_checks": bad, "minutes_until": int(m["t"][-1])}
    (Path(directory) / "audit-pairs.json").write_text(json.dumps(found, ensure_ascii=False, indent=1), encoding="utf-8")
    np.savez_compressed(Path(directory) / "pairs-trades.npz", starts=t, **keep)
    print(summary, "\n", checked, "legs read again; failed:", bad or "none", "\nverdicts:", {v: sum(r["verdict"] == v for r in records) for v in stats.VERDICTS})


def publish(directory, symbol="BTCUSDT"):
    from .publish_research import NOTIONAL, Store
    found = json.loads((Path(directory) / "audit-pairs.json").read_text(encoding="utf-8"))
    if found["failed_checks"]:
        raise SystemExit("legs failed the second reading: nothing stored")
    m, todo = data.load(directory), configs()
    why_of = {TP: "TP", SL: "SL", TIME: "TIME", END: "END", LIQ: "LIQ", CLOSED: "TIME"}
    with np.load(Path(directory) / "pairs-trades.npz") as z, Store(STRATEGY, symbol, m, replace=True) as store:
        start, told = z["starts"], {}

        def rows():
            for key in z.files:
                if key == "starts":
                    continue
                name, role, k = key.split("|")
                order, seen, free = z[key], {}, {}                               # free: when the first leg of a pair was gone, the rule may move the exits of the other
                for p, j in order[:, [0, 4]].tolist():
                    free[int(p)] = min(free.get(int(p), int(j)), int(j))
                for p, s, i, px, j, price, why, gross, net, market, stop, goal in order.tolist():
                    leg = seen[int(p)] = seen.get(int(p), -1) + 1
                    one = int(start[int(p)] // data.MIN) * 1_000_000 + int(k) * 100 + leg
                    told[one] = {"signal_ms": int(start[int(p)]), "side": int(s), "setting": label(todo[int(k)]), "leg": leg + 1, "why": int(why), "free_ms": int(m["t"][free[int(p)]]), "values": {}, "checks": list(CHECKS)}
                    yield (f"{name}_{role}", one, "4h", "PAIR", px, store.at(i), "LONG" if s > 0 else "SHORT", store.at(i), px, NOTIONAL, goal, stop, store.at(j), price, why_of[int(why)],
                           NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
        store.write(rows())
        store.explain(told.items())
        store.settings(found["records"], found["configs"])


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4) or sys.argv[1] not in ("assess", "publish"):
        raise SystemExit(__doc__)
    {"assess": assess, "publish": publish}[sys.argv[1]](sys.argv[2], *map(int, sys.argv[3:]))
