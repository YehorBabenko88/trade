"""Strategies BUILT from what 441,006 settings showed before 2024, and nothing later (``designed_strategies 1.0``).

    python -m strategy_audit.designed votes   <directory>             (designed-votes.npz: the signals of the members)
    python -m strategy_audit.designed assess  <directory>             (audit-designed.json, designed-trades.npz)
    python -m strategy_audit.designed luck    <directory> LANE LANES  (designed-luck-LANE.json: the whole choice again on signals moved in time)
    python -m strategy_audit.designed store   <directory>             (POSTGRES_DSN: every setting with its trades in ``strategy_every_trade``, the records)
    python -m strategy_audit.designed publish <directory>             (the journal of the chart; not while a lesson reads it)

WHAT WAS LEARNED BEFORE 2024 (the years of the stored accounts up to 2023; written down before this file ran):
4 hours beat 1 hour and everything below it; an exit by the opposite signal beats fixed targets; a stop of ATR beats the stop of the method;
and few families were in profit in nearly ALL of their settings, which one lucky setting cannot do. They are the members of ``BASKETS``.

A BASKET is asked at the close of every 4h bar. Each member says the side of its last signal while that is not older than MEMORY days, else
nothing; the vote is the mean of its members. TEAM is the mean vote of the five baskets.

ENTRY at the open after the close at which the vote reaches NEED, one position at a time. FILTER ``both``; ``trend``: only on the side of the mean
of the last 100 days; ``long``: purchases only. STOP 2, 3 or 5 ATR of the 4h bars. EXIT ``flip``: the vote reaches NEED on the other side; ``zero``: the vote no longer
leans to the side; ``trail``: a close 4 ATR from the best close, or the flip; ``3r``: a target of three stops, or the flip. 100 days at most.

CHOICE. A setting is scored by the t of its weeks before 2024, averaged with its neighbours in need, memory and stop: a plateau, not a peak. At least
``FEWEST`` trades. CHECK: 2024 and 2025, once. 2026 is shown beside it; it chose nothing here, but its results for many of the members had been seen, so it is
not a clean test. PORTFOLIO: the chosen settings of the five baskets on one account. LUCK: all votes moved together by a random time, and
everything chosen again. The usual walk-forward (``evaluate``) stands beside all this.

ADDED AFTER THE FIRST RESULT, and it changed no choice: random entries are held as long as the trades really were (the first version let them run for
the 100 days that a trade may last, which compared trades of days with positions of months); ``capped``: the same chosen settings with the stop never
farther than ``CAP``, so that a position with leverage 10 is closed before it is liquidated.
"""
from __future__ import annotations

import dataclasses
import json
import sys
from itertools import product
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, known as kn, run_known as rk, stats
from .engine import njit

STRATEGY = ("designed_strategies", "1.0")
WIDTH = 240
BASKETS = {"TREND": ("MORE_4H_TREND_TSMOM", "MORE_4H_FILTER_SLOPE", "KNOWN_1D_TREND_DONCHIAN20", "MORE_1D_OSC_COPPOCK", "MORE_1D_OSC_KST"),
           "BURST": ("MORE_1H_VOLATILITY_DUAL_THRUST", "MORE_4H_VOLATILITY_DUAL_THRUST", "KNOWN_4H_DELTA_SERIES", "PA_4H_MARUBOZU_STRUCT"),
           "RATES": ("ECON_4H_RATE2_BREAK", "ECON_4H_RATE10_BREAK", "ECON_4H_REAL_BREAK", "ECON_4H_MACRO_BREAK"),
           "CANDLES": ("PA_4H_H1_BIG", "PA_4H_H2_BIG", "PA_4H_INSIDE_BIG", "PA_4H_KEY_BIG", "PA_4H_THREEBAR_BIG"),
           "CROWD": ("KNOWN_1H_OI_FUNDING_GROWS", "KNOWN_1H_OI_BASIS", "KNOWN_1H_OI_FUNDING")}
