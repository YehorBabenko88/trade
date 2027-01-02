"""Learn which entries from eligible source-journal trades are worth taking.

    python -m strategy_audit.run_learning learn <directory>     (learning.npz, audit-learning.json, learning-trades.npz)
    python -m strategy_audit.run_learning publish <directory>   (POSTGRES_DSN; ``learned_filter 1.0``)
    python -m strategy_audit.run_learning refresh <directory>   (all steps from the export of the journal on, when it changed)

Everything below was written before any result was looked at.

ROWS. All trades of ``journal_export`` (levels, situations, grids, densities, scalps, networks, hypotheses ...), wins and losses.
A strategy counts as a whole: its weight is the same whether it made ten thousand trades or two million.
INPUTS. What was known before the minute of the entry: tape, order book, clusters, candles, derivatives (``run_untouched.Known``, signed
to the trade), the words of the mathematical adapters on hourly bars (``hypothesis_spaces``; the last half hour that was
complete), which strategy it is, its side and the distances to its take-profit and stop. No price, no date.
SINCE 2 JANUARY 2027 (``RECIPE`` 2, written before its first run): also the words of the other places (Binance, Coinbase, forced closings, large traders), of the footprint,
of the news (GDELT), of the economy, and those of the translators the engine made itself (``MORE_WORDS``); all on hourly bars. Before it the learning knew none of them.
A word that is missing for a file's years is unknown, not zero. Another ``RECIPE`` or another set of words teaches anew even when no journal changed.
THE SETTING AND THE STATISTICS (added on 30 December 2026, before its first run). What the same setting of the strategy (its variant) and the strategy
as a whole earned on average in the ``RECORD`` days before the entry, by trades whose 30 days were over by then, drawn towards zero as if by
``DOUBT`` more trades without a result; and how many such trades of the setting there were. Always the results of the kind that is being taught.
``PLAIN``: the same real results without these three inputs, so that one can see what they are worth. Their worth is the difference of the
rank correlation over the folds before 2026; it is reported, and nothing is chosen by it.
HINTS. What the models taught on trades before 2024 leaned on more than those taught on luck did (``SHUFFLED``) goes to the search of the
hypothesis engine (``run_hypotheses``), which sees results to the end of 2023 as well.
TARGET. The trade's own net result (``REAL``), at the latest 30 days after the entry at the market price: a strategy without a stop
closes its winners and keeps its losers, and a trade counts, for teaching as for judging, only when those 30 days are over, however
early it closed. (The first run lacked this and knew which exit a grid order had; it was stopped, never published.) ``MOVING``: the result of the same entry with the moving stop and take-profit
(``run_moving``, the default). ``SHUFFLED``: the results of a strategy exchanged between its weeks: what this method "learns" from luck.
MODEL. Gradient boosting (LightGBM: 200 trees of 63 leaves). For each half year from July 2021 it is taught anew on trades that were
over a week before; the model for 2026 on everything before 2026. 2026 is sealed: reported once, chooses nothing.
RULE. An entry is taken when the forecast is above zero. Of several offers of one strategy in the same minute and direction the
one with the highest forecast is taken once. ``PORTFOLIO_EVERY``: the best offer of all strategies in a minute and direction;
``PORTFOLIO_ONE``: the same with one position at a time. Other bounds (5, 10, 20 bp) are reported as settings, not chosen from.
"""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, hypothesis_spaces as hs, journal_export, run_moving as M, stats
from .engine import njit
from .moving_report import SHORT, bp
from .seconds import pace

STRATEGY = ("learned_filter", "1.0")
SEALED = evaluate.ms(evaluate.HOLDOUT)
FOLDS = [evaluate.ms(f"{y}-{m}-01") for y in range(2021, 2026) for m in ("01", "07")][1:] + [SEALED]
WEEK = 7 * data.DAY
HORIZON = 30 * data.DAY
EXITS_KNOWN_AFTERWARDS = ("grid_baskets",)   # the journal has the exit level of an order only after the exit
# A position built by several resting orders is stored at the mean price of those that were filled LATER: its distances tell how many were.
FILLED_AFTERWARDS = {"second_scalper": "RV_GRID"}
BOUNDS = (0, 5, 10, 20)
KINDS = ("REAL", "MOVING", "PLAIN", "SHUFFLED")
RECORD, DOUBT = 180 * data.DAY, 50
HINTS_UNTIL = evaluate.ms("2024-01-01")
TREES, THREADS, CHUNK = 200, 4, 200_000
PARAMS = {"objective": "regression", "num_leaves": 63, "learning_rate": .05, "min_data_in_leaf": 2000, "feature_fraction": .5, "bagging_fraction": .3, "bagging_freq": 1,
          "lambda_l2": 10.0, "max_bin": 63, "num_threads": THREADS, "verbosity": -1, "seed": 20261230, "deterministic": True, "force_row_wise": True}
