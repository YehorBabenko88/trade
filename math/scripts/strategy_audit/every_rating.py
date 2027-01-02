"""The rating of all settings by what their account of 1,000 USDT became (``strategy_every_trade``), for the page «Результаты».

    python -m strategy_audit.every_rating publish      (POSTGRES_DSN; the record RATING of ``every_trade 1.0`` in ``strategy_config_stats``)
    python -m strategy_audit.every_rating show

Rules, written on 2 January 2027 before the table was full:

* an account belongs to one setting of one strategy. Copies of the same trades in the journals (setting ``journal``) count only for strategies that have no
  other rows; the variants ``_WF`` of the journals, whose setting was always chosen on the past alone, have a table of their own (``walked``);
* LEADERS: the largest balances, one setting per name, at least ``LEAST`` trades. The best of very many is large by luck, so each line also tells
  how many settings of the same name ended above the deposit, and what the account earned in 2026;
* STEADY: at least ``LEAST`` trades, profit before 2026 and in 2026 (at least ``LEAST_NEW`` trades there), never ruined, the deepest fall at most ``DEEPEST`` per cent,
  ``t_week`` at least 2, at least half of the settings of the name in profit. In order of ``t_week``;
* CHOICE: in every name the setting with the largest profit before 2026, and what it made in 2026: what somebody would have got who chose on the past;
* ``t_week`` is the t-value of the WEEKLY results. Corrected on 2 January 2027 after the first look at a tenth of the table: the rule first said t of the trades, but a position
  that is opened in several equal steps (``accounts``, grids) gives several trades of one decision, and their t was counted as if each were independent;
* LUCK: the largest t that as many settings without any edge are expected to reach (``sqrt(2 ln n)``, an upper bound as settings resemble each other),
  and the accounts of the coin tosses (``COIN``) of ``chaos_methods``.
"""
from __future__ import annotations

import json
import math
import os
import sys

import numpy as np

from .every_trade import DEPOSIT, LEVERAGE, MARGIN, SIZE

STRATEGY = ("every_trade", "1.0")
LEAST, LEAST_NEW, DEEPEST, SHOWN = 100, 20, 50.0, 100
SHOW = ("balance", "trades", "skipped", "liquidations", "ruined", "won", "profit_factor", "drawdown", "drawdown_pct", "losing_streak", "t", "t_week", "before_2026", "in_2026", "trades_2026", "costs", "hours", "years", "first", "last")
SQL = """SELECT strategy_id,name,config,timeframe,trades,net_bps,account FROM strategy_every_trade WHERE symbol=%s"""


def line(r, near):
    a = r["account"]
    return {"strategy": r["strategy"], "name": r["name"], "config": r["config"], "timeframe": r["timeframe"], "net_bps": round(r["net_bps"], 2), **{k: a.get(k) for k in SHOW},
            "settings": near[0], "settings_in_profit": near[1], "median_balance": near[2]}


def summary(rows):
    """Of a group of accounts."""
    b = np.array([r["account"]["balance"] for r in rows])
    best = max(rows, key=lambda r: r["account"]["balance"])
    return {"settings": len(rows), "names": len({(r["strategy"], r["name"]) for r in rows}), "trades": int(sum(r["trades"] for r in rows)), "taken": int(sum(r["account"]["trades"] for r in rows)),
            "in_profit": int((b > DEPOSIT).sum()), "ruined": int(sum(r["account"]["ruined"] is not None for r in rows)), "liquidations": int(sum(r["account"]["liquidations"] for r in rows)),
            "with_liquidation": int(sum(r["account"]["liquidations"] > 0 for r in rows)), "median_balance": round(float(np.median(b)), 2), "best_balance": round(float(b.max()), 2), "best": [best["strategy"], best["name"], best["config"]]}