NAMES = (*BASKETS, "TEAM")
NEEDS = {k: (.2, .4, .6) for k in BASKETS} | {"TEAM": (.1, .2, .3)}
MEMORY, STOPS = (5, 10, 20), (2, 3, 5)                       # days; ATR
FILTERS, EXITS = ("both", "trend", "long"), ("flip", "zero", "trail", "3r")
MEAN, TRAIL, LONG = 600, 4., 600                             # bars of 4h; ATR; bars
GRID = tuple(product(range(3), range(3), range(3), FILTERS, EXITS))
DEFAULT = (1, 1, 1, "both", "flip")
CHECK, SEALED = evaluate.ms("2024-01-01"), evaluate.ms(evaluate.HOLDOUT)
WEEK, FEWEST, ROLLS = 7 * data.DAY, 30, 100
CAP = .08


def title(name):
    return f"DESIGN_4H_{name}"


def label(name, g):
    return f"{NEEDS[name][g[0]]:g}/{MEMORY[g[1]]}d/{STOPS[g[2]]}atr/{g[3]}/{g[4]}"


# ------------------------------------------------------------------ signals of the members

def votes(directory):
    from . import economy_methods, news_methods
    m = data.load(directory)
    news_methods.use(directory)
    economy_methods.use(directory)
    suites, frames, save = {s.prefix: s for s in rk.SUITES}, {}, {"until": np.array([m["t"][-1]])}
    for name in (n for b in BASKETS.values() for n in b):
        prefix, frame, method = name.split("_", 2)
        x = frames.setdefault(frame, None) or kn.Frame(m, rk.ALL_FRAMES[frame])
        frames[frame] = x
        z = suites[prefix].methods[method](x)
        save[name] = np.stack([x.t[z["i"]] + x.width * data.MIN, z["side"]])
        print(name, len(z["i"]), flush=True)
    np.savez_compressed(Path(directory) / "designed-votes.npz", **save)


def states(events, close, days):
    """Side of the last signal known at each close, 0 when it is older than ``days``."""
    when, side = events
    k = np.searchsorted(when, close, side="right") - 1
    return np.where((k >= 0) & (close - when[np.maximum(k, 0)] <= days * data.DAY), side[np.maximum(k, 0)], 0).astype("f8") if len(when) else np.zeros(len(close))


class Market:
    def __init__(self, directory):
        self.m = data.load(directory)
        self.x = x = kn.Frame(self.m, WIDTH)
        self.close = x.t + WIDTH * data.MIN
        self.mean = np.full(x.n, np.nan)
        s = np.cumsum(np.r_[0, x.c])
        self.mean[MEAN - 1:] = (s[MEAN:] - s[:-MEAN]) / MEAN
        with np.load(Path(directory) / "designed-votes.npz") as z:
            if int(z["until"][0]) != int(self.m["t"][-1]):
                raise SystemExit("votes of other minutes: run votes first")
            each = {(n, d): states(z[n], self.close, d) for b in BASKETS.values() for n in b for d in MEMORY}
        self.votes = {(k, d): np.mean([each[n, d] for n in b], 0) for k, b in BASKETS.items() for d in MEMORY}
        self.votes |= {("TEAM", d): np.mean([self.votes[k, d] for k in BASKETS], 0) for d in MEMORY}


# ------------------------------------------------------------------ trades

@njit(cache=True)
def _leave(v, c, atr, k, side, need, kind, trail):
    """Bar at whose close each trade is told to leave, -1: never."""
    out = np.full(len(k), -1)
    for q in range(len(k)):
        s, best = side[q], c[k[q]]
        for j in range(k[q] + 1, len(c)):
            best = max(best, c[j]) if s > 0 else min(best, c[j])
            if (-s * v[j] >= need or (kind == 1 and s * v[j] <= 1e-9) or (kind == 2 and (best - c[j]) * s >= trail * atr[j])):
                out[q] = j
                break
    return out