STORED = 5_000                       # trades per strategy on the page; the results use all
PAST = ("setting_past_bp", "setting_past_trades", "strategy_past_bp")
OWN = ("strategy", "side", "take_profit_bp", "stop_bp", *PAST)
RECIPE = 3
MORE_WORDS = ("hypotheses/made-atoms.npz", "outside/atoms.npz", "footprint-atoms.npz", "news-atoms.npz", "economy-atoms.npz")
WITHOUT_FUNDING = ("legacy_grid", "volatility_harvest", "poc_reversion")     # these journals never counted it
FOUND_BEFORE = {"math_hypotheses": HINTS_UNTIL}


# ------------------------------------------------------------------ inputs

def spoken(directory):
    """[(file, its words that are taught, their rows)]: mathematics first, then ``MORE_WORDS`` as far as they are there."""
    out = []
    for name in ("hypotheses/atoms.npz", *MORE_WORDS):
        file = Path(directory) / name
        if file.exists():
            with np.load(file) as f:
                names = f["words"].tolist()
            pick = [k for k, w in enumerate(names) if w.endswith("@60") and (name in MORE_WORDS or w.split(".")[0] in hs.SPACES)]
            out.append((file, [names[k].split("@")[0] for k in pick], pick))
    return out


def words(directory, t):
    """The words on hourly bars at the last moment not later than ``t`` (at most an hour old)."""
    with np.load(Path(directory) / "minutes.npz") as f:
        minutes = f["t"]
    plan = spoken(directory)
    out, names = np.empty((len(t), sum(len(p) for _, _, p in plan)), "f4"), []
    for file, some, pick in plan:
        with np.load(file) as f:
            when, atoms = minutes[f["fill"]], f["atoms"]
        k = np.searchsorted(when, t, side="right") - 1
        ok, k = (k >= 0) & (t - when[np.maximum(k, 0)] <= 3_600_000), np.maximum(k, 0)
        for q in pick:                                                           # one by one: millions of moments
            out[:, len(names) + pick.index(q)] = np.where(ok, atoms[q][k], np.nan)
        names += some
    return names, out


def recipe(directory):
    """What the lesson is made of, apart from the trades. Words that the engine itself makes every day do not call for a new lesson."""
    return [RECIPE, sorted({w.split(".")[0] for file, some, _ in spoken(directory) if file.name != "made-atoms.npz" for w in some})]


def known(directory, m, fill, side):
    from .run_neural import known_of
    all_, _ = known_of(m, directory)
    parts, names = [], None
    for a in range(0, len(fill), CHUNK):
        pace()
        f, s = fill[a:a + CHUNK], side[a:a + CHUNK]
        x = all_.at(f, s, m["c"][f - 1], f, np.zeros(len(f)), np.zeros(len(f)))
        names = [k for k in x if k not in ("age_h", "density", "volume_of_target_x", "distance")]
        parts.append(np.column_stack([x[k] for k in names]).astype("f4"))
    return names, np.concatenate(parts)


def at_horizon(m, j, funded=True):
    """Exit, results and reason of the trades; those longer than the horizon valued at the market, with the fees and the funding up to then."""
    end = j["entry_ms"] + HORIZON
    long = j["exit_ms"] > end
    at = lambda t: np.clip(np.searchsorted(m["t"], t, side="right") - 1, 0, len(m["t"]) - 1)             # noqa: E731
    k = at(end - 1)
    gross = j["side"] * (m["c"][k] / j["price"] - 1)
    taker = engine.COSTS.taker + engine.COSTS.slip_bps / 1e4
    paid = taker * (1 + m["c"][k] / j["price"])   # model a market round trip at the horizon
    if funded:
        settled = np.cumsum(np.nan_to_num(m["funding"]) * m["o"])
        paid += j["side"] * (settled[k] - settled[at(j["entry_ms"])]) / j["price"]
    return (np.where(long, end, j["exit_ms"]), np.where(long, gross, j["gross"]), np.where(long, gross - paid, j["net"]),
            np.where(long, journal_export.REASONS.index("TIME"), j["reason"]))