def steady(r, near):
    a = r["account"]
    return (a["trades"] >= LEAST and a["before_2026"] > 0 and a["in_2026"] > 0 and a["trades_2026"] >= LEAST_NEW and a["ruined"] is None and a["drawdown_pct"] <= DEEPEST
            and (a["t_week"] or 0) >= 2 and 2 * near[1] >= near[0])


def ranks(x):
    """Ranks with the mean for equal values."""
    _, back, many = np.unique(x, return_inverse=True, return_counts=True)
    return (np.cumsum(many) - (many - 1) / 2)[back.ravel()]


def choice(names):
    """Compare settings with at least LEAST closed trades before 2026, including those inactive afterward."""
    able = [r for v in names.values() for r in v if r["account"]["trades"] - r["account"]["trades_2026"] >= LEAST]
    if not able:
        return None
    of = {}
    order = lambda row: (-row["account"]["before_2026"], row["config"])  # noqa: E731
    for r in able:
        key = r["strategy"], r["name"]
        if key not in of or order(r) < order(of[key]):
            of[key] = r
    told = lambda v: {"accounts": len(v), "in_profit_2026": int(sum(x > 0 for x in v)), "median_2026": round(float(np.median(v)), 2), "mean_2026": round(float(np.mean(v)), 2)} if v else None      # noqa: E731
    old, new = (np.array([r["account"][k] for r in able]) for k in ("before_2026", "in_2026"))
    won = [r["account"]["in_2026"] for r in of.values() if r["account"]["before_2026"] > 0]
    like = math.nan
    if len(able) >= 3:
        with np.errstate(invalid="ignore", divide="ignore"):
            like = float(np.corrcoef(ranks(old), ranks(new))[0, 1])
    return {"chosen": told([r["account"]["in_2026"] for r in of.values()]), "chosen_with_profit_before": told(won), "all": told(new.tolist()), "rank_correlation": round(like, 4) if math.isfinite(like) else None}


def rating(rows):
    """``rows``: dicts of strategy, name, config, timeframe, trades, net_bps, account."""
    own = {r["strategy"] for r in rows if r["config"] != "journal"}
    walked = [r for r in rows if r["config"] == "journal" and r["name"].removesuffix(" (journal)").endswith("_WF")]
    rows = [r for r in rows if r["config"] != "journal" or r["strategy"] not in own]
    names = {}
    for r in rows:
        names.setdefault((r["strategy"], r["name"]), []).append(r)
    near = {k: (len(v), int(sum(r["account"]["balance"] > DEPOSIT for r in v)), round(float(np.median([r["account"]["balance"] for r in v])), 2)) for k, v in names.items()}
    of = lambda r: near[r["strategy"], r["name"]]                                                                   # noqa: E731
    groups = lambda key: [dict(summary(v), **{key: k}) for k, v in sorted(split(rows, key).items(), key=lambda q: -len(q[1]))]       # noqa: E731
    best = [max(v, key=lambda r: r["account"]["balance"]) for v in ([r for r in v if r["account"]["trades"] >= LEAST] for v in names.values()) if v]
    best.sort(key=lambda r: -r["account"]["balance"])
    good = sorted((r for r in rows if steady(r, of(r))), key=lambda r: -r["account"]["t_week"])
    one, seen = [], set()
    for r in good:
        if (r["strategy"], r["name"]) not in seen:
            seen.add((r["strategy"], r["name"]))
            one.append(r)
    coin = [r for r in rows if r["strategy"] == "chaos_trading" and "_COIN" in r["name"]]
    able = [r for r in rows if r["account"]["trades"] >= LEAST]
    bar = math.sqrt(2 * math.log(max(len(able), 2)))
    burnt = sorted((r for r in rows if r["account"]["liquidations"]), key=lambda r: -r["account"]["liquidations"])[:30]
    alone = lambda r: (1, int(r["account"]["balance"] > DEPOSIT), r["account"]["balance"])                          # noqa: E731
    return {"rules": {"deposit": DEPOSIT, "margin": MARGIN, "leverage": LEVERAGE, "size": SIZE, "least_trades": LEAST, "least_trades_2026": LEAST_NEW, "deepest_fall_pct": DEEPEST},
            "total": summary(rows), "families": groups("strategy"), "timeframes": groups("timeframe"),
            "leaders": [line(r, of(r)) for r in best[:SHOWN]], "steady": [line(r, of(r)) for r in one[:SHOWN]], "steady_settings": len(good), "steady_names": len(one),
            "most_liquidated": [line(r, of(r)) for r in burnt],
            "walked": dict(summary(walked), leaders=[line(r, alone(r)) for r in sorted((r for r in walked if r["account"]["trades"] >= LEAST), key=lambda r: -r["account"]["balance"])[:30]]) if walked else None,
            "choice": choice(names), "luck": {"tested": len(able), "t_by_chance": round(bar, 2), "above": int(sum((r["account"]["t_week"] or 0) > bar for r in able)),
                                              "above_2026_too": int(sum((r["account"]["t_week"] or 0) > bar and r["account"]["in_2026"] > 0 for r in able)),
                                              "coin": dict(summary(coin), steady=int(sum(steady(r, of(r)) for r in coin))) if coin else None}}


