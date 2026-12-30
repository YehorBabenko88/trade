"""Do records from other places foretell the price better than what was there already?

    python -m strategy_audit.run_outside <directory>                    (outside/worth.json)

THE RULE, written before any of it was looked at. Only 2020-2023. Forecast: the mean move of the next 1, 4 and 24 hours over
its spread in the half year before, for every half hour. Model: ridge regression on ranks (``hypothesis_language.places``), penalty
fixed; trained on everything before a quarter less a gap of two days, asked about that quarter, quarters 2021-Q3 to 2023-Q4.
Three sets of words: OLD (single words the engine had, without made ones), NEW (only those of ``outside``), BOTH.

    worth     mean over weeks of forecast x result, both standardised (an information coefficient), with a t-value of the weeks
    gain      the same for BOTH less OLD
Liquidations take days to load (three pages a minute) and are not in this first judgement; that was decided before it was made.
The outside records count as information when the GAIN has a one-sided p below .05 / 3 at any of the three horizons. Whatever comes
out, a trade is judged by the engine's own test with its costs; this only says where to look.
"""
from __future__ import annotations

import json
import sys

import numpy as np

from . import evaluate, hypothesis_language as hl, outside, run_hypotheses as rh

QUARTERS = [f"{y}-{q:02d}-01" for y in (2021, 2022, 2023) for q in (1, 4, 7, 10)][2:] + ["2024-01-01"]
PENALTY, GAP = 3000.0, 2 * 1440 * 60_000


def ridge(x, y, penalty=PENALTY):
    return np.linalg.solve(x.T @ x + penalty * np.eye(x.shape[1]), x.T @ y)


def weekly(score, week):
    """(mean of the weekly means, t-value, one-sided p)."""
    from scipy.stats import t as student
    ok = np.isfinite(score)
    n = np.bincount(week[ok])
    w = np.bincount(week[ok], score[ok])[n > 0] / n[n > 0]
    t = w.mean() / (w.std(ddof=1) / np.sqrt(len(w)))
    return round(float(w.mean()), 4), round(float(t), 2), float(f"{student.sf(t, len(w) - 1):.3g}")


def forecasts(x, y, t):
    """Forecast of each quarter by a model of the time before; NaN elsewhere. Standardised within the quarter by the spread of the past."""
    out = np.full(len(y), np.nan)
    known = np.isfinite(y)
    for a, b in zip(QUARTERS, QUARTERS[1:]):
        past = known & (t < evaluate.ms(a) - GAP)
        now = (t >= evaluate.ms(a)) & (t < evaluate.ms(b))
        w = ridge(x[past], y[past])
        out[now] = x[now] @ w / (x[past] @ w).std()
    return out


def run(directory):
    world = rh.open_world(directory)
    n = world.search
    t = world.t[:n]
    old = {w: v[:n] for w, v in world.lang.atoms.items() if hl.field(w) not in outside.FIELDS and ".a" not in w}
    new = {w: v[:n] for w, v in world.lang.atoms.items() if hl.field(w) in outside.FIELDS}
    matrix = lambda d: np.nan_to_num(np.stack(list(d.values()), 1)).astype("f8")                         # noqa: E731
    sets = {"OLD": matrix(old), "NEW": matrix(new)}
    sets["BOTH"] = np.hstack([sets["OLD"], sets["NEW"]])
    result = {"words": {k: v.shape[1] for k, v in sets.items()}, "known": round(float(np.mean([np.isfinite(v).mean() for v in new.values()])), 3), "horizons": {}}
    for h, hold in enumerate(rh.HOLDS):
        move = (world.net[0, h, :n] - world.net[1, h, :n]) / 2
        step = 48 * 180
        y = np.full(n, np.nan)
        for a in range(step, n, 48 * 30):
            y[a:a + 48 * 30] = move[a:a + 48 * 30] / np.nanstd(move[a - step:a - 48])
        y = np.clip(y, -5, 5)
        f = {k: forecasts(x, y, t) for k, x in sets.items()}
        result["horizons"][str(hold)] = {**{k: weekly(v * y, world.week[:n]) for k, v in f.items()}, "GAIN": weekly((f["BOTH"] - f["OLD"]) * y, world.week[:n])}
    result["informative"] = any(v["GAIN"][2] < .05 / 3 for v in result["horizons"].values())
    (outside.folder(directory) / "worth.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(json.dumps(result, indent=1))
    return result


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    run(sys.argv[1])