def past(group, enter, over, y):
    """For every trade the mean result (drawn towards zero) and the number of the trades of its group that were over in the ``RECORD`` before it."""
    mean, many = np.zeros(len(y)), np.zeros(len(y))
    good = np.isfinite(y)
    order = np.argsort(group, kind="stable")
    for k in np.split(order, np.flatnonzero(np.diff(group[order])) + 1):
        done = k[good[k]]
        done = done[np.argsort(over[done], kind="stable")]
        total, t = np.r_[0, np.cumsum(np.clip(y[done], -.05, .05))], over[done]
        a, b = np.searchsorted(t, enter[k] - RECORD), np.searchsorted(t, enter[k])         # over strictly before the entry
        mean[k], many[k] = (total[b] - total[a]) / (b - a + DOUBT), b - a
    return mean, many


def with_past(own, x, enter, over, y):
    """The table's own columns with ``PAST`` for these results."""
    setting, whole = past((x[:, 0] * 100_000 + x[:, 1]).astype("i8"), enter, over, y), past(x[:, 0].astype("i8"), enter, over, y)
    return np.column_stack([own, setting[0] * 1e4, np.log1p(setting[1]), whole[0] * 1e4]).astype("f4")


def distances(strategy, j):
    """Take-profit and stop in bp from the entry, not known (NaN) where the journal could only know them after the entry."""
    away = lambda v: np.clip(np.abs(v / j["price"] - 1) * 1e4, 0, 5000)          # noqa: E731
    late = np.full(len(j["price"]), strategy in EXITS_KNOWN_AFTERWARDS)
    if strategy in FILLED_AFTERWARDS:
        late |= np.array([v.startswith(FILLED_AFTERWARDS[strategy]) for v in j["variants"].tolist()])[j["variant"]]
    return tuple(np.where(late, np.nan, away(j[k])) for k in ("tp", "sl"))


