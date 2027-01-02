"""Delta, open interest, Fibonacci, fractals, figures and indicators as simulated strategies, tested like every other one.

    python -m strategy_audit.run_known assess <directory> [FRAME ...]   (known-<frame>.json, known-<frame>-trades.npz)
    python -m strategy_audit.run_known patterns <directory>             (known-patterns.json: what follows a signal; Fibonacci's numbers against others)
    python -m strategy_audit.run_known report <directory>               (audit-known.json and the summary)
    python -m strategy_audit.run_known publish <directory>              (POSTGRES_DSN; ``known_methods 1.0``)

METHODS are the functions of ``known`` and ``known_classic``, each on closed bars of 15m, 1h, 4h and 1d: ``KNOWN_<bars>_<method>``.

ENTRY at the open of a minute: ``now`` after the bar of the signal; ``confirm`` after the next bar, when it closes further in
the direction; ``pullback`` after the first minute of the next ``WAIT`` bars that came back by half an ATR.
STOP ``own``: the method's (else the extreme of the last ten bars) and ``PAD`` ATR; ``atr``: two ATR; at least ``LEAST`` away.
TARGET one, two or three times the distance of the stop; ``own``: the method's; ``flip``: none, out at the open after the
opposite signal, which may enter at that same open. A trade lives ``HOLD`` bars at most, ``flip`` ``LONG``. One position at a time per strategy.

CHOICE. Up to 30 settings per strategy; the one for each half year is chosen on the years before it, 2026 is sealed
(``evaluate``). ``now/own/2r`` is the setting reported for the whole history.

PATTERNS. For every method the move after its signals over 4, 16 and 64 bars, less the ordinary drift of the market, before
2026; 2026 beside it. ``TWINS`` ask whether delta or open interest ADD anything: the same event of the price with and without
their consent. ``numbers`` asks whether 0.382, 0.5, 0.618, 0.786, 1.272, 1.618 and 13, 21, 34, 55 are special: the share of
touches after which the price went one ATR away before one ATR through, against the numbers beside them (``BESIDE``).
Corrected for all of them together (Benjamini-Hochberg). All of this was written before any result was looked at.
"""
from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

import numpy as np

from . import chaos_methods, data, economy_methods, engine, evaluate, known as kn, known_classic, more_methods, news_methods, price_action, stats               # noqa: F401 (known_classic adds its methods)
from .engine import njit

STRATEGY = ("known_methods", "1.0")


class Suite(NamedTuple):
    strategy: tuple
    methods: dict
    prefix: str                                 # of the names in the journal
    file: str                                   # of the results


KNOWN = Suite(STRATEGY, kn.METHODS, "KNOWN", "known")
MORE = Suite(("more_methods", "1.0"), more_methods.METHODS, "MORE", "more")                       # ``run_more``
PRICE = Suite(("price_action", "1.0"), price_action.METHODS, "PA", "price")                       # ``run_price``
NEWS = Suite(("news_trading", "1.0"), news_methods.METHODS, "NEWS", "news")                       # ``run_news``
ECONOMY = Suite(("economy_trading", "1.0"), economy_methods.METHODS, "ECON", "economy")              # ``run_economy``
CHAOS = Suite(("chaos_trading", "1.0"), chaos_methods.METHODS, "CHAOS", "chaos")                  # ``run_chaos``
SUITES = (KNOWN, MORE, PRICE, NEWS, ECONOMY, CHAOS)                                                                     # in the order they ran
FRAMES = {"15M": 15, "1H": 60, "4H": 240, "1D": 1440}
MORE_FRAMES = {"1M": 1, "3M": 3, "5M": 5, "30M": 30}                                        # added on 2 January 2027: the other bars of the chart
ALL_FRAMES = FRAMES | MORE_FRAMES
HOLD, LONG, WAIT, PAD, LEAST = 96, 300, 5, .1, .002
ENTRIES, STOPS, TARGETS = ("now", "confirm", "pullback"), ("own", "atr"), ("1r", "2r", "3r", "own", "flip")
DEFAULT = "now/own/2r"
EXECUTION_REVISION = 3
FEWEST = 30                                                                                       # trades of the default setting
CHECKS = ("signal_before_fill", "fill_is_next_open", "exit_matches_prices", "result_adds_up")
HORIZONS = (4, 16, 64)
BESIDE = {"level": (.03, .04, .05, .06), "count": (2, 3, 4)}


