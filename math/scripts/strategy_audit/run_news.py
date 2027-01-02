"""The news (``gdelt``, ``news_methods``) through the same runs, checks and journal as ``run_known`` (``news_trading 1.0``), and what news and price have to do with each other.

    python -m strategy_audit.run_news assess <directory> [FRAME ...]
    python -m strategy_audit.run_news patterns|report|publish <directory>
    python -m strategy_audit.run_news study <directory>                   (news-study.json)

STUDY, written before its first run; it describes and chooses nothing:
TURNS    Were there news at the turning points of the price? A turning point is an extreme from which the price went back by 3, 5 or 10 %; it is
         known only afterwards, so this is no signal. Of every line: the share of turns with a burst in the hour around, in the four hours before and in the day
         before, beside the same share at other moments with the same volatility of the day and the same hour of the day (``CONTROLS`` of each).
LEADS    Who is first? Rank correlation between the size of the hourly move and the burst of a line ``k`` hours later (k < 0: earlier), the same for
         the move with its sign and the tone. News that lead would show at k < 0.
WORTH    After the burst: size of the move in the next 1, 4 and 24 hours against hours with the same move before: do news tell of restlessness?
Errors from whole weeks drawn again; p over all questions of a kind together (Benjamini-Hochberg). Until 2026; 2026 is told beside it.
"""
import json
import math
import sys
from pathlib import Path

import numpy as np

from . import data, evaluate, gdelt, news_methods as nm, run_known as rk, stats
from .engine import njit

TURNS, CONTROLS, WEEK, HOUR = (.03, .05, .10), 20, 7 * data.DAY, 3_600_000
SEALED = evaluate.ms(evaluate.HOLDOUT)
AROUND = {"hour_around": (4, 2), "four_hours_before": (16, 0), "day_before": (96, 0)}            # quarters of the window, quarters of it after the moment


@njit(cache=True)
def _turns(h, l, k):
    """Rows and sides (1: a top) of the extremes from which the price went back by the share ``k``."""
    at, way = [], []
    top, low, side = 0, 0, 0
    for i in range(1, len(h)):
        if side >= 0 and h[i] > h[top]:
            top = i
        if side <= 0 and l[i] < l[low]:
            low = i
        if side >= 0 and l[i] <= h[top] * (1 - k) and i > top:
            at.append(top)
            way.append(1)
            side, low = -1, i
        elif side <= 0 and h[i] >= l[low] * (1 + k) and i > low:
            at.append(low)
            way.append(-1)
            side, top = 1, i
    return np.array(at), np.array(way)


