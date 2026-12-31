"""Monte Carlo over every strategy of the journal: is it luck, is the entry better than a random moment, and what can the account live through.

    python -m strategy_audit.monte_carlo run <directory>       (monte-carlo.json from journal/*.npz and minutes.npz)
    python -m strategy_audit.market_models publish <directory>   (POSTGRES_DSN; record ``MC_ALL`` of ``market_models 1.0``)

Every variant with at least 100 trades before 2026 in at least 26 weeks. The unit is the week: trades of a week are not independent.

* LUCK. The weekly results after costs, their mean taken away, get a random sign per week, 2000 times; the SAME signs for all strategies in one draw, so what they
  have in common stays in common. ``p`` is how often a strategy without any edge does as well. ``best_of_all``: in each draw the best of
  ALL strategies; only what beats 95 % of those would be remarkable after looking at so many (Westfall and Young's step, White's reality check).
* ENTRY. The same trades (side, length, spacing) are moved together to other times, 300 times, before costs, in units of the volatility known at the
  entry, so that calm and wild days weigh alike. ``entry_p`` is how often random times do as well: a strategy can lose by its costs and still
  enter better than chance, or win only because the market rose. At most the newest 20,000 trades of a variant.
* ACCOUNT. Weeks are drawn again in blocks of four into 2000 possible years. The account holds one unit per position the strategy usually has open at once.
  For leverage 1, 3 and 10: the middle result, the share of years with a loss, the drawdown that one year in twenty exceeds, and the share of years in which half
  of the account is lost on the way.

A position that is open at the end of a week is valued at the price of that moment, and what is open when 2026 begins is closed there. (The first run counted a
trade only when it was closed before 2026. A strategy without a stop closes its winners and keeps its losers, so exactly those strategies came first, with 98 %
of winning trades and no drawdown. Corrected after that run; nothing else was changed.) ``math_hypotheses`` stay out: the journal keeps only those formulas that did
well in the test years, so here they would pass for luck-proof by their choice alone. Falls within a week stay unseen: the real drawdown is not smaller.

2026 chooses nothing: it is only told. The service repeats all of this when a journal has changed (``due``). Written before any result.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path

import numpy as np

from . import data, evaluate, journal_export, stats
from .engine import njit

WEEK = 7 * 86_400_000
LUCK, MOVES, YEARS, LEAST, WEEKS, MANY = 2000, 300, 2000, 100, 26, 20_000
LEVERAGE = (1, 3, 10)
CHOSEN = ("math_hypotheses",)
SHOWN = 25


@njit(cache=True)
def _moved(logp, unit, enter, leave, side, shifts):
    """Mean result of all trades moved by each shift (minutes, round the end) in units of the volatility at the entry."""
    n, out = len(logp), np.zeros(len(shifts))
    for k in range(len(shifts)):
        total, count = 0.0, 0
        for i in range(len(enter)):
            a = (enter[i] + shifts[k]) % n
            b = a + leave[i] - enter[i]
            if b < n and unit[a] > 0:
                total += side[i] * (logp[b] - logp[a]) / unit[a]
                count += 1
        out[k] = total / count if count else 0.0
    return out


@njit(cache=True)
def _years(weekly, starts, leverage, block):
    """``out[year, leverage] = (result, deepest drawdown, lowest account)`` of an account that adds its results (no compounding)."""
    out = np.zeros((len(starts), len(leverage), 3))
    n = len(weekly)
    for y in range(len(starts)):
        for l in range(len(leverage)):
            have = top = low = 1.0
            deep = 0.0
            for s in starts[y]:
                for j in range(block):
                    have += leverage[l] * weekly[(s + j) % n]
                    top = max(top, have)
                    low = min(low, have)
                    deep = max(deep, top - have)
            out[y, l] = np.array([have - 1, deep, low])
    return out


def account(weekly, rng, block=4):
    got = _years(weekly, rng.integers(0, len(weekly), (YEARS, 52 // block)), np.array(LEVERAGE, "f8"), block)
    return {str(l): {"middle_pct": round(100 * float(np.median(got[:, i, 0])), 1), "years_with_loss": round(float((got[:, i, 0] < 0).mean()), 3), "drawdown_95_pct": round(100 * float(np.quantile(got[:, i, 1], .95)), 1),
                     "half_lost": round(float((got[:, i, 2] <= .5).mean()), 3)} for i, l in enumerate(LEVERAGE)}


def at_once(enter, leave):
    """How many positions are open when one is opened: the 95th percentile, at least one."""
    a, b = np.sort(enter), np.sort(leave)
    return max(1.0, float(np.quantile(np.arange(1, len(a) + 1) - np.searchsorted(b, a, side="right"), .95)))


def by_week(first, weeks, enter, leave, side, price, gross, net, prices):
    """(result of every week, net of every trade): open positions are valued at ``prices[k]``, the price at the end of week ``k``; the last one closes all."""
    end = first + weeks * WEEK
    late = leave >= end
    cost = gross - net
    part = np.where(late, (end - enter) / np.maximum(leave - enter, 1), 1.0)
    fees = np.minimum(np.abs(cost), .0012)                                       # the rest is funding, paid for the time the position was held
    value = side * (prices[-1] / price - 1)
    net = np.where(late, value - fees - (cost - fees) * part, net)
    a, b = (enter - first) // WEEK, np.where(late, weeks - 1, (leave - first) // WEEK)
    have = np.cumsum(np.bincount(b, net, weeks))
    # open at the end of the weeks a .. b-1: sum of side * (prices / price - 1)
    held = lambda v: np.cumsum(np.bincount(a, v, weeks + 1) - np.bincount(b, v, weeks + 1))[:weeks]      # noqa: E731
    have = have + prices * held(side / price) - held(side)
    return np.diff(have, prepend=0.0), net


def luck(table, draws=LUCK, seed=0):
    """``table[strategy, week]`` of sums (zero without trades), all over the same weeks. (t, p of each, best t of every draw)."""
    n = table.shape[1]
    root = lambda x: x.mean(1) / np.maximum(x.std(1), 1e-12) * math.sqrt(n)       # noqa: E731
    real = root(table)
    bare = table - table.mean(1, keepdims=True)
    square = np.maximum((bare ** 2).mean(1), 1e-24)
    rng, worse, best = np.random.default_rng(seed), np.zeros(len(table)), []
    for a in range(0, draws, 200):
        signs = rng.integers(0, 2, (n, min(200, draws - a))) * 2.0 - 1
        mean = bare @ signs / n
        t = mean / np.sqrt(np.maximum(square[:, None] - mean ** 2, 1e-24)) * math.sqrt(n)
        worse += (t >= real[:, None]).sum(1)
        best.append(t.max(0))
    return real, (worse + 1) / (draws + 1), np.concatenate(best)


def fingerprint(directory):
    """Changes when a journal has changed."""
    marks = []
    for f in sorted((Path(directory) / "journal").glob("*-*.npz")):
        if ".part" not in f.name:
            with np.load(f) as z:
                marks.append(f"{f.stem}|{z['mark']}")
    return hashlib.sha256(("2|" + "\n".join(marks)).encode()).hexdigest()[:16]


def file_of(directory):
    return Path(directory) / "monte-carlo.json"


def run(directory):
    from .books import low_priority
    from .seconds import pace
    low_priority()
    began, print_ = time.time(), fingerprint(directory)
    m = data.load(directory)
    logp = np.log(m["o"])
    square = np.cumsum(np.r_[0.0, np.diff(logp, prepend=logp[0]) ** 2])
    i = np.arange(len(logp))
    unit = np.sqrt((square[i + 1] - square[np.maximum(i + 1 - 1440, 0)]))
    unit[:1440] = 0
    first, sealed = int(m["t"][0]), evaluate.ms(evaluate.HOLDOUT)
    weeks = int((sealed - first) // WEEK)
    ends = np.exp(logp[np.minimum(np.searchsorted(m["t"], first + WEEK * np.arange(1, weeks + 1)), len(logp) - 1)])
    rows, table, rng = [], [], np.random.default_rng(1)
    shifts = rng.integers(7 * 1440, len(logp) - 7 * 1440, MOVES)
    for (strategy, version), x in journal_export.load(directory).items():
        if strategy in CHOSEN:
            continue
        order = np.argsort(x["variant"], kind="stable")
        of = x["variant"][order]
        for part in np.split(order, np.flatnonzero(np.diff(of)) + 1):
            new = x["entry_ms"][part] >= sealed
            old = part[(x["entry_ms"][part] >= first) & (x["entry_ms"][part] < first + weeks * WEEK) & np.isfinite(x["net"][part]) & np.isfinite(x["gross"][part]) & (x["price"][part] > 0)]
            when = ((x["entry_ms"][old] - first) // WEEK).astype("i8")
            if len(old) < LEAST or len(np.unique(when)) < WEEKS:
                continue
            pace()
            g, leave = x["gross"][old], np.minimum(x["exit_ms"][old], first + weeks * WEEK)
            weekly, net = by_week(first, weeks, x["entry_ms"][old].astype("i8"), x["exit_ms"][old].astype("i8"), x["side"][old].astype("f8"), x["price"][old].astype("f8"), g, x["net"][old], ends)
            many = at_once(x["entry_ms"][old], leave)
            alive = weekly[when.min():]
            row = {"strategy": strategy, "version": version, "name": str(x["variants"][x["variant"][part[0]]]), "trades": len(old), "open_at_the_end": int((x["exit_ms"][old] >= first + weeks * WEEK).sum()), "win_rate": round(float((net > 0).mean()), 4), "net_bps": round(float(net.mean() * 1e4), 2),
                   "gross_bps": round(float(np.nanmean(g) * 1e4), 2) if np.isfinite(g).any() else None, "sealed_trades": int(new.sum()),
                   "sealed_bps": round(float(np.nanmean(x["net"][part[new]]) * 1e4), 2) if new.any() else None, "open_at_once": round(many, 1), "account": account(alive / many, rng)}
            pick = old[-MANY:]
            a = np.searchsorted(m["t"], x["entry_ms"][pick], side="right") - 1
            b = np.minimum(np.searchsorted(m["t"], np.minimum(x["exit_ms"][pick], first + weeks * WEEK), side="right") - 1, len(logp) - 1)
            ok = (a >= 1440) & (b >= a) & np.isfinite(x["gross"][pick]) & (unit[np.maximum(a, 0)] > 0)
            if ok.sum() >= LEAST:
                a, b, side = a[ok].astype("i8"), b[ok].astype("i8"), x["side"][pick][ok].astype("f8")
                worth = np.where(x["exit_ms"][pick][ok] >= first + weeks * WEEK, side * (ends[-1] / x["price"][pick][ok] - 1), x["gross"][pick][ok])
                real = float((worth / unit[a]).mean())
                other = _moved(logp, unit, a, b, side, shifts)
                row |= {"entry": round(real, 4), "entry_random": round(float(other.mean()), 4), "entry_p": round(float(((other >= real).sum() + 1) / (MOVES + 1)), 4)}
            rows.append(row)
            table.append(weekly)
    t, p, best = luck(np.array(table))
    bar = float(np.quantile(best, .95))
    for r, a, b in zip(rows, t, p):
        r |= {"t": round(float(a), 2), "p": round(float(b), 5), "remarkable": bool(a > bar)}
    entry = np.array([r.get("entry_p", np.nan) for r in rows])
    entry = entry[np.isfinite(entry)]
    q = stats.benjamini_hochberg(p)
    rows.sort(key=lambda r: -r["t"])
    out = {"made_ms": int(time.time() * 1000), "fingerprint": print_, "strategies": len(rows), "draws": LUCK, "in_profit": int((np.array([r["net_bps"] for r in rows]) > 0).sum()),
           "lucky_at_1pct": int((p <= .01).sum()), "expected_at_1pct": round(.01 * len(rows), 1), "false_discovery_5pct": int((q <= .05).sum()), "best_t": rows[0]["t"], "best_of_all_middle": round(float(np.median(best)), 2), "best_of_all_95": round(bar, 2), "remarkable": int((t > bar).sum()),
           "entries": len(entry), "entry_better_1pct": int((entry <= .01).sum()), "entry_worse_1pct": int((entry >= .99).sum()), "entry_expected_1pct": round(.01 * len(entry), 1), "rows": rows}
    part = file_of(directory).with_suffix(".part")
    part.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    data.replace(part, file_of(directory))
    print({k: v for k, v in out.items() if k != "rows"}, round(time.time() - began), "s", flush=True)
    for r in rows[:15]:
        print(r["strategy"], r["name"], {k: r.get(k) for k in ("trades", "win_rate", "net_bps", "sealed_bps", "t", "p", "entry_p")}, r["account"]["1"], r["account"]["10"], flush=True)


def due(directory):
    """A journal changed since the last time, and that was at least a day ago (``failed``: the same)."""
    if not (Path(directory) / "journal").exists():
        return False
    file, fail = file_of(directory), file_of(directory).with_suffix(".failed")
    if fail.exists() and time.time() - fail.stat().st_mtime < 86_400:
        return False
    if not file.exists():
        return True
    return time.time() - file.stat().st_mtime > 86_400 and json.loads(file.read_text(encoding="utf-8"))["fingerprint"] != fingerprint(directory)


def step(directory):
    """From the service: a process of its own, so that its memory is freed. True when it did something."""
    import subprocess
    if not due(directory):
        return False
    try:
        subprocess.run([sys.executable, "-m", "strategy_audit.monte_carlo", "run", str(directory)], check=True, timeout=2 * 3600)
        if "POSTGRES_DSN" in os.environ:
            subprocess.run([sys.executable, "-m", "strategy_audit.market_models", "publish", str(directory)], check=True, timeout=1800)
    except (subprocess.SubprocessError, OSError) as exc:
        from . import needs
        file_of(directory).with_suffix(".failed").write_text(dt.datetime.now(dt.timezone.utc).isoformat(), encoding="utf-8")
        needs.fail(directory, "монте-карло", RuntimeError(type(exc).__name__))
    return True


def summary(directory):
    """The record of the page."""
    x = json.loads(file_of(directory).read_text(encoding="utf-8"))
    rows = x.pop("rows")
    keep = lambda r: {k: r.get(k) for k in ("strategy", "version", "name", "trades", "open_at_the_end", "win_rate", "net_bps", "sealed_bps", "sealed_trades", "t", "p", "remarkable", "entry_p")} | {"account": r["account"]}      # noqa: E731
    most = sorted((r for r in rows if r["trades"] >= 300), key=lambda r: -r["win_rate"])[:5]
    return {"strategy": "MC_ALL", "verdict": "контроль", **x, "best": [keep(r) for r in rows[:SHOWN]], "most_wins": [keep(r) for r in most]}


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) != 3 or sys.argv[1] != "run":
        raise SystemExit(__doc__)
    run(sys.argv[2])
