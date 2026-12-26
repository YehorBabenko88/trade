"""Verdict of a strategy: whole history, walk-forward with a sealed period, controls, regimes."""
from __future__ import annotations

import datetime as dt

import numpy as np

from . import engine, stats

DAY = 86_400_000
HOLDOUT = "2026-01-01"           # sealed: every choice is made on data before it
FIRST_TEST = "2022-01-01"        # walk-forward test periods start here, half a year each
EMBARGO_MS = 2 * DAY
SPA_LEAST = 50
TRIALS = 8000                    # looks at this market so far: about 2,000 configurations of the earlier
                                 # surveys (docs/STRATEGY-RESULTS.md), some 1,500 of this audit and the
                                 # 4,500 tests of the feature catalogue the new strategies come from


def ms(day):
    return int(dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)


def periods(end):
    """Test periods [lo, hi) of half a year up to the sealed one."""
    marks = [ms(f"{y}-{m}-01") for y in range(int(FIRST_TEST[:4]), 2100) for m in ("01", "07")]
    marks = [x for x in marks if x < min(end, ms(HOLDOUT))] + [min(end, ms(HOLDOUT))]
    return list(zip(marks[:-1], marks[1:]))


def _bps(x):
    return None if not np.isfinite(x) else round(float(x) * 1e4, 2)