def title(frame, name, suite=KNOWN):
    return f"{suite.prefix}_{frame}_{name}"


def looks(suite):
    """Every look is counted: those of the other bars, and of the suites that ran before."""
    return sum(len(s.methods) for s in SUITES[:SUITES.index(suite) + 1]) * len(ALL_FRAMES) * len(ENTRIES) * len(STOPS) * len(TARGETS)


# ------------------------------------------------------------------ trades

@njit(cache=True)
def _back(h, l, first, until, side, price):
    """The first minute of [first, until) that comes to ``price`` against the trade, or -1."""
    out = np.full(len(first), -1)
    for k in range(len(first)):
        for j in range(first[k], min(len(h), until[k])):
            if (l[j] <= price[k]) if side[k] > 0 else (h[j] >= price[k]):
                out[k] = j
                break
    return out


def decisions(m, x, z, entry):
    """The last minute known at each decision, -1 where the entry never comes."""
    i, s, row = z["i"], z["side"], x.close_row
    if entry == "now":
        return row[i]
    if entry == "confirm":
        q = np.minimum(i + 1, x.n - 1)
        return np.where((q > i) & ((x.c[q] - x.c[i]) * s > 0), row[q], -1)
    first = row[i] + 1
    return _back(m["h"], m["l"], first, first + WAIT * x.width, s, x.c[i] - s * .5 * x.atr[i])


def turning(x, z):
    """Row of the close that brings the next opposite signal (far beyond the data when none comes)."""
    i, s = z["i"], z["side"]
    out = np.full(len(i), 1 << 40)
    for w in (1, -1):
        other = np.unique(i[s == -w])
        mine = np.flatnonzero(s == w)
        k = np.searchsorted(other, i[mine], side="right")
        ok = k < len(other)
        out[mine[ok]] = x.close_row[other[k[ok]]]
    return out


def variants(m, x, z, settings=None):
    """{setting: (Trades, signal index)} for all or selected settings."""
    out, turn = {}, turning(x, z)
    has_goal = np.isfinite(z["goal"]).any()
    for entry in ENTRIES:
        at = decisions(m, x, z, entry)
        k = np.flatnonzero((at >= 0) & (at + 1 < len(m["t"])) & np.isfinite(x.atr[z["i"]]))
        k = k[np.argsort(at[k], kind="stable")]
        i, s, a = at[k] + 1, z["side"][k], x.atr[z["i"][k]]
        px = m["o"][i]
        for kind in STOPS:
            place = z["stop"][k] - s * PAD * a if kind == "own" else px - s * 2 * a
            ok = (px - place) * s > 0                                                                # opened beyond its own stop, or none: no trade
            risk = np.maximum(np.where(ok, (px - place) * s, 0), LEAST * px)
            stop = np.where(ok, np.round(px - s * risk, 1), np.nan)
            for goal in TARGETS:
                setting = f"{entry}/{kind}/{goal}"
                if settings is not None and setting not in settings:
                    continue
                hold, target, sl = np.full(len(k), HOLD * x.width), np.full(len(k), np.nan), stop
                open_exit = None
                if goal == "flip":
                    hold = np.full(len(k), LONG * x.width)
                    open_exit = turn[k] + 1
                    sl = np.where(open_exit > i, stop, np.nan)                        # cancel if the opposite signal is already known
                elif goal == "own":
                    if not has_goal:
                        continue
                    target = np.round(z["goal"][k], 1)
                    sl = np.where((target - px) * s >= LEAST * px, stop, np.nan)
                else:
                    target = np.round(px + s * int(goal[0]) * risk, 1)
                tr = engine.simulate(m, i, s, sl, target, hold, floor=False, exit_at_open=open_exit)
                if len(tr):
                    out[setting] = tr, k[tr.signal]
    return out