def moments_like(m, rows, rng, far=6 * 60):
    """For every row ``CONTROLS`` others with the same hour and the same fifth of the volatility of the day before, hours away from every turn."""
    c = np.log(m["c"][::15])
    move = np.abs(np.diff(c, prepend=c[0]))
    s = np.r_[0, np.cumsum(move)]
    day = np.full(len(c), np.nan)
    day[96:] = s[96:len(c)] - s[:len(c) - 96]
    grade = np.searchsorted(np.nanquantile(day, (.2, .4, .6, .8)), np.nan_to_num(day))
    hour = m["t"][::15] // HOUR % 24
    near = np.zeros(len(c), bool)
    for r in rows // 15:
        near[max(0, r - far // 15):r + far // 15 + 1] = True
    ok = np.isfinite(day) & ~near
    groups = {(g, q): np.flatnonzero(ok & (grade == g) & (hour == q)) for g in range(5) for q in range(24)}
    out = []
    for r in rows // 15:
        pool = groups[int(grade[r]), int(hour[r])]
        out.append(rng.choice(pool, CONTROLS) * 15 if len(pool) >= CONTROLS else np.full(CONTROLS, -1))
    return np.array(out)


def turns(m, table):
    rng, out, listed = np.random.default_rng(20270102), {}, []
    for k in TURNS:
        rows, way = _turns(m["h"], m["l"], k)
        like = moments_like(m, rows, rng)
        t = m["t"][rows]
        old = t < SEALED
        out[str(k)] = {"turns": int(old.sum()), "turns_2026": int((~old).sum()), "lines": {}}
        for line in nm.LINES:
            for name, (quarters, later) in AROUND.items():
                at = lambda when: table.at(line, when + later * gdelt.QUARTER + gdelt.LATE, quarters)[0]                       # noqa: E731
                z, y = at(t), np.where(like >= 0, at(m["t"][np.maximum(like, 0)].ravel()).reshape(like.shape), np.nan)
                hit, usual = np.where(np.isfinite(z), z >= nm.BURST, np.nan), np.nanmean(np.where(np.isfinite(y), y >= nm.BURST, np.nan), 1) if len(y) else np.zeros(0)
                d, ok = hit - usual, np.isfinite(hit) & np.isfinite(usual)
                one = ok & old
                if one.sum() < 20:
                    continue
                lo, hi = stats.ratio_interval(t[one] // WEEK, d[one], confidence=.6827, runs=1000, block=1)
                rate = float(usual[one].mean())                           # never less than the chance of a count: no hit at all has no spread of its own
                se = max((hi - lo) / 2, math.sqrt(rate * (1 - rate) / one.sum()))
                out[str(k)]["lines"][f"{line}|{name}"] = {"with_news": round(float(hit[one].mean()), 4), "usually": round(float(usual[one].mean()), 4), "more": round(float(d[one].mean()), 4), "error": round(float(se), 4),
                                                         "p": math.erfc(abs(d[one].mean() / se) / math.sqrt(2)) if se > 0 else 1.0,
                                                         "in_2026": round(float(d[ok & ~old].mean()), 4) if (ok & ~old).any() else None}
        if k == TURNS[-1]:
            listed = [{"t": int(a), "side": int(b), "price": float(m["h"][r] if b > 0 else m["l"][r])} for a, b, r in zip(t, way, rows)]
    return out, listed


def ranks(v):
    return np.argsort(np.argsort(v, kind="stable"), kind="stable").astype("f8")


def leads(m, table, far=24):
    """Hourly: {line: {size: [correlation at each shift], sign: [...]}} with the error of whole weeks."""
    h = data.resample(m, 60)
    end, r = h["t"] + HOUR, np.log(h["c"] / h["o"])
    keep = end < SEALED
    out = {}
    for line in nm.LINES:
        burst, tone, _ = table.at(line, end + gdelt.LATE, 4)                                                 # the hour itself, written as it was
        out[line] = {}
        for kind, a, b in (("size", np.abs(r), burst), ("sign", r, tone)):
            row = []
            for k in range(-far, far + 1):
                x, y = (a[:-k], b[k:]) if k > 0 else (a[-k:], b[:k]) if k < 0 else (a, b)
                w = (end[:-k] if k > 0 else end[-k:])
                ok = np.isfinite(x) & np.isfinite(y) & (keep[:-k] if k > 0 else keep[-k:])
                if ok.sum() < 1000:
                    row.append(None)
                    continue
                u, v = (q - q.mean() for q in (ranks(x[ok]), ranks(y[ok])))
                prod = u * v / (u.std() * v.std())
                lo, hi = stats.ratio_interval(w[ok] // WEEK, prod, confidence=.6827, runs=300, block=1)
                row.append([k, round(float(prod.mean()), 4), round(float(hi - lo) / 2, 4)])
            out[line][kind] = row
    return out


def worth(m, table):
    """Size of the coming move after a burst less that after hours with the same move and the same volatility."""
    h = data.resample(m, 60)
    c, end = np.log(h["c"]), h["t"] + HOUR
    size = np.abs(c - np.log(h["o"]))
    day = np.r_[np.full(24, np.nan), np.convolve(size, np.ones(24), "valid")[:-1]]
    cell = np.searchsorted(np.nanquantile(size, np.arange(.1, 1, .1)), size) * 10 + np.searchsorted(np.nanquantile(day, np.arange(.1, 1, .1)), np.nan_to_num(day))
    out = {}
    for line in nm.LINES:
        burst = table.at(line, end, 4)[0]
        for k in (1, 4, 24):
            y = np.full(len(c), np.nan)
            y[:-k] = np.abs(c[k:] - c[:-k])
            ok = np.isfinite(y) & np.isfinite(burst) & np.isfinite(day)
            old = ok & (end + k * HOUR < SEALED)
            mean = np.bincount(cell[old], y[old], 100) / np.maximum(np.bincount(cell[old], minlength=100), 1)
            d = y / np.maximum(mean[cell], 1e-9) - 1
            one = old & (burst >= nm.BURST)
            r = rk.mean_and_p(end[one] // WEEK, d[one])
            new = ok & (end >= SEALED) & (burst >= nm.BURST)
            out[f"{line}|{k}h"] = r and {"bursts": int(one.sum()), "larger": round(r[0], 4), "error": round(r[1], 4), "p": r[2], "in_2026": round(float(d[new].mean()), 4) if new.any() else None}
    return out


def adjusted(rows):
    for r, q in zip(rows, stats.benjamini_hochberg([r["p"] for r in rows])):
        r["q"], r["p"] = round(float(q), 4), round(r["p"], 5)


def titles_near(directory, moments, hours=3, most=6):
    """Headlines round the turning points: those of crypto and of the most told events."""
    out, open_ = [], {}
    for one in moments:
        found = []
        for day in sorted({(one["t"] + s * hours * HOUR) // data.DAY for s in (-1, 0, 1)}):
            if day not in open_:
                f = Path(directory) / "news" / f"{np.datetime64(int(day), 'D')}.npz"
                open_[day] = json.loads(str(np.load(f)["titles"])) if f.exists() else []
            found += [q for q in open_[day] if abs(q[0] - one["t"]) <= hours * HOUR]
        out.append({**one, "headlines": [{"t": q[0], "topics": [gdelt.TOPICS[k] for k in q[1]], "tone": q[2], "outlet": q[3], "words": q[4]}
                                         for q in sorted(found, key=lambda q: (1 not in q[1], -q[6]))[:most]]})
    return out


def study(directory):
    sys.stdout.reconfigure(encoding="utf-8")
    m, table = data.load(directory), nm.use(directory)
    at, listed = turns(m, table)
    adjusted([r for v in at.values() for r in v["lines"].values()])
    print("turns done", flush=True)
    after = worth(m, table)
    adjusted([r for r in after.values() if r])
    print("worth done", flush=True)
    out = {"turns": at, "worth": after, "leads": leads(m, table), "points": titles_near(directory, listed), "minutes_until": int(m["t"][-1])}
    (Path(directory) / "news-study.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    for k, v in at.items():
        print(k, v["turns"], "turns;", {a: (r["with_news"], r["usually"], r["q"]) for a, r in v["lines"].items() if r["q"] <= .05})
    print("worth", {a: (r["larger"], r["error"], r["in_2026"]) for a, r in after.items() if r and r["q"] <= .05})
    for line, v in out["leads"].items():
        print(line, {kind: max((q for q in row if q), key=lambda q: abs(q[1]), default=None) for kind, row in v.items()})


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("assess", "patterns", "report", "publish", "study"):
        raise SystemExit(__doc__)
    if sys.argv[1] in ("assess", "patterns"):
        nm.use(sys.argv[2])
    if sys.argv[1] == "study":
        study(sys.argv[2])
    else:
        {"assess": rk.assess, "patterns": rk.patterns, "report": rk.report, "publish": rk.publish}[sys.argv[1]](*sys.argv[2:], suite=rk.NEWS)
