"""Stores what ``winners_losers`` found in Grid's strategy journal: the trades of the second run, and one record per strategy and one of all."""
from __future__ import annotations

import collections
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import data, journal_export, winners_losers as W

RULES = ("TOP", "NO_BAD", "TREE", "LUCK")
SHOWN_PATTERNS = 12


def because(why, names):
    """[[condition, piece of its scale, 1 for the entry or -1 against it]] from what ``winners_losers.again`` wrote."""
    return [[names[int(w) // 20], int(w) % 10, -1 if int(w) % 20 >= 10 else 1] for w in why if w >= 0]


def summary(found):
    """All strategies together. A pattern counts for a strategy once, by its parameter, side of the scale and kind."""
    records = found["records"]
    judged = [r for r in records if r["rules"]]
    better = {k: sum(r["rules"][k]["better"] for r in judged if k in r["rules"]) for k in RULES}
    surer = {k: sum(r["rules"][k]["q"] <= .05 and (r["rules"][k]["walk"]["better_by_bps"] or 0) > 0 for r in judged if k in r["rules"]) for k in RULES}
    seen = collections.defaultdict(lambda: [0, 0])
    for r in judged:
        for key in {(p["feature"], "high" if p["piece"] >= 4 else "low" if p["piece"] <= 2 else "middle", p["kind"]) for p in r["patterns"]}:
            seen[key[:2]][key[2] == "bad"] += 1
    rows = [{"name": "WL_" + r["strategy"], "verdict": r["verdict"], "winners": r["winners"], "losers": r["losers"], "same": r.get("same_share"), "good": r["pattern_count"]["good"], "bad": r["pattern_count"]["bad"],
             "trades": r["before"]["trades"], "win": r["before"]["win_rate"], "net": r["before"]["net_bps"], "kept": r["whole_history"].get("trades", 0), "kept_win": r["whole_history"].get("win_rate"),
             "kept_net": r["whole_history"].get("net_bps"), "by": r["rules"]["TOP"]["walk"]["better_by_bps"], "q": r["rules"]["TOP"]["q"], "better": r["rules"]["TOP"]["better"],
             "sealed": r["sealed_before"].get("net_bps"), "sealed_kept": r["holdout"].get("net_bps"), "sealed_trades": r["holdout"].get("trades", 0)} for r in judged]
    plus = lambda r, k: (r.get(k) or {}).get("net_bps")                          # noqa: E731
    return {"strategy": "WL_ALL", "verdict": "контроль", "strategies": len(records), "judged": len(judged), "trades": sum(r["winners"] + r["losers"] for r in records), "winners": sum(r["winners"] for r in records),
            "losers": sum(r["losers"] for r in records), "better": better, "surer": surer, "same_share": round(float(np.median([r["same_share"] for r in judged])), 4) if judged else None,
            "without_patterns": sum(not r["patterns"] for r in judged), "proven": sum(any(x["verdict"] == "прибыльна" for k, x in r["rules"].items() if k != "LUCK") for r in judged),
            "plus_before": [sum((plus(r, k) or 0) > 0 for r in judged) for k in ("before", "whole_history")], "plus_sealed": [sum((plus(r, k) or 0) > 0 for r in judged) for k in ("sealed_before", "holdout")],
            "common_patterns": [{"feature": k[0], "side": k[1], "good": g, "bad": b} for k, (g, b) in sorted(seen.items(), key=lambda x: -max(x[1]))[:30]],
            "rows": sorted(rows, key=lambda r: -(r["by"] or 0)), "made_ms": found["made_ms"]}


def configs(r):
    """The run without and with every rule, for the table of settings."""
    out = [{"config": "ALL", "trades": r["before"]["trades"], "net_bps": r["before"]["net_bps"], "win_rate": r["before"]["win_rate"], "total_pct": r["before"]["total_pct"], "fall_pct": r["before"]["fall_pct"],
            "sealed_trades": r["sealed_before"].get("trades", 0), "sealed_bps": r["sealed_before"].get("net_bps")}]
    for rule, x in r["rules"].items():
        w, s = x["walk"], x["sealed"]
        out.append({"config": rule, "trades": w.get("trades", 0), "net_bps": w.get("net_bps"), "win_rate": w.get("win_rate"), "total_pct": w.get("total_pct"), "fall_pct": w.get("fall_pct"), "sealed_trades": s.get("trades", 0),
                    "sealed_bps": s.get("net_bps"), "better_by_bps": w["better_by_bps"], "better_ci": w["better_ci"], "q": x["q"], "better": x["better"]})
    return out


def finite(v):
    """JSON of a database knows no NaN."""
    if isinstance(v, dict):
        return {k: finite(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [finite(x) for x in v]
    return None if isinstance(v, float) and not math.isfinite(v) else v


def publish(directory, symbol="BTCUSDT"):
    from .moving_report import signal
    from .publish_research import NOTIONAL, Store
    found = json.loads((Path(directory) / "audit-winners.json").read_text(encoding="utf-8"))
    at = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc)              # noqa: E731
    with np.load(Path(directory) / "winners-trades.npz") as f:
        trades = {k: f[k].tolist() for k in f.files}
    m, names, by = data.load(directory), found["inputs"], {r["strategy"]: r for r in found["records"]}
    told = {}

    def rows():
        for name, xs in trades.items():
            r = by[name]
            variants = found["variants"][f"{r['source']}-{r['source_version']}"]
            for v, side, enter, leave, source, px, gross, reason, net, tp, sl, *why in xs:
                variant, enter, leave = variants[int(v)], int(enter), int(leave)
                one = signal("WL_" + name, f"{variant}:{int(source)}:{int(side)}", enter)
                told[one] = {"signal_ms": enter, "side": int(side), "source": r["source"], "source_version": r["source_version"], "source_variant": variant, "source_id": str(int(source)), "part": "whole_history" if enter + W.HORIZON < W.SEALED else "holdout" if enter >= W.SEALED else "between",
                             "because": because(why, names), "values": {}, "checks": ["past_only", "closed_before_taught"]}
                gross = gross if math.isfinite(gross) else net
                # targets that the journal knew only after the exit are not shown as if they had been there
                late = r["source"] in W.L.EXITS_KNOWN_AFTERWARDS
                yield ("WL_" + name, one, "1m", "LEARNED", px, at(enter), "LONG" if side > 0 else "SHORT", at(enter), px, NOTIONAL, tp if math.isfinite(tp) and not late else None,
                       sl if math.isfinite(sl) and not late else None, at(leave), px * (1 + side * gross), journal_export.REASONS[int(reason)], NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
    whole = summary(found)
    records = [{**{k: v for k, v in r.items() if k != "common"}, "strategy": "WL_" + r["strategy"], "patterns": r["patterns"][:SHOWN_PATTERNS]} for r in found["records"]]
    with Store(W.STRATEGY, symbol, m, replace=True) as store:
        store.write(rows())
        store.explain(told.items())
        store.settings(finite([whole, *records]), finite({"WL_" + r["strategy"]: configs(r) for r in found["records"] if r["rules"]}))