def rows_of(directory, m, coverage=None):
    """All trades: strategy, variant, minute row, side, entry and exit time, results; and the distinct (minute, side) they share."""
    journal = journal_export.load(directory)
    with np.load(Path(directory) / "moving.npz") as f:
        ladder, over = f["net"][:, M.DEFAULT], m["t"][f["leave"][:, M.DEFAULT]] + data.MIN
        back = {k[2:]: f[k] for k in f.files if k.startswith("b_")}
    out, names, variants = [], [], []
    for (a, b), j in journal.items():
        fill = np.searchsorted(m["t"], j["entry_ms"] // data.MIN * data.MIN)
        ok = (fill < len(m["t"])) & (fill > 1440) & np.isfinite(j["net"]) & (j["exit_ms"] >= j["entry_ms"])
        fill = np.minimum(fill, len(m["t"]) - 1)
        ok &= m["t"][fill] == j["entry_ms"] // data.MIN * data.MIN
        # A journal's synthetic end of data is not a completed label unless
        # the full valuation horizon was observable.
        unfinished = (j["reason"] == journal_export.REASONS.index("END")) & (j["exit_ms"] <= j["entry_ms"] + HORIZON)
        selected_later = j["entry_ms"] < FOUND_BEFORE.get(a, 0)
        if coverage is not None:
            coverage.append({"strategy": a, "version": b, "exported": len(fill),
                             "eligible": int((ok & ~unfinished & ~selected_later).sum()), "unfinished": int((ok & unfinished).sum()),
                             "selected_later": int((ok & ~unfinished & selected_later).sum()),
                             "without_matched_history_or_result": int((~ok).sum())})
        ok &= ~unfinished & ~selected_later
        q = back.get(f"{a}-{b}")
        moving, until = np.full(len(fill), np.nan), j["exit_ms"].astype("f8")
        if q is not None and len(q) == len(fill):
            moving, until = np.where(q >= 0, ladder[np.maximum(q, 0)], np.nan), np.where(q >= 0, over[np.maximum(q, 0)], until)
        tp, sl = distances(a, j)
        leave, gross, net, reason = at_horizon(m, j, a not in WITHOUT_FUNDING)
        out.append(np.column_stack([np.full(len(fill), len(names)), j["variant"], fill, j["side"], j["entry_ms"], leave, net, moving, tp, sl,
                                    j["id"], j["price"], gross, reason, until])[ok])
        names.append((a, b))
        variants.append(j["variants"].tolist())
    x = np.concatenate(out)
    x = x[np.argsort(x[:, 4], kind="stable")]
    key = x[:, 2].astype("i8") * 2 + (x[:, 3] > 0)
    one, at = np.unique(key, return_inverse=True)
    return x, names, variants, one // 2, np.where(one % 2 == 1, 1, -1), at.ravel().astype("i4")


class Table:
    """Rows of the model without ever holding all of them: the inputs of a minute are shared by many trades."""

    def __init__(self, features, at, own):
        self.features, self.at, self.own = features, at, own

    def __len__(self):
        return len(self.at)

    def take(self, rows):
        return np.concatenate([self.features[self.at[rows]], self.own[rows]], axis=1).astype("f8")


# ------------------------------------------------------------------ teaching

def exchanged(y, strategy, rng):
    """Results of each strategy moved along its time: the same results, the same clusters, no connection with the inputs."""
    out = np.full(len(y), np.nan)
    for s in np.unique(strategy):
        k = np.flatnonzero(strategy == s)
        out[k] = np.roll(y[k], int(rng.integers(len(k) // 4, max(len(k) // 4 + 1, 3 * len(k) // 4))))
    return out


def teach(table, y, enter, leave, weight, names, log=print, folds=FOLDS, trees=TREES, params=PARAMS, early=None, memory=None, shuffle=False, balance=None):
    """Forecasts for every row from the first fold on, from models that saw only trades whose horizon was over a week before.

    ``early``: an array to which the gains of the models taught before ``HINTS_UNTIL`` are added.
    ``memory``: a directory where the model of every fold is kept, so that an interrupted calculation goes on where it stopped."""
    import lightgbm as lgb

    class Rows(lgb.Sequence):
        batch_size = 50_000

        def __init__(self, selection):
            self.selection = selection

        def __getitem__(self, k):
            if isinstance(k, slice):
                return table.take(self.selection[k])
            many = np.atleast_1d(self.selection[k])
            return table.take(many) if np.ndim(k) else table.take(many)[0]

        def __len__(self):
            return len(self.selection)
    good = np.isfinite(y)
    over = np.maximum(leave, enter + HORIZON)                                    # early exits alone would be the winners
    kept = None
    if memory is not None:
        kept = Path(memory) / fingerprint(table, y, enter, leave, weight, names, params, trees, folds, lgb.__version__, RECIPE, shuffle, balance)
        kept.mkdir(parents=True, exist_ok=True)
    out, report, gain, last = np.full(len(y), np.nan, "f4"), [], np.zeros(len(names)), None
    for a, b in zip(folds, [*folds[1:], 2 ** 62]):
        train = np.flatnonzero(good & (over < a - WEEK))
        now = np.flatnonzero((enter >= a) & (enter < b))
        if len(train) < 5000 or not len(now):
            continue
        model = kept and kept / f"{int(a)}.txt"
        if model and model.exists():
            last = lgb.Booster(model_file=str(model))
        else:
            group = table.own[train, 0].astype("i4")
            fold_weights = weight[train] if balance is None else 1 / np.maximum(np.bincount(group)[group], balance[0]) ** balance[1]
            outcomes = y[train]
            if shuffle:
                outcomes = exchanged(outcomes, group, np.random.default_rng(7))
            lo, hi = np.quantile(outcomes, (.005, .995))
            target = np.clip(outcomes, lo, hi) * 100
            dataset = lgb.Dataset(Rows(train), label=target, weight=fold_weights / fold_weights.mean(),
                                  feature_name=names, categorical_feature=["strategy"], params=params).construct()
            last = lgb.train(params, dataset, trees, callbacks=[lambda _: pace()])
            last.free_dataset()
            if model:
                part = model.with_suffix(".part")
                last.save_model(str(part))
                data.replace(part, model)
                last = lgb.Booster(model_file=str(model))                        # the same model whether it was interrupted or not
        for k in range(0, len(now), CHUNK):
            pace()
            out[now[k:k + CHUNK]] = last.predict(table.take(now[k:k + CHUNK]), num_threads=THREADS)
        gain += last.feature_importance("gain")
        if early is not None and a <= HINTS_UNTIL:
            early += last.feature_importance("gain")
        ok = now[good[now]]
        report.append({"from": str(np.datetime64(int(a), "ms"))[:10], "taught_on": len(train), "trades": len(ok), "rank_correlation": round(rank_correlation(out[ok], y[ok], weight[ok]), 4) if len(ok) else None,
                       "taken_net_bps": bp(np.average(y[ok][out[ok] > 0], weights=weight[ok][out[ok] > 0])) if (out[ok] > 0).any() else None, "all_net_bps": bp(np.average(y[ok], weights=weight[ok])),
                       "taken_share": round(float(np.average(out[ok] > 0, weights=weight[ok])), 4) if len(ok) else None})
        log(json.dumps(report[-1]), flush=True)
    return out / 100, report, gain, last


def fingerprint(table, *parts):
    """Everything a model depends on: other trades, inputs or settings never meet a model taught before."""
    h = hashlib.sha256()
    for v in (table.features, table.at, table.own, *parts):
        if isinstance(v, np.ndarray):
            v = np.ascontiguousarray(v)
            h.update(f"{v.dtype}{v.shape}".encode())
            h.update(v.reshape(-1).view("u1"))
        else:
            h.update(repr(v).encode())
    return h.hexdigest()[:24]


def rank_correlation(a, b, w):
    """Spearman's, where each strategy has the same say."""
    from scipy.stats import rankdata
    r = [rankdata(v) for v in (a, b)]
    d = [v - np.average(v, weights=w) for v in r]
    s = math.sqrt(np.average(d[0] ** 2, weights=w) * np.average(d[1] ** 2, weights=w))
    return float(np.average(d[0] * d[1], weights=w) / s) if s > 0 else 0.0


# ------------------------------------------------------------------ the rule

def best_offers(rows, forecast, moment):
    """Of the offers of the same moment the one with the highest forecast, in order of time."""
    order = rows[np.lexsort((-forecast[rows], moment[rows]))]
    first = np.r_[True, moment[order][1:] != moment[order][:-1]] if len(order) else np.empty(0, "?")
    return order[first]


@njit(cache=True)
def alone(enter, leave):
    keep, free = np.zeros(len(enter), "?"), -1.0
    for i in range(len(enter)):
        if enter[i] > free:
            keep[i] = True
            free = leave[i]
    return keep


def describe(net, enter, leave):
    if not len(net):
        return {"trades": 0}
    lo, hi = stats.ratio_interval(enter // data.DAY, net, runs=1000)
    won, lost = net[net > 0].sum(), -net[net < 0].sum()
    year = enter.astype("datetime64[ms]").astype("datetime64[Y]").astype(int) + 1970
    return {"trades": len(net), "win_rate": round(float((net > 0).mean()), 4), "net_bps": bp(net.mean()), "net_ci": [bp(lo), bp(hi)], "profit_factor": round(float(won / lost), 3) if lost > 0 else None,
            "hold_median_min": round(float(np.median(leave - enter)) / 60_000, 1), "years": {int(y): [int((year == y).sum()), bp(net[year == y].mean())] for y in np.unique(year)}}


def record(name, rows, offers, y, enter, leave, trials, extra):
    """``rows``: taken trades; ``offers``: everything there was to choose from."""
    old, was = enter[rows] < SEALED, enter[offers] < SEALED
    done = np.maximum(leave[rows], enter[rows] + HORIZON) < SEALED
    rec = {"strategy": name, "default": "forecast>0", **extra, "without_model": {"trades": int(was.sum()), "net_bps": bp(y[offers[was]].mean()) if was.any() else None,
           "sealed_trades": int((~was).sum()), "sealed_bps": bp(y[offers[~was]].mean()) if (~was).any() else None}}
    rec["whole_history"] = rec["walk_forward"] = describe(y[rows[done]], enter[rows[done]], leave[rows[done]])
    rec["holdout"] = describe(y[rows[~old]], enter[rows[~old]], leave[rows[~old]])
    if done.any():
        d = stats.daily(leave[rows[done]], y[rows[done]], FOLDS[0], SEALED)
        rec["walk_forward"] = rec["walk_forward"] | {"dsr": round(float(stats.deflated_sharpe(d, trials)), 4)}
        rec["spa_p"] = round(float(stats.spa(d[None])), 4)
    rec["verdict"] = evaluate.judge(rec)
    return rec


def learn(directory):
    began, m, made_of = time.time(), data.load(directory), recipe(directory)
    snapshot, coverage = marks(directory), []
    x, names, variants, fill, side, at = rows_of(directory, m, coverage)
    print(len(x), "trades of", len(names), "strategies,", len(fill), "different moments", round(time.time() - began), "s", flush=True)
    market, a = known(directory, m, fill, side)
    maths, b = words(directory, m["t"][fill])
    features = np.concatenate([a, b], axis=1)
    del a, b
    strategy, enter, ends = x[:, 0].astype("i4"), x[:, 4].astype("i8"), {"REAL": x[:, 5].astype("i8"), "MOVING": x[:, 14].astype("i8")}
    own = np.column_stack([strategy, x[:, 3], x[:, 8], x[:, 9]]).astype("f4")
    columns = [*market, *maths, *OWN]
    count = np.bincount(strategy, enter < SEALED, len(names))
    weight = (1 / np.maximum(count, 5000))[strategy]                             # a handful of trades does not get the say of a whole strategy
    weight = weight / weight.mean()
    print(len(columns), "inputs", round(time.time() - began), "s", flush=True)
    y = {"REAL": x[:, 6], "MOVING": x[:, 7]}
    y["PLAIN"] = y["REAL"]
    y["SHUFFLED"] = y["REAL"]  # its training targets are shuffled inside each past-only fold
    moment = x[:, 2].astype("i8") * 2 + (x[:, 3] > 0)
    trials = evaluate.TRIALS + len(names) * 2 + 4
    out = {"trades": len(x), "strategies": len(names), "inputs": columns, "taught": {}, "records": [], "configs": {},
           "made_ms": int(time.time() * 1000), "coverage": coverage, "data_through_ms": int(m["t"][-1])}
    stored, forecasts, tables, early = {}, {}, {}, {}
    memory = Path(directory) / "learning-models"
    for kind in KINDS:
        print(kind, flush=True)
        leave = ends["MOVING" if kind == "MOVING" else "REAL"]
        table = Table(features, at, with_past(own, x, enter, np.maximum(leave, enter + HORIZON), y[kind]))
        if kind == "PLAIN":
            table.own[:, -len(PAST):] = np.nan
        early[kind] = np.zeros(len(columns))
        f, report, gain, model = teach(table, y[kind], enter, leave, weight, columns, early=early[kind], memory=memory,
                                       shuffle=kind == "SHUFFLED", balance=(5000, 1))
        forecasts[kind] = f
        top = np.argsort(-gain)[:25]
        total_gain = gain.sum()
        out["taught"][kind] = {"folds": report, "importance": {columns[k]: round(float(gain[k] / total_gain), 4) for k in top} if total_gain else {}}
        if kind == "SHUFFLED":                                                   # judged by the real results: it must find nothing
            out["taught"][kind]["taken_real_bps"] = bp(np.average(x[:, 6][f > 0], weights=weight[f > 0])) if (f > 0).any() else None
        if kind in ("PLAIN", "SHUFFLED"):
            continue
        if model is not None:
            models = Path(directory) / "learning-checkpoints" / str(out["made_ms"])
            models.mkdir(parents=True, exist_ok=True)
            part = models / f"{kind}.part"
            model.save_model(str(part))
            data.replace(part, models / f"{kind}.txt")
            out.setdefault("checkpoints", {})[kind] = {"fold": report[-1]["from"], "path": f"{out['made_ms']}/{kind}.txt"}
        truth, tables[kind] = y[kind], table
        there = np.isfinite(f) & np.isfinite(truth)
        tag = "" if kind == "REAL" else "_MOVING"

        def book(name, rows_all, sequence=False, **extra):
            taken = {}
            for bound in BOUNDS:
                q = best_offers(rows_all[f[rows_all] > bound / 1e4], f, moment)          # noqa: B023
                taken[bound] = q[alone(enter[q], leave[q])] if sequence else q                     # noqa: B023
            rec = record(name, taken[0], rows_all, truth, enter, leave, trials, extra | {"kind": kind})          # noqa: B023
            out["records"].append(rec)
            rows = []
            for bound, q in taken.items():
                old = enter[q] < SEALED
                rows.append({"config": f"forecast>{bound}bp", "trades": int(old.sum()), "net_bps": bp(truth[q[old]].mean()) if old.any() else None,            # noqa: B023
                             "win_rate": round(float((truth[q[old]] > 0).mean()), 4) if old.any() else None, "sealed_trades": int((~old).sum()),                # noqa: B023
                             "sealed_bps": bp(truth[q[~old]].mean()) if (~old).any() else None})                                                               # noqa: B023
            out["configs"][name] = rows
            q = taken[0]
            q = q[np.linspace(0, len(q) - 1, STORED).astype("i8")] if len(q) > STORED else q
            stored[name] = (q, kind, np.stack([np.argsort(-np.abs(c))[:5] for c in contributions(model, table, q)]) if len(q) else np.empty((0, 5), "i8"))      # noqa: B023
        for s, (a_, b_) in enumerate(names):
            rows_all = np.flatnonzero(there & (strategy == s))
            if len(rows_all):
                book(f"{SHORT.get(a_, a_[:4].upper())}{b_[0]}_LEARNED{tag}", rows_all, source=a_, source_version=b_)
        book(f"PORTFOLIO_EVERY{tag}", np.flatnonzero(there))
        book(f"PORTFOLIO_ONE{tag}", np.flatnonzero(there), sequence=True)
    arrays = {}
    for name, (q, kind, why) in stored.items():
        shown = tables[kind].take(q)
        arrays[name] = np.column_stack([x[q][:, [0, 1, 3, 4, 5, 8, 9, 10, 11, 12, 13]], y[kind][q], forecasts[kind][q], why, np.take_along_axis(shown, why, 1) if len(q) else np.empty((0, 5))])
    if marks(directory) != snapshot or recipe(directory) != made_of:
        raise RuntimeError("Learning inputs changed during training; the last completed result is preserved")
    part = Path(directory) / "learning.part.npz"
    np.savez_compressed(part, **arrays)
    data.replace(part, part.with_name("learning-trades.npz"))
    out["hints"] = hints(columns, early["REAL"], early["SHUFFLED"])
    out |= {"names": names, "variants": variants, "marks": snapshot, "recipe": made_of, "seconds": round(time.time() - began)}
    part = Path(directory) / "audit-learning.part.json"
    part.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    data.replace(part, part.with_name("audit-learning.json"))
    shutil.rmtree(memory, ignore_errors=True)                                    # everything is written: the next calculation starts anew
    for r in out["records"]:
        w, h = r["walk_forward"], r["holdout"]
        print(f"{r['strategy']:<26} all {r['without_model']['trades']} n{r['without_model']['net_bps']} | taken {w.get('trades')} n{w.get('net_bps')} {w.get('net_ci')} dsr{w.get('dsr')} spa{r.get('spa_p')}"
              f" | 26 all n{r['without_model']['sealed_bps']} taken {h.get('trades')} n{h.get('net_bps')} | {r['verdict']}")


def hints(columns, real, luck):
    """{input: share of the gain beyond what luck gave it}."""
    more = real / max(real.sum(), 1e-9) - luck / max(luck.sum(), 1e-9)
    return {columns[k]: round(float(more[k]), 5) for k in np.argsort(-more) if more[k] > 0 and columns[k] not in OWN}


def contributions(model, table, rows):
    return model.predict(table.take(rows), pred_contrib=True, num_threads=THREADS)[:, :-1] if len(rows) else np.empty((0, 1))


# ------------------------------------------------------------------ journal

def publish(directory, symbol="BTCUSDT"):
    from datetime import datetime, timezone

    from .moving_report import signal
    from .publish_research import NOTIONAL, Store, number
    found = json.loads((Path(directory) / "audit-learning.json").read_text(encoding="utf-8"))
    at = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc)              # noqa: E731
    with np.load(Path(directory) / "learning-trades.npz") as f:
        trades = {k: f[k] for k in f.files}
    m = data.load(directory)
    with np.load(Path(directory) / "moving.npz") as f:
        moving = {k: f[k] for k in ("leave", "gross", "unit", "why")} if any("MOVING" in k for k in trades) else None
        back = {k[2:]: f[k] for k in f.files if k.startswith("b_")} if moving else {}
    exits = {}
    if moving:                                                                   # the exits of the moving results, by strategy, source id and entry
        for (a, b), j in journal_export.load(directory).items():
            q = back.get(f"{a}-{b}")
            if q is not None and len(q) == len(j["id"]):
                exits[a, b] = j, q
    with Store(STRATEGY, symbol, m, replace=True) as store:
        kept = []
        for name, x in trades.items():
            for r in x.tolist():
                s, v, side, enter, leave, tp, sl, source, px, gross, reason, net, forecast = r[:13]
                a, b = found["names"][int(s)]
                kept.append((name, a, b, int(v), int(side), int(enter), int(leave), tp, sl, int(source), px, gross, int(reason), net, forecast, r[13:18], r[18:23]))
        place = {}
        for (a, b), (j, q) in exits.items():
            want = {(k[3], k[9], k[5]) for k in kept if k[1] == a and k[2] == b and k[0].endswith("_MOVING")}
            if want:
                ids = np.flatnonzero(np.isin(j["id"], np.array([w[1] for w in want])))
                place.update({(a, b, int(j["variant"][k]), int(j["id"][k]), int(j["entry_ms"][k])): int(q[k]) for k in ids if (int(j["variant"][k]), int(j["id"][k]), int(j["entry_ms"][k])) in want})

        def rows(explain):
            for name, a, b, v, side, enter, leave, tp, sl, source, px, gross, reason, net, forecast, why, values in kept:
                one = signal(name, f"{a}{b}{v}:{source}", enter)
                if explain:
                    yield one, {"signal_ms": enter, "side": side, "source": a, "source_version": b, "source_variant": found["variants"][found["names"].index([a, b])][v], "source_id": str(source),
                                "forecast_bps": round(forecast * 1e4, 1), "because": {found["inputs"][int(k)]: number(z, 4) for k, z in zip(why, values)}, "values": {}, "checks": ["past_only", "closed_before_taught"]}
                    continue
                goal, stop = (px * (1 + side * tp / 1e4) if math.isfinite(tp) else None), (px * (1 - side * sl / 1e4) if math.isfinite(sl) else None)
                gross, reason = gross if math.isfinite(gross) else net, journal_export.REASONS[reason]
                if name.endswith("_MOVING"):
                    q = place[a, b, v, source, enter]
                    gross, leave, reason = float(moving["gross"][q, M.DEFAULT]), max(enter, int(m["t"][moving["leave"][q, M.DEFAULT]])), M.WHY[int(moving["why"][q, M.DEFAULT])]
                    d = float(moving["unit"][q]) * M.UNITS[M.SETTINGS[M.DEFAULT][1]]
                    goal, stop = px * (1 + side * 2 * d), px * (1 - side * d)
                yield (name, one, "1m", "LEARNED", px, at(enter), "LONG" if side > 0 else "SHORT", at(enter), px, NOTIONAL, goal, stop, at(leave), px * (1 + side * gross), reason,
                       NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
        store.write(rows(False))
        store.explain(rows(True))
        taught = {"strategy": "TAUGHT", "verdict": "контроль", "taught": found["taught"], "trades": found["trades"], "strategies": found["strategies"], "inputs": len(found["inputs"]), "made_ms": found["made_ms"],
                  "coverage": found.get("coverage"), "data_through_ms": found.get("data_through_ms")}
        store.settings([taught, *found["records"]], found["configs"])
    write_receipt(directory, found["made_ms"])


# ------------------------------------------------------------------ by itself

def marks(directory):
    """What each journal looked like when it was exported."""
    out = {}
    for f in sorted((Path(directory) / "journal").glob("*-*.npz")):
        if ".part" not in f.name and f.stem.rsplit("-", 1)[0] not in journal_export.DERIVED:
            stamp = f.stat()
            out[f.stem] = [stamp.st_size, stamp.st_mtime_ns]
    stamp = (Path(directory) / "minutes.npz").stat()
    out["minutes"] = [stamp.st_size, stamp.st_mtime_ns]
    return out


def write_receipt(directory, made_ms):
    part = Path(directory) / "learning-published.part.json"
    part.write_text(json.dumps({"made_ms": made_ms}), encoding="utf-8")
    data.replace(part, part.with_name("learning-published.json"))


def refresh(directory):
    """Refresh when either the source rows, the minutes or the learning recipe changed.

    Each step is a process of its own at low priority; a failure stops the chain and leaves the last publication as it is."""
    def step(module, *args):
        subprocess.run([sys.executable, "-m", f"strategy_audit.{module}", *args], check=True)
    began = time.time()
    step("journal_export", str(directory))
    step("run_hypotheses", "words", str(directory))                              # else a new source waits for the lesson after this one
    file = Path(directory) / "audit-learning.json"
    last = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
    if last.get("marks") == marks(directory) and last.get("recipe") == recipe(directory):
        receipt = Path(directory) / "learning-published.json"
        published = json.loads(receipt.read_text(encoding="utf-8")) if receipt.exists() else {}
        if published.get("made_ms") != last["made_ms"]:
            step("run_learning", "publish", str(directory))
            return True
        print("learning: nothing new", flush=True)
        return False
    for module, what in (("run_moving", "minutes"), ("run_moving", "assess"), ("run_moving", "publish"), ("run_learning", "learn"), ("run_learning", "publish")):
        step(module, what, str(directory))
    print("learning: renewed in", round(time.time() - began), "s", flush=True)
    return True


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("learn", "publish", "refresh"):
        raise SystemExit(__doc__)
    from .books import low_priority
    low_priority()
    globals()[sys.argv[1]](sys.argv[2])