def split(rows, key):
    out = {}
    for r in rows:
        out.setdefault(r[key], []).append(r)
    return out


def read(con, symbol="BTCUSDT"):
    with con.cursor(name="every") as cur:
        cur.itersize = 5000
        cur.execute(SQL, (symbol,))
        return [dict(zip(("strategy", "name", "config", "timeframe", "trades", "net_bps", "account"), r)) for r in cur if r[6]]


def publish(symbol="BTCUSDT"):
    import psycopg
    with psycopg.connect(os.environ["POSTGRES_DSN"]) as con:
        found = rating(read(con, symbol))
        until, size = con.execute("SELECT max(until_ms),pg_total_relation_size('strategy_every_trade') FROM strategy_every_trade WHERE symbol=%s", (symbol,)).fetchone()
        found |= {"minutes_until": until, "bytes": size, "made_ms": int(con.execute("SELECT extract(epoch FROM now())*1000").fetchone()[0])}
        con.execute("DELETE FROM strategy_config_stats WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s)", (*STRATEGY, symbol))
        con.execute("INSERT INTO strategy_config_stats(strategy_id,strategy_version,symbol,name,config,metrics) VALUES(%s,%s,%s,'RATING','*',%s)", (*STRATEGY, symbol, json.dumps(found, ensure_ascii=False)))
    return found


def show(found=None):
    import psycopg
    if found is None:
        with psycopg.connect(os.environ["POSTGRES_DSN"], options="-c default_transaction_read_only=on") as con:
            found = rating(read(con))
    for k in ("total", "choice", "luck", "steady_settings", "steady_names"):
        print(k, found[k])
    for k in ("families", "timeframes"):
        for r in found[k]:
            print({a: r[a] for a in ("strategy", "timeframe", "settings", "trades", "in_profit", "ruined", "liquidations", "median_balance", "best_balance", "best") if a in r})
    for k in ("leaders", "steady", "most_liquidated"):
        print(k)
        for r in found[k][:25]:
            print("  ", {a: r[a] for a in ("name", "config", "balance", "trades", "liquidations", "ruined", "drawdown_pct", "t_week", "before_2026", "in_2026", "settings", "settings_in_profit")})
    w = found["walked"]
    print("walked", w and {k: v for k, v in w.items() if k != "leaders"})
    for r in (w or {}).get("leaders", [])[:12]:
        print("  ", {a: r[a] for a in ("name", "balance", "trades", "liquidations", "drawdown_pct", "t_week", "before_2026", "in_2026")})


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:2] not in (["publish"], ["show"]):
        raise SystemExit(__doc__)
    show(publish()) if sys.argv[1] == "publish" else show()