@njit(cache=True)
def _reread(o, h, l, c, entry, exit_, side, reason, gross, stop, goal, hold, open_exit=None):
    """Trades whose exit does not follow from the minutes, found by asking each minute, not by walking to an end."""
    bad = 0
    for k in range(len(entry)):
        a, b, s, px = entry[k], exit_[k], side[k], o[entry[k]]
        eps = px * 1e-9
        out = px * (1 + s * gross[k])
        lost, won = -1, -1
        for j in range(b, a - 1, -1):                                                              # backwards: the last found is the first
            if open_exit is not None and j == open_exit[k]:
                if (o[j] - stop[k]) * s <= eps:
                    lost = j
                continue
            if (l[j] <= stop[k] + eps) if s > 0 else (h[j] >= stop[k] - eps):
                lost = j
            if goal[k] == goal[k] and ((h[j] > goal[k] + eps) if s > 0 else (l[j] < goal[k] - eps)):
                won = j
        if reason[k] == 2:
            fine = lost == b and (won < 0 or won == b) and l[b] - eps <= out <= h[b] + eps and (out - stop[k]) * s <= eps
        elif reason[k] == 1:
            fine = lost < 0 and won == b and abs(out - goal[k]) <= 2 * eps
        elif reason[k] == 3:
            at_open = open_exit is not None and b == open_exit[k]
            fine = (lost < 0 and won < 0 and abs(out - (o[b] if at_open else c[b])) <= 2 * eps
                    and (at_open or b - a + 1 == hold[k] or b == len(c) - 1))
        else:
            fine = lost < 0 and won < 0 and abs(out - c[b]) <= 2 * eps
        bad += not fine
    return bad


_PAID = {}


def _paid(m):
    """Funding of one coin summed from the first minute on; kept for the minutes read last, as it is asked once per setting."""
    if _PAID.get("of") is not m["funding"] or _PAID.get("at") is not m["o"]:
        _PAID.update(of=m["funding"], at=m["o"], sum=np.cumsum(np.nan_to_num(m["funding"]) * m["o"]))
    return _PAID["sum"]


def verify(m, x, z, tr, signal, setting, turn=None):
    """Every trade read again from the raw minutes with other code: {check: failures}."""
    i, j, s = tr.entry, tr.exit, tr.side
    px, at = m["o"][i], x.b["i1"][z["i"][signal]]                                                   # the first minute after the bar of the signal
    entry = setting.split("/")[0]
    bad = {"signal_before_fill": int((i < at).sum())}
    if entry == "now":
        bad["fill_is_next_open"] = int((i != at).sum())
    elif entry == "confirm":
        bad["fill_is_next_open"] = int((i != x.b["i1"][z["i"][signal] + 1]).sum())
    else:
        want = x.c[z["i"][signal]] - s * .5 * x.atr[z["i"][signal]]
        bad["fill_is_next_open"] = int((~np.where(s > 0, m["l"][i - 1] <= want, m["h"][i - 1] >= want)).sum())
    open_exit = np.full(len(i), -1, "i8")
    if setting.endswith("/flip"):
        open_exit = (turning(x, z) if turn is None else turn)[signal] + 1
    bad["exit_matches_prices"] = int(_reread(m["o"], m["h"], m["l"], m["c"], i, j, s, tr.reason, tr.gross, px * (1 - s * tr.stop_dist), px * (1 + s * tr.tp_dist), tr.hold, open_exit))
    c, F = engine.COSTS, _paid(m)
    slip = c.slip_bps / 1e4
    fee = c.taker + slip + np.where(tr.reason == engine.TP, c.maker, c.taker + slip) * (1 + s * tr.gross) + s * (F[j] - F[i]) / px
    bad["result_adds_up"] = int((np.abs(tr.gross - fee - tr.net) > 1e-9).sum())
    return {a: b for a, b in bad.items() if b}


def note(file, book, record, configs, failed, checked):
    with open(file, "a", encoding="utf-8") as f:
        f.write(json.dumps({"until": book.until, "record": record, "configs": configs, "failed": failed, "checked": checked}, ensure_ascii=False) + "\n")