def describe(m, tr, labels=None):
    """Aggregates of a set of trades (returns in bp of the entry notional)."""
    n = len(tr)
    if not n:
        return {"trades": 0}
    t = m["t"][tr.exit]
    lo, hi = stats.ratio_interval(t // DAY, tr.net)
    glo, ghi = stats.ratio_interval(t // DAY, tr.gross)
    tp = tr.reason == engine.TP
    out = {"trades": n, "gross_bps": _bps(tr.gross.mean()), "gross_ci": [_bps(glo), _bps(ghi)],
           "net_bps": _bps(tr.net.mean()), "net_ci": [_bps(lo), _bps(hi)], "cost_bps": _bps((tr.gross - tr.net).mean()),
           "median_net_bps": _bps(np.median(tr.net)), "hit_rate": round(float((tr.net > 0).mean()), 4),
           "exits": {name: round(float(sum((tr.reason == k).mean() for k, v in engine.REASONS.items() if v == name)), 4)
                     for name in ("TP", "SL", "TIMEOUT")},
           "tp_min_net_pct": round(float(tr.net[tp].min()) * 100, 3) if tp.any() else None,
           "hold_minutes_median": float(np.median(tr.exit - tr.entry + 1)),
           "first": str(dt.datetime.fromtimestamp(m["t"][tr.entry[0]] / 1000, dt.timezone.utc).date()),
           "last": str(dt.datetime.fromtimestamp(m["t"][tr.exit[-1]] / 1000, dt.timezone.utc).date())}
    year = 1970 + (m["t"][tr.entry].astype("datetime64[ms]").astype("datetime64[Y]").astype(int))
    out["years"] = {int(y): {"trades": int((year == y).sum()), "net_bps": _bps(tr.net[year == y].mean()),
                             "gross_bps": _bps(tr.gross[year == y].mean())} for y in np.unique(year)}
    if labels is not None:
        vol, trend = labels[0][tr.entry], labels[1][tr.entry]
        out["regimes"] = {name: {"trades": int(k.sum()), "net_bps": _bps(tr.net[k].mean()), "gross_bps": _bps(tr.gross[k].mean())}
                          for name, k in (("vol_low", vol == 0), ("vol_mid", vol == 1), ("vol_high", vol == 2),
                                          ("trend_down", trend == -1), ("flat", trend == 0), ("trend_up", trend == 1)) if k.any()}
    return out


def control(m, tr, runs=100, seed=0, costs=engine.COSTS):
    """Random entries of the same number, sides, distances and holding times over the same span."""
    if len(tr) < 2 or not runs:
        return None
    r = engine.random_control(m, tr, int(tr.entry[0]), int(tr.entry[-1]) + 1, runs, seed, costs)
    return {"runs": runs, "net_bps": _bps(r[:, 0].mean()), "gross_bps": _bps(r[:, 1].mean()), "net_95": [_bps(x) for x in np.quantile(r[:, 0], (.025, .975))],
            "share_of_controls_not_worse": round(float((r[:, 0] >= tr.net.mean()).mean()), 3)}


def buy_and_hold(m, lo, hi):
    """One long over [lo, hi): price return, funding paid, one round trip of costs."""
    a, b = np.searchsorted(m["t"], (lo, hi))
    if b - a < 2:
        return None
    o, f = m["o"][a:b], m["funding"][a:b]
    paid = np.nansum(f * o) / o[0]
    c = engine.COSTS
    price = m["c"][b - 1] / o[0] - 1
    return {"price_return": round(float(price), 4), "funding": round(float(paid), 4),
            "net_return": round(float(price - paid - 2 * (c.taker + c.slip_bps / 1e4)), 4)}


def walk_forward(m, variants, end, embargo=EMBARGO_MS):
    """``variants``: {name: Trades over the whole history}. For each test period the variant
    with the best t-value of its daily net results BEFORE the period is traded in it:
    a training trade must have ENDED before the period (purge) less the embargo.
    The sealed period uses the choice made on everything before it, once."""
    names = list(variants)
    start = int(m["t"][0])
    exits = {k: m["t"][v.exit] for k, v in variants.items()}
    entries = {k: m["t"][v.entry] for k, v in variants.items()}

    def best(until):
        def score(k):
            ok = exits[k] < until - embargo
            if ok.sum() < 50:
                return -np.inf
            d = stats.daily(exits[k][ok], variants[k].net[ok], start, until)
            return stats.sharpe(d) * np.sqrt(len(d))
        s = [score(k) for k in names]
        return names[int(np.argmax(s))] if max(s) > -np.inf else None

    def traded(k, lo, hi):
        return variants[k].take((entries[k] >= lo) & (entries[k] < hi) & (exits[k] < hi))
    folds, parts = [], []
    for lo, hi in periods(end):
        k = best(lo)
        if k is None:
            continue
        x = traded(k, lo, hi)
        parts.append(x)
        folds.append({"from": str(dt.datetime.fromtimestamp(lo / 1000, dt.timezone.utc).date()), "variant": k,
                      "trades": len(x), "net_bps": _bps(x.net.mean()) if len(x) else None})
    if not parts:
        return None
    oos = engine.Trades(**{f: np.concatenate([getattr(p, f) for p in parts]) for f in parts[0].__dict__})
    sealed = ms(HOLDOUT)
    k = best(sealed)
    return {"folds": folds, "oos": oos, "holdout_variant": k, "holdout": traded(k, sealed, end) if k else None}


def assess(m, name, variants, default, trials, labels, end=None, runs=100, keep=None):
    """The whole record of one strategy. ``trials``: configurations tried in the audit, all strategies.
    ``keep``: a dict that receives the trades behind the record (``strategy_audit.publish``)."""
    end = end or int(m["t"][-1]) + 1
    tr = variants[default]
    rec = {"strategy": name, "default": default, "variants": len(variants), "whole_history": describe(m, tr, labels),
           "random_control": control(m, tr, runs) if len(tr) else None}
    wf = walk_forward(m, variants, end)
    if wf:
        first = ms(wf["folds"][0]["from"])
        rec["walk_forward"] = dict(describe(m, wf["oos"]), folds=wf["folds"], buy_and_hold=buy_and_hold(m, first, ms(HOLDOUT)))
        d = stats.daily(m["t"][wf["oos"].exit], wf["oos"].net, first, ms(HOLDOUT))
        rec["walk_forward"]["dsr"] = round(stats.deflated_sharpe(d, trials), 4)
        start = int(m["t"][0])
        # A variant of a handful of trades has almost no variance and would win the comparison by chance.
        many = [v for v in variants.values() if (m["t"][v.exit] < ms(HOLDOUT)).sum() >= SPA_LEAST] or [tr]
        rec["spa_p"] = round(stats.spa(np.array([stats.daily(m["t"][v.exit], v.net, start, ms(HOLDOUT)) for v in many])), 4)
        if wf["holdout"] is not None:
            rec["holdout"] = dict(describe(m, wf["holdout"]), variant=wf["holdout_variant"], buy_and_hold=buy_and_hold(m, ms(HOLDOUT), end))
    if keep is not None:
        found = {"BASE": tr, "WF": wf and wf["oos"], "2026": wf and wf["holdout"]}
        keep[name] = {k: x for k, x in found.items() if x is not None and len(x)}
    rec["verdict"] = judge(rec)
    return rec


def judge(rec):
    """Of the selected strategy out of sample; of the default when there was no walk-forward."""
    x = rec.get("walk_forward") or rec["whole_history"]
    if not x.get("trades"):
        return stats.VERDICTS[2]
    lo, hi = (v if v is not None else float("nan") for v in x["net_ci"])
    v = stats.verdict(x["trades"], lo, hi, x.get("dsr"))
    if v == stats.VERDICTS[0]:
        h = rec.get("holdout") or {}
        if not h.get("trades") or (h["net_bps"] or 0) <= 0 or (rec.get("spa_p") or 0) > .05:
            return stats.VERDICTS[3]
    return v


def line(rec):
    w, o, h = rec["whole_history"], rec.get("walk_forward") or {}, rec.get("holdout") or {}
    return (f"{rec['strategy']:<34}{w.get('trades', 0):>8} g{w.get('gross_bps')} n{w.get('net_bps')} {w.get('net_ci')} {w.get('exits')}"
            f" | rnd {(rec.get('random_control') or {}).get('net_bps')} | wf {o.get('trades')} n{o.get('net_bps')} {o.get('net_ci')}"
            f" dsr{o.get('dsr')} spa{rec.get('spa_p')} | ho {h.get('trades')} n{h.get('net_bps')} {h.get('net_ci')} | {rec['verdict']}")