def signals(b, v, need, only):
    """Bars and sides at which the vote ``v`` comes to ``need``."""
    x, need = b.x, need - 1e-9
    side = np.where(v >= need, 1, np.where(v <= -need, -1, 0))
    k = np.flatnonzero((side != 0) & (side != np.r_[0, side[:-1]]) & np.isfinite(x.atr) & (x.close_row + 1 < len(b.m["t"])))
    s = side[k]
    if only == "long":
        k, s = k[s > 0], s[s > 0]
    elif only == "trend":
        with np.errstate(invalid="ignore"):
            ok = (x.c[k] - b.mean[k]) * s > 0
        k, s = k[ok], s[ok]
    return k, s


def trade(b, name, g, v=None, cap=None):
    """(Trades, bars of their signals, what ``again`` needs)."""
    x, need = b.x, NEEDS[name][g[0]]
    v = b.votes[name, MEMORY[g[1]]] if v is None else v
    k, s = signals(b, v, need, g[3])
    out = _leave(v, x.c, x.atr, k, s, need - 1e-9, {"zero": 1, "trail": 2}.get(g[4], 0), TRAIL)
    i = x.close_row[k] + 1
    px = b.m["o"][i]
    risk = STOPS[g[2]] * x.atr[k] if cap is None else np.minimum(STOPS[g[2]] * x.atr[k], cap * px)
    stop = np.round(px - s * risk, 1)
    goal = np.round(px + s * 3 * risk, 1) if g[4] == "3r" else np.full(len(k), np.nan)
    leave = np.where(out >= 0, x.close_row[out] + 1, -1)
    leave = np.where(leave < len(b.m["t"]), leave, -1)
    tr = engine.simulate(b.m, i, s, stop, goal, np.full(len(k), LONG * WIDTH), floor=False, exit_at_open=leave)
    return tr, k[tr.signal], leave[tr.signal]


def again(b, tr, k, leave):
    """Every trade read from the raw minutes by other code: {check: failures}."""
    m, i, j, s = b.m, tr.entry, tr.exit, tr.side
    px, c, paid = m["o"][i], engine.COSTS, rk._paid(m)
    bad = {"fill_is_next_open": int((i != b.x.b["i1"][k]).sum()),
           "exit_matches_prices": int(rk._reread(m["o"], m["h"], m["l"], m["c"], i, j, s, tr.reason, tr.gross, px * (1 - s * tr.stop_dist), px * (1 + s * tr.tp_dist), tr.hold, leave))}
    slip = c.slip_bps / 1e4
    fee = c.taker + slip + np.where(tr.reason == engine.TP, c.maker, c.taker + slip) * (1 + s * tr.gross) + s * (paid[j] - paid[i]) / px
    bad["result_adds_up"] = int((np.abs(tr.gross - fee - tr.net) > 1e-9).sum())
    return {a: n for a, n in bad.items() if n}


# ------------------------------------------------------------------ the choice