def assess(directory, *frames, suite=KNOWN):
    """The bars of ``MORE_FRAMES`` go with all their trades into ``strategy_every_trade`` (POSTGRES_DSN), not into the journal; an interrupted run goes on."""
    from .run_neural import settings_row
    sys.stdout.reconfigure(encoding="utf-8")
    m = data.load(directory)
    labels = stats.regimes(m)
    most = looks(suite)
    for frame in frames or FRAMES:
        x = kn.Frame(m, ALL_FRAMES[frame])
        records, configs, save, failed, checked = [], {}, {}, {}, 0
        book, notes = None, Path(directory) / f"{suite.file}-{frame}.part.jsonl"
        if frame in MORE_FRAMES:
            from .every_trade import Book
            book, told = Book(suite.strategy, m), {}
            if notes.exists():
                told = {q["record"]["strategy"]: q for q in map(json.loads, notes.read_text(encoding="utf-8").splitlines()) if q["until"] == book.until}
        for number, (method, f) in enumerate(suite.methods.items()):
            name = title(frame, method, suite)
            if book and name in told:
                q = told[name]
                records.append(q["record"])
                configs.update({name: q["configs"]} if q["configs"] else {})
                failed, checked = failed | q["failed"], checked + q["checked"]
                continue
            z = f(x)
            v = variants(m, x, z) if len(z["i"]) else {}
            if book:
                book.write(name, frame.lower(), {k: t for k, (t, _) in v.items()})
            if DEFAULT not in v or len(v[DEFAULT][0]) < FEWEST:
                records.append({"strategy": name, "signals": len(z["i"]), "verdict": None})
                if book:
                    note(notes, book, records[-1], [], {}, 0)
                continue
            before = checked
            kept, signal_of = {}, {}
            rec = evaluate.assess(m, name, {k: t for k, (t, _) in v.items()}, DEFAULT, evaluate.TRIALS + most, labels, runs=20, keep=kept)
            turn = turning(x, z)
            for k, (tr, signal) in v.items():
                for c, count in verify(m, x, z, tr, signal, k, turn).items():
                    failed[f"{name}|{k}|{c}"] = count
                checked += len(tr)
                signal_of[k] = dict(zip(tr.entry.tolist(), signal.tolist()))
            rec["signals"] = len(z["i"])
            records.append(rec)
            configs[name] = [settings_row(m, k, t, evaluate.ms(evaluate.HOLDOUT)) for k, (t, _) in v.items()]
            if book:
                note(notes, book, rec, configs[name], {k: c for k, c in failed.items() if k.startswith(name + "|")}, checked - before)
                print(evaluate.line(rec), flush=True)
                continue
            periods = [(evaluate.ms(q["from"]), q["variant"]) for q in (rec.get("walk_forward") or {}).get("folds", [])]
            settings = list(v)
            for role, tr in kept.get(name, {}).items():
                when = m["t"][tr.entry]
                if role == "BASE":
                    used = [DEFAULT] * len(tr)
                elif role == "2026":
                    used = [rec["holdout"]["variant"]] * len(tr)
                else:
                    used = [next(k for lo, k in reversed(periods) if t >= lo) for t in when.tolist()]
                q = np.array([signal_of[u][e] for u, e in zip(used, tr.entry.tolist())], "i8")
                xy = z["points"][q]
                bar = np.nan_to_num(xy[..., 0]).astype("i8")
                shown = np.where(np.isfinite(xy[..., 1]), x.t[np.clip(bar, 0, x.n - 1)], np.nan)
                save[f"{name}|{role}"] = np.column_stack([tr.entry, tr.exit, tr.side, tr.reason, tr.gross, tr.net, tr.stop_dist, tr.tp_dist, x.t[z["i"][q]],
                                                          [settings.index(u) for u in used], q, shown, xy[..., 1]]).astype("f8")
            save[f"{name}|settings"] = np.array(settings)
            print(evaluate.line(rec), flush=True)
        if not book:
            np.savez_compressed(Path(directory) / f"{suite.file}-{frame}-trades.npz", **save)
        out = {"records": records, "configs": configs, "checked": checked, "failed_checks": failed,
               "minutes_until": int(m["t"][-1]), "execution_revision": EXECUTION_REVISION}
        (Path(directory) / f"{suite.file}-{frame}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        print(frame, checked, "trades read again; failed:", failed or "none", flush=True)


# ------------------------------------------------------------------ what follows a signal

def mean_and_p(day, y):
    """Mean of ``y``, its standard error over runs of days, and the two-sided p."""
    if len(y) < 30:
        return None
    lo, hi = stats.ratio_interval(day, y, confidence=.6827, runs=1000)
    mean, se = float(y.mean()), (hi - lo) / 2
    return mean, float(se), math.erfc(abs(mean / se) / math.sqrt(2)) if se > 0 else 1.0


def moves(x, k):
    """Move of the logarithm over the ``k`` bars after each close, less its mean before 2026."""
    y = np.full(x.n, np.nan)
    y[:-k] = np.log(x.c[k:] / x.c[:-k])
    return y - np.nanmean(y[x.t < evaluate.ms(evaluate.HOLDOUT) - k * x.width * data.MIN])


def after(x, z):
    """{bars: move after the signals in their direction, bp}; before 2026 and in 2026."""
    out, sealed = {}, evaluate.ms(evaluate.HOLDOUT)
    for k in HORIZONS:
        y = moves(x, k)[z["i"]] * z["side"]
        t = x.t[z["i"]]
        ok = np.isfinite(y)
        old, new = ok & (t + k * x.width * data.MIN < sealed), ok & (t >= sealed)
        r = mean_and_p(t[old] // data.DAY, y[old])
        out[k] = r and {"signals": int(old.sum()), "bps": round(r[0] * 1e4, 1), "error": round(r[1] * 1e4, 1), "p": r[2], "in_2026": [int(new.sum()), round(float(y[new].mean()) * 1e4, 1) if new.any() else None]}
    return out


def twins(x):
    """{name: (bars, side, whether delta or open interest agrees)} of the same events of the price."""
    up, dn = kn.breakout(x)
    body = x.c - x.o
    out = {}
    with np.errstate(invalid="ignore"):
        for name, u, d, agree in (("BREAK_DELTA", kn.once(up), kn.once(dn), np.where(up, x.cvd > kn.before(kn.highest(x.cvd, 20)), x.cvd < kn.before(kn.lowest(x.cvd, 20)))),
                                  ("BREAK_OI", kn.once(up), kn.once(dn), x.oi_move >= 0),
                                  ("BAR_DELTA", body >= x.atr, body <= -x.atr, x.delta_z * np.sign(body) >= 2),
                                  ("BAR_OI", body >= x.atr, body <= -x.atr, x.oi_move >= 0)):
            i = np.flatnonzero((u | d) & np.isfinite(x.delta_z if "DELTA" in name else x.oi_move))
            out[name] = i, np.where(u[i], 1, -1), np.broadcast_to(agree, x.c.shape)[i]
    tops, lows, w = x.swings
    i, side, agree = [], [], []
    for bars, price, s in ((lows, x.l, 1), (tops, x.h, -1)):                                          # new extreme; s: against it
        a, b = bars[:-1], bars[1:]
        ok = (b - a >= 5) & (b - a <= 60) & ((price[b] - price[a]) * s < 0) & (b + w < x.n)
        a, b = a[ok], b[ok]
        i, side, agree = i + [b + w], side + [np.full(len(b), s)], agree + [(x.cvd[b] - x.cvd[a]) * s > 0]
    out["EXTREME_DELTA"] = tuple(np.concatenate(v) for v in (i, side, agree))
    return out


def added(x):
    """Move with the consent of delta (open interest) less the move without it, by days."""
    out, sealed = {}, evaluate.ms(evaluate.HOLDOUT)
    for name, (i, s, agree) in twins(x).items():
        out[name] = {}
        for k in HORIZONS:
            y = moves(x, k)[i] * s
            ok = np.isfinite(y) & (x.t[i] + k * x.width * data.MIN < sealed)
            a, b = (mean_and_p(x.t[i[ok & g]] // data.DAY, y[ok & g]) for g in (agree, ~agree))
            if a and b:
                gap, se = a[0] - b[0], math.hypot(a[1], b[1])
                out[name][k] = {"with": round(a[0] * 1e4, 1), "without": round(b[0] * 1e4, 1), "difference": round(gap * 1e4, 1), "error": round(se * 1e4, 1), "events": [int((ok & agree).sum()), int((ok & ~agree).sum())],
                                "p": math.erfc(abs(gap / se) / math.sqrt(2)) if se > 0 else 1.0}
    return out


@njit(cache=True)
def _race(h, l, c, atr, i, side, most):
    """1: the price went one ATR in the direction first, 0: against it first (both in one bar: against), -1: neither."""
    out = np.full(len(i), -1)
    for k in range(len(i)):
        s, p, a = side[k], c[i[k]], atr[i[k]]
        for j in range(i[k] + 1, min(len(c), i[k] + 1 + most)):
            if (l[j] <= p - a) if s > 0 else (h[j] >= p + a):
                out[k] = 0
                break
            if (h[j] >= p + a) if s > 0 else (l[j] <= p - a):
                out[k] = 1
                break
    return out


NUMBERS = {"retracement": (kn.retracement, (.382, .5, .618, .786), "level"), "circle": (kn.circle, (.382, .618, 1.0), "level"), "fan": (kn.fan, (.382, .618), "level"),
           "extension": (kn.extension, (1.272, 1.618), "level"), "time": (lambda x, value: kn.time_zone(x, (value,)), (13, 21, 34, 55), "count")}


def numbers(frames):
    """For each construction: the share of turns at Fibonacci's numbers less the share at the numbers beside them, months resampled."""
    sealed, out = evaluate.ms(evaluate.HOLDOUT), {}
    for name, (f, special, kind) in NUMBERS.items():
        wins, total, curve = {}, {}, {}
        months = 1 + int(max(x.t[-1] for x in frames) // (30 * data.DAY))

        def count(value):
            value = round(value, 4)
            if value not in wins:
                won, seen = np.zeros(months), np.zeros(months)
                for x in frames:
                    z = f(x, value)
                    i, s = z["i"], z["side"]
                    ok = np.isfinite(x.atr[i]) & (x.t[i] < sealed)
                    r = _race(x.h, x.l, x.c, x.atr, i[ok], s[ok], 24)
                    mo = x.t[i[ok]] // (30 * data.DAY)
                    won += np.bincount(mo[r == 1], minlength=months)
                    seen += np.bincount(mo[r >= 0], minlength=months)
                wins[value], total[value] = won, seen
                curve[value] = [int(seen.sum()), round(float(won.sum() / max(seen.sum(), 1)), 4)]
            return wins[value], total[value]
        own, near = [sum(q) for q in zip(*(count(v) for v in special))], [sum(q) for q in zip(*(count(v + w * d) for v in special for d in BESIDE[kind] for w in (1, -1)))]
        live = np.flatnonzero(near[1] > 0)
        rng = np.random.default_rng(0)
        pick = live[rng.integers(0, len(live), (2000, len(live)))]
        share = lambda q, k: q[0][k].sum(-1) / np.maximum(q[1][k].sum(-1), 1)                        # noqa: E731
        gap, se = float(share(own, live) - share(near, live)), float((share(own, pick) - share(near, pick)).std())
        out[name] = {"touches": int(own[1].sum()), "turned": round(float(share(own, live)), 4), "beside": round(float(share(near, live)), 4), "difference": round(gap, 4), "error": round(se, 4),
                     "p": math.erfc(abs(gap / se) / math.sqrt(2)) if se > 0 else 1.0, "curve": {str(k): curve[k] for k in sorted(curve)}}
    return out


def patterns(directory, suite=KNOWN):
    m = data.load(directory)
    frames = {k: kn.Frame(m, w) for k, w in FRAMES.items()}
    out = {"after": {title(k, name, suite): after(x, f(x)) for k, x in frames.items() for name, f in suite.methods.items()}, "added": {}, "numbers": {}}
    if suite is KNOWN:
        out.update(added={k: added(x) for k, x in frames.items()}, numbers=numbers([x for k, x in frames.items() if k != "1D"]))
    for rows in filter(None, ([r for v in out["after"].values() for r in v.values() if r], [r for v in out["added"].values() for q in v.values() for r in q.values()], list(out["numbers"].values()))):
        for r, q in zip(rows, stats.benjamini_hochberg([r["p"] for r in rows])):
            r["q"] = round(float(q), 4)
            r["p"] = round(r["p"], 5)
    (Path(directory) / f"{suite.file}-patterns.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("after:", sum(1 for v in out["after"].values() for r in v.values() if r and r["q"] <= .05), "of", sum(1 for v in out["after"].values() for r in v.values() if r), "at q 0.05")
    for name, v in out["after"].items():
        for k, r in v.items():
            if r and r["q"] <= .05:
                print(" ", name, k, r)
    for k, v in out["added"].items():
        for name, q in v.items():
            print(k, name, {h: (r["with"], r["without"], r["difference"], r["error"], r["q"]) for h, r in q.items()})
    for name, r in out["numbers"].items():
        print(name, {k: v for k, v in r.items() if k != "curve"})


# ------------------------------------------------------------------ all bars together

def report(directory, suite=KNOWN):
    sys.stdout.reconfigure(encoding="utf-8")
    parts = {k: json.loads((Path(directory) / f"{suite.file}-{k}.json").read_text(encoding="utf-8")) for k in FRAMES}
    if any(p.get("execution_revision") != EXECUTION_REVISION for p in parts.values()):
        raise SystemExit("replay all frames with the current execution rules before building the report")
    until = {p["minutes_until"] for p in parts.values()}
    if len(until) != 1:
        raise SystemExit("the bars were assessed on different minutes")
    every = [r for p in parts.values() for r in p["records"]]
    records = [r for r in every if r["verdict"]]
    out = {"records": records, "too_few": {r["strategy"]: r["signals"] for r in every if not r["verdict"]}, "configs": {k: v for p in parts.values() for k, v in p["configs"].items()},
           "checked": sum(p["checked"] for p in parts.values()), "failed_checks": {k: v for p in parts.values() for k, v in p["failed_checks"].items()},
           "minutes_until": until.pop(), "execution_revision": EXECUTION_REVISION}
    (Path(directory) / f"audit-{suite.file}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(len(records), "strategies,", sum(len(v) for v in out["configs"].values()), "settings,", out["checked"], "trades read again, failed:", out["failed_checks"] or "none")
    verdicts = {}
    for r in records:
        verdicts[r["verdict"]] = verdicts.get(r["verdict"], 0) + 1
    print(verdicts)
    chosen = [r for r in records if r.get("walk_forward")]
    good = [r for r in chosen if r["walk_forward"]["net_bps"] > 0]
    print(len(chosen), "with a walk-forward;", len(good), "positive in it;", sum((r["walk_forward"]["net_ci"][0] or 0) > 0 for r in good), "with an interval above zero;",
          sum(1 for r in good if (r.get("holdout") or {}).get("trades") and r["holdout"]["net_bps"] > 0), "of the positive ones positive in 2026 too;",
          sum(1 for r in chosen if (r.get("holdout") or {}).get("trades") and r["holdout"]["net_bps"] > 0), "of all")
    for r in sorted(chosen, key=lambda r: -(r["walk_forward"]["net_ci"][0] or -1e9))[:25]:
        print(evaluate.line(r))


# ------------------------------------------------------------------ journal

def publish(directory, symbol="BTCUSDT", suite=KNOWN):
    from .publish_research import NOTIONAL, WHY, Store, number
    m = data.load(directory)
    found = json.loads((Path(directory) / f"audit-{suite.file}.json").read_text(encoding="utf-8"))
    if found.get("execution_revision") != EXECUTION_REVISION:
        raise SystemExit("replay with the current execution rules before publishing")
    if found["failed_checks"] or found["minutes_until"] != int(m["t"][-1]):
        raise SystemExit("failed checks or other minutes: nothing stored")
    order = {r["strategy"]: k for k, r in enumerate(found["records"])}
    with Store(suite.strategy, symbol, m, replace=True) as store:
        told = {}

        def rows():
            for frame, width in FRAMES.items():
                with np.load(Path(directory) / f"{suite.file}-{frame}-trades.npz") as f:
                    for key in f.files:
                        name, role = key.split("|")
                        if role == "settings":
                            continue
                        settings = f[f"{name}|settings"].tolist()
                        for i, j, s, why, gross, net, sl, tp, bar, used, signal, *xy in f[key].tolist():
                            i, j, s, setting = int(i), int(j), int(s), settings[int(used)]
                            entry = ENTRIES.index(setting.split("/")[0])
                            one = (order[name] * len(ENTRIES) + entry + 1) * 10_000_000 + int(signal)
                            px, born = float(m["o"][i]), datetime.fromtimestamp(bar / 1000, timezone.utc)
                            points = [[int(a), number(b, 8)] for a, b in zip(xy[:kn.POINTS], xy[kn.POINTS:]) if a == a]
                            told[one] = {"signal_ms": int(bar) + width * data.MIN, "side": s, "points": points, "entry": ENTRIES[entry], "values": {}, "checks": list(CHECKS)}
                            yield (f"{name}_{'BASE' if role == 'BASE' else 'WF'}", one, frame.lower(), name.split("_")[2], points[-1][1] if points else px, born, "LONG" if s > 0 else "SHORT", store.at(i), px,
                                   NOTIONAL, px * (1 + s * tp) if tp == tp else None, px * (1 - s * sl), store.at(j), px * (1 + s * gross), WHY[int(why)], NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
        store.write(rows())
        store.explain(told.items())
        store.settings(found["records"], found["configs"])


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("assess", "patterns", "report", "publish"):
        raise SystemExit(__doc__)
    {"assess": assess, "patterns": patterns, "report": report, "publish": publish}[sys.argv[1]](*sys.argv[2:])