def t_week(when, net, lo, hi):
    if len(net) < 2:
        return np.nan
    w = np.bincount(((when - lo) // WEEK).astype("i8"), net, int((hi - lo) // WEEK) + 1)
    return float(w.mean() / w.std() * len(w) ** .5) if w.std() > 0 else np.nan


def part(m, tr, lo, hi):
    """Trades entered in [lo, hi); before 2024 they must have ended there too."""
    a, z = m["t"][tr.entry], m["t"][tr.exit]
    k = (a >= lo) & (a < hi) & ((z < hi) | (hi != CHECK))
    return tr.net[k], np.minimum(z[k], hi - 1)


def choose(score):
    """The best mean of a setting and its neighbours. ``score``: {setting: t}; a setting without a score is not chosen, a neighbour without one counts as 0."""
    def plateau(g):
        near = [score[g]]
        for a in range(3):
            for w in (-1, 1):
                q = (*g[:a], g[a] + w, *g[a + 1:])
                if q in score:
                    near.append(score[q] if np.isfinite(score[q]) else 0.)
        return float(np.mean(near))
    can = [g for g in score if np.isfinite(score[g])]
    return max(can, key=plateau) if can else None


def search(b, shift=0, settings=GRID):
    """{strategy: (chosen, {setting: (trades, t before 2024, mean of the check, trades of the check)})} on votes moved by ``shift`` bars."""
    out, start = {}, int(b.m["t"][0])
    for name in NAMES:
        rolled = {d: np.roll(b.votes[name, d], shift) for d in MEMORY}
        rows = {}
        for g in settings:
            tr = trade(b, name, g, rolled[MEMORY[g[1]]])[0]
            net, when = part(b.m, tr, start, CHECK)
            late = part(b.m, tr, CHECK, SEALED)[0]
            rows[g] = tr, t_week(when, net, start, CHECK) if len(net) >= FEWEST else np.nan, float(late.mean()) if len(late) else np.nan, len(late)
        out[name] = choose({g: r[1] for g, r in rows.items()}), rows
    return out


def join(trades):
    """The trades of several strategies in order of entry."""
    q = {f: np.concatenate([getattr(t, f) for t in trades]) for f in trades[0].__dict__}
    order = np.argsort(q["entry"], kind="stable")
    return engine.Trades(**{f: v[order] for f, v in q.items()})


def summary(b, found):
    """What the chosen ones did in the check: the numbers that chance is asked for as well."""
    m, out = b.m, {}
    picked = {n: rows[g][0] for n, (g, rows) in found.items() if g}
    five = [picked[n] for n in BASKETS if n in picked]
    for n, tr in (*picked.items(), *([("PORTFOLIO", join(five))] if five else [])):
        net, when = part(m, tr, CHECK, SEALED)
        late = part(m, tr, SEALED, int(m["t"][-1]) + 1)[0]
        out[n] = {"check": float(net.sum()), "t": t_week(when, net, CHECK, SEALED), "late": float(late.sum())}
    for n, (_, rows) in found.items():
        x = np.array([r[2] for r in rows.values() if r[3] >= 10])
        out[n] = out.get(n, {}) | {"settings_in_profit": float((x > 0).mean()) if len(x) else None}
    return out


def luck(directory, lane=0, lanes=1):
    b, lane, lanes, out = Market(directory), int(lane), int(lanes), []
    shifts = np.random.default_rng(0).integers(180, b.x.n - 180, ROLLS)
    for shift in shifts[lane::lanes]:
        out.append(summary(b, search(b, int(shift))))
        if len(out) % 10 == 0:
            print(len(out), "rolls", flush=True)
    (Path(directory) / f"designed-luck-{lane}.json").write_text(json.dumps(out), encoding="utf-8")


def period(b, tr, lo, hi):
    net, when = part(b.m, tr, lo, hi)
    t = t_week(when, net, lo, hi)
    return {"trades": len(net), "net_bps": round(1e4 * float(net.mean()), 1) if len(net) else None, "won": round(float((net > 0).mean()), 3) if len(net) else None,
            "sum_usdt": round(1000 * float(net.sum()), 1), "t_week": round(t, 2) if np.isfinite(t) else None}


def control(m, tr):
    """Random entries of the same number, sides and stops, held as long as the trades were."""
    return evaluate.control(m, dataclasses.replace(tr, hold=tr.exit - tr.entry + 1), 100)


def most_open(tr):
    """(most positions at once, mean number of them from the first entry to the last exit)."""
    at = np.r_[tr.entry, tr.exit]                                                                  # out at an open and in again at the same open: one position
    order = np.lexsort((np.r_[np.ones(len(tr)), -np.ones(len(tr))], at))
    return int(np.cumsum(np.r_[np.ones(len(tr)), -np.ones(len(tr))][order]).max()), round(float((tr.exit - tr.entry + 1).sum() / (tr.exit.max() - tr.entry.min() + 1)), 2)


def assess(directory):
    from .every_trade import account
    from .run_neural import settings_row
    sys.stdout.reconfigure(encoding="utf-8")
    b = Market(directory)
    m, end = b.m, int(b.m["t"][-1]) + 1
    found, labels, records, configs, save, failed, checked = search(b), stats.regimes(m), [], {}, {}, {}, 0
    spans = {"taught": (int(m["t"][0]), CHECK), "check": (CHECK, SEALED), "in_2026": (SEALED, end)}
    told = summary(b, found)
    trials = evaluate.TRIALS + rk.looks(rk.SUITES[-1]) + len(GRID) * len(NAMES)

    def plan(tr):
        return {"periods": {k: period(b, tr, *v) for k, v in spans.items()}, "open": most_open(tr),
                "account": account(m, tr.entry, tr.exit, tr.side, m["o"][tr.entry], tr.gross, tr.net), "random": control(m, tr), "random_since_check": control(m, tr.take(m["t"][tr.entry] >= CHECK))}
    for name, (g, rows) in found.items():
        for q in GRID:
            tr, k, leave = trade(b, name, q)
            checked += len(tr)
            for c, n in again(b, tr, k, leave).items():
                failed[f"{name}|{label(name, q)}|{c}"] = n
        variants = {label(name, q): r[0] for q, r in rows.items() if len(r[0])}
        rec = evaluate.assess(m, title(name), variants, label(name, DEFAULT), trials, labels, runs=0)
        rec["random_control"] = control(m, variants[label(name, DEFAULT)])
        rec["members"] = list(BASKETS.get(name, BASKETS))
        rec["design"] = {"chosen": label(name, g), **plan(rows[g][0]), "capped": plan(trade(b, name, g, cap=CAP)[0]), "settings_in_profit": told[name]["settings_in_profit"]} if g else None
        records.append(rec)
        configs[title(name)] = [settings_row(m, k, t, SEALED) for k, t in variants.items()]
        if g:
            tr, k, _ = trade(b, name, g)
            save[name] = np.column_stack([tr.entry, tr.exit, tr.side, tr.reason, tr.gross, tr.net, tr.stop_dist, tr.tp_dist, k, b.votes[name, MEMORY[g[1]]][k]]).astype("f8")
        print(evaluate.line(rec), "\n   ", json.dumps(rec["design"]), flush=True)
    everything = join([found[n][1][found[n][0]][0] for n in BASKETS if found[n][0]])
    capped = join([trade(b, n, found[n][0], cap=CAP)[0] for n in BASKETS if found[n][0]])
    out = {"records": records, "configs": configs, "portfolio": plan(everything), "portfolio_capped": plan(capped), "told": told, "checked": checked, "failed_checks": failed, "minutes_until": end - 1,
           "hold": {k: evaluate.buy_and_hold(m, *v) for k, v in spans.items()}}
    np.savez_compressed(Path(directory) / "designed-trades.npz", **save)
    (Path(directory) / "audit-designed.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("PORTFOLIO", json.dumps(out["portfolio"]), "\nCAPPED", json.dumps(out["portfolio_capped"]), "\nhold", out["hold"], "\n", checked, "trades read again, failed:", failed or "none", flush=True)


def chance(directory):
    """Share of the moved worlds that did at least as well in the check, for every chosen strategy."""
    rolls = [r for f in sorted(Path(directory).glob("designed-luck-*.json")) for r in json.loads(f.read_text(encoding="utf-8"))]
    real, out = json.loads((Path(directory) / "audit-designed.json").read_text(encoding="utf-8"))["told"], {"rolls": len(rolls)}
    for n, q in real.items():
        x = [r[n]["check"] for r in rolls if "check" in r.get(n, {})]
        if x and "check" in q:
            out[n] = {"check": round(1000 * q["check"], 1), "luck_mean": round(1000 * float(np.mean(x)), 1), "luck_95": round(1000 * float(np.quantile(x, .95)), 1), "p": round((1 + sum(v >= q["check"] for v in x)) / (1 + len(x)), 3)}
    many = [sum(r.get(n, {}).get("check", 0) > 0 for n in NAMES) for r in rolls]
    out["in_profit"] = {"real": sum(real[n].get("check", 0) > 0 for n in NAMES), "luck_mean": round(float(np.mean(many)), 2)}
    return out


# ------------------------------------------------------------------ the database

def _checked(directory, b):
    found = json.loads((Path(directory) / "audit-designed.json").read_text(encoding="utf-8"))
    if found["failed_checks"] or found["minutes_until"] != int(b.m["t"][-1]):
        raise SystemExit("failed checks or other minutes: nothing stored")
    luck_ = chance(directory)
    for r in found["records"]:
        if r["design"]:
            r["design"]["luck"] = luck_.get(r["strategy"].split("_", 2)[2])
    return found | {"luck": luck_}


def page(found):
    """The record PORTFOLIO: all that one table of a page needs."""
    return {"strategies": [{"key": r["strategy"].split("_", 2)[2], "verdict": r["verdict"], "members": r["members"], "design": r["design"]} for r in found["records"] if r["design"]],
            **{k: found[k] for k in ("portfolio", "portfolio_capped", "luck", "hold", "minutes_until")}}


def store(directory, symbol="BTCUSDT"):
    import os

    import psycopg

    from .every_trade import Book
    b = Market(directory)
    found, book, picked = _checked(directory, b), Book(STRATEGY, b.m, symbol), search(b)
    for name, (g, rows) in picked.items():
        book.write(title(name), "4h", {label(name, q): r[0] for q, r in rows.items()})
    book.write(title("PORTFOLIO"), "4h", {k: join([trade(b, n, picked[n][0], cap=cap)[0] for n in BASKETS if picked[n][0]]) for k, cap in (("chosen", None), ("capped", CAP))})
    with psycopg.connect(os.environ["POSTGRES_DSN"]) as con:
        con.execute("DELETE FROM strategy_config_stats WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s)", (*STRATEGY, symbol))
        rows = [("PORTFOLIO", "*", page(found))] + [(r["strategy"], "*", r) for r in found["records"]] + [(n, x["config"], {k: v for k, v in x.items() if k != "config"}) for n, xs in found["configs"].items() for x in xs]
        con.cursor().executemany("INSERT INTO strategy_config_stats(strategy_id,strategy_version,symbol,name,config,metrics) VALUES(%s,%s,%s,%s,%s,%s)",
                                 [(*STRATEGY, symbol, n, c, json.dumps(v, ensure_ascii=False)) for n, c, v in rows])
    print(book.settings, "settings", book.trades, "trades stored", flush=True)


def publish(directory, symbol="BTCUSDT"):
    from datetime import datetime, timezone

    from .publish_research import NOTIONAL, WHY, Store
    b = Market(directory)
    m, found, told = b.m, _checked(directory, b), {}
    with Store(STRATEGY, symbol, m, replace=True) as s, np.load(Path(directory) / "designed-trades.npz") as z:
        def rows():
            for q, name in enumerate(NAMES):
                chosen = next(r for r in found["records"] if r["strategy"] == title(name))["design"]
                for i, j, w, why, gross, net, sl, tp, k, vote in z[name].tolist() if name in z.files else ():
                    i, j, w, k = int(i), int(j), int(w), int(k)
                    one, px = (q + 1) * 10_000_000 + k, float(m["o"][i])
                    told[one] = {"signal_ms": int(b.close[k]), "side": w, "points": [], "entry": "now", "values": {"vote": round(vote, 3)}, "setting": chosen["chosen"], "checks": ["fill_is_next_open", "exit_matches_prices", "result_adds_up"]}
                    yield (f"{title(name)}_WF", one, "4h", name, px, datetime.fromtimestamp(int(b.x.t[k]) / 1000, timezone.utc), "LONG" if w > 0 else "SHORT", s.at(i), px, NOTIONAL,
                           px * (1 + w * tp) if tp == tp else None, px * (1 - w * sl), s.at(j), px * (1 + w * gross), WHY[int(why)], NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
        s.write(rows())
        s.explain(told.items())
        s.settings([*found["records"], {"strategy": "PORTFOLIO", **page(found)}], found["configs"])


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("votes", "assess", "luck", "chance", "store", "publish"):
        raise SystemExit(__doc__)
    done = {"votes": votes, "assess": assess, "luck": luck, "chance": chance, "store": store, "publish": publish}[sys.argv[1]](*sys.argv[2:])
    if done:
        print(json.dumps(done, indent=1))
