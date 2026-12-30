"""Stores the level situations, the grids and the networks in Grid's strategy journal (POSTGRES_DSN).

    python -m strategy_audit.publish_research <directory> [situations] [grids] [networks]

* trades of the default setting (``_BASE``) and of the settings chosen on the past (``_WF``; for grids ``_BEST``, the
  setting that was best before 2026). A position that is still open at the end of the data is stored with the reason
  ``END`` and valued at the last price: left out, it would hide exactly the losses a rule without a stop collects;
* one detail row per signal (why it was entered);
* EVERY setting tried with its result, and one row ``*`` per strategy with the whole record (``strategy_config_stats``).

Situations on hourly candles (over a million signals) are stored as results only. Stored trades are never changed:
other rules need another version. Grid trades are computed again here; each is compared with the raw minutes and their
sum with the value of the account, and nothing is stored when one differs.
"""
from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import data, engine, run_clusters as rc, run_grids as rg, run_neural as rn, run_situations as rs, run_untouched as ut

NOTIONAL = 100.0
TRADES = ("strategy_id,strategy_version,symbol,variant,level_id,timeframe,level_type,level_price,level_start,direction,entry_ts,entry_price,"
          "notional,take_profit,stop_loss,exit_ts,exit_price,exit_reason,gross_pnl,fees,net_pnl")
DETAILS = "strategy_id,strategy_version,symbol,signal_id,detail"
WHY = {engine.TP: "TP", engine.SL: "SL", engine.TIME: "TIME", engine.GAP: "END"}
SHOWN = ("delta_15m", "delta_60m", "imbalance", "eaten_front", "clusters_4h", "candles_1h", "ret_1d", "ret_7d", "volatility_rank", "oi_1d", "funding", "vwap_day")
MARKET = engine.COSTS.taker + engine.COSTS.slip_bps / 1e4
MAKER = engine.COSTS.maker


def number(v, digits=5):
    v = float(v)
    return float(f"{v:.{digits}g}") if math.isfinite(v) else None


class Store:
    """One transaction for one strategy: everything or nothing."""

    def __init__(self, strategy, symbol, m, replace=False):
        import psycopg
        self.key, self.m, self.replace = (*strategy, symbol), m, replace         # replace: the same rules on more data
        self.con = psycopg.connect(os.environ["POSTGRES_DSN"])
        self.trades = self.details = 0

    def __enter__(self):
        self.cur = self.con.cursor()
        self.cur.execute(f"CREATE TEMP TABLE j ON COMMIT DROP AS SELECT {TRADES} FROM strategy_journal_trades LIMIT 0")
        self.cur.execute(f"CREATE TEMP TABLE d ON COMMIT DROP AS SELECT {DETAILS} FROM strategy_signal_details LIMIT 0")
        return self

    def at(self, row):
        return datetime.fromtimestamp(int(self.m["t"][int(row)]) / 1000, timezone.utc)

    def write(self, rows):
        with self.cur.copy(f"COPY j({TRADES}) FROM STDIN") as copy:
            for r in rows:
                copy.write_row((*self.key, *r))
                self.trades += 1

    def explain(self, rows):
        with self.cur.copy(f"COPY d({DETAILS}) FROM STDIN") as copy:
            for one, detail in rows:
                copy.write_row((*self.key, one, json.dumps(detail)))
                self.details += 1

    def settings(self, records, configs):
        self.cur.execute("DELETE FROM strategy_config_stats WHERE strategy_id=%s AND strategy_version=%s AND symbol=%s", self.key)
        rows = [(*self.key, r["strategy"], "*", json.dumps(r, ensure_ascii=False)) for r in records]
        rows += [(*self.key, name, x["config"], json.dumps({k: v for k, v in x.items() if k != "config"})) for name, xs in configs.items() for x in xs]
        self.cur.executemany("INSERT INTO strategy_config_stats(strategy_id,strategy_version,symbol,name,config,metrics) VALUES(%s,%s,%s,%s,%s,%s)", rows)
        self.count = len(rows)

    def __exit__(self, kind, *_):
        if kind is None:
            for table in ("strategy_journal_trades", "strategy_signal_details") if self.replace else ():
                self.cur.execute(f"DELETE FROM {table} WHERE strategy_id=%s AND strategy_version=%s AND symbol=%s", self.key)
            self.cur.execute(f"INSERT INTO strategy_journal_trades({TRADES}) SELECT * FROM j ON CONFLICT DO NOTHING")
            self.cur.execute(f"INSERT INTO strategy_signal_details({DETAILS}) SELECT * FROM d ON CONFLICT DO NOTHING")
            n = len(self.m["t"])
            self.cur.execute("""INSERT INTO strategy_journal_state(strategy_id,strategy_version,symbol,first_ts,through,minutes,status)
              VALUES(%s,%s,%s,%s,%s,%s,'CURRENT') ON CONFLICT(strategy_id,strategy_version,symbol) DO UPDATE SET
              through=EXCLUDED.through,minutes=EXCLUDED.minutes,updated_at=now()""", (*self.key, self.at(0), self.at(n - 1), n))
            self.con.commit()
            print(self.key[0], self.trades, "trades,", self.details, "reasons,", self.count, "settings stored", flush=True)
        self.con.close()


def loads(directory, name):
    return json.loads((Path(directory) / name).read_text(encoding="utf-8"))


# ------------------------------------------------------------------ level situations

def signal_numbers(m, key, q):
    """Minute, rule and place among the signals of that minute: the same whatever the length of the history."""
    code = list(rs.SOURCES).index(key[0]) * len(rs.RULES) + rs.RULES.index(key[1:])
    minute = m["t"][q["fill"]] // data.MIN
    new = np.r_[True, minute[1:] != minute[:-1]]
    place = np.arange(len(minute)) - np.maximum.accumulate(np.where(new, np.arange(len(minute)), 0))
    if len(place) and place.max() > 999:
        raise ValueError("more than a thousand signals in a minute")
    return minute * 1_000_000 + code * 1000 + place


def situations(directory, m, symbol):
    found = loads(directory, "audit-situations.json")
    if found["failed_checks"]:
        raise SystemExit("trades failed the second reading: nothing stored")
    sig = rs.signals(m, rs.sources(m, rc.load(directory)[1]))
    with np.load(Path(directory) / "neural-signals.npz") as f:
        who, x, names = f["who"], f["x"], f["names"].tolist()
    with np.load(Path(directory) / "situations-trades.npz") as z, Store(rs.STRATEGY, symbol, m) as store:
        for key, q in sig.items():
            name = rs.title(*key)
            if key[0] not in rn.META_SOURCES or f"{name}|BASE" not in z.files:
                continue
            ids = signal_numbers(m, key, q)
            at = np.flatnonzero((who == (list(rs.SOURCES).index(key[0]), rs.SITUATIONS.index(key[1]), "FT".index(key[2]))).all(1))
            if len(at) != len(ids):
                raise ValueError("indicators of other signals")
            kind, _, tf = key[0].partition("_")

            def rows():
                for role in ("BASE", "WF", "2026"):
                    if f"{name}|{role}" not in z.files:
                        continue
                    for k, v, j, why, price, gross, net, paid, worst in z[f"{name}|{role}"].tolist():
                        k, (goal, d, hold), why = int(k), rs.CONFIGS[int(v)], int(why)
                        px, s = float(q["px"][k]), int(q["side"][k])
                        tp = (q["goal"][k] if np.isfinite(q["goal"][k]) else px * (1 + s * .04)) if goal == "NEXT" else px * (1 + s * goal)
                        yield (f"{name}_{'BASE' if role == 'BASE' else 'WF'}", int(ids[k]), tf.lower() or "-", kind, float(q["level"][k]), datetime.fromtimestamp(int(q["born"][k]) / 1000, timezone.utc),
                               "LONG" if s > 0 else "SHORT", store.at(q["fill"][k]), px, NOTIONAL, float(tp), round(px * (1 - s * d), 1) if d else None, store.at(j), price, WHY[why],
                               NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)

            def reasons():
                table = x[at][:, [names.index(n) for n in SHOWN]]
                for k in range(len(ids)):
                    i = int(q["fill"][k])
                    yield int(ids[k]), {"level": number(q["level"][k], 8), "born_ms": int(q["born"][k]), "signal_ms": int(m["t"][i]), "signal_price": number(m["c"][i - 1], 8),
                                        "side": int(q["side"][k]), "values": {n: number(v, 4) for n, v in zip(SHOWN, table[k])}, "checks": list(rs.CHECKS)}
            store.write(rows())
            store.explain(reasons())
        store.settings(found["records"], found["configs"])


# ------------------------------------------------------------------ grids

def checked_grid_trades(market, t, value, parts):
    """Trades with side, funding and results; stops when one could not have happened or the account does not add up."""
    m = market.m
    i, j = t[:, 0].astype("i8"), t[:, 1].astype("i8")
    price, out, w, rung, why = t[:, 2], t[:, 3], t[:, 4], t[:, 5], t[:, 7]
    s = t[:, 8]
    F = np.cumsum(np.nan_to_num(m["funding"]) * m["o"])
    paid = s * (F[j] - F[i]) * w / price
    at_market = (parts == "DCA") & (rung == 1)
    inside = np.where(at_market, price == m["o"][i], np.where(s > 0, m["l"][i] < price, m["h"][i] > price))
    stop = np.where(s > 0, m["l"][j] <= out + 1e-9 * out, m["h"][j] >= out - 1e-9 * out)
    target = np.where(s > 0, m["h"][j] > out, m["l"][j] < out)
    left = np.where(why == 1, target & (j > i), np.where(why == 2, stop, (j == len(m["t"]) - 1) & (out == m["c"][-1])))
    if not (inside & left & (j >= i)).all():
        raise SystemExit(f"{(~inside).sum()} entries and {(~left).sum()} exits do not agree with the minutes")
    gross = s * (out / price - 1) * w
    fee = np.where(at_market, MARKET, MAKER) * w + np.where(why == 1, MAKER, np.where(why == 2, MARKET, 0)) * out * w / price
    net = gross - fee - paid
    if abs(net.sum() - value) > 1e-6:
        raise SystemExit(f"trades sum to {net.sum()}, the account holds {value}")
    return i, j, s, price, out, w, rung, why, gross, net


def grids(directory, m, symbol):
    found = loads(directory, "audit-grids.json")
    market = rg.Market(m, rg.levels_of(m, directory))
    todo = rg.strategies()
    with Store(rg.STRATEGY, symbol, m) as store:
        for number_, rec in enumerate(found["records"]):
            name = rec["strategy"]
            kind, side, end, start, settings = todo[name]
            labels = [rg.name_of(kind, x) for x in settings]
            for role, label in (("BASE", rec["default"]["setting"]), ("BEST", rec["holdout"]["setting"])):
                setting = settings[labels.index(label)]
                value, _, _, t = market.run(kind, side, end, start, setting, True)
                i, j, s, price, out, w, rung, why, gross, net = checked_grid_trades(market, t, value[-1] * (2 if side == "N" else 1), kind)
                first = (number_ * 2 + (role == "BEST")) * 1_000_000_000
                step = "V" if setting[0] == "V" else f"{setting[0] * 100:g}%"

                def rows():
                    for k in range(len(i)):
                        size = NOTIONAL * w[k]
                        yield (f"{name}_{role}", first + k, step, "GRID" if kind == "GRID" else "DCA", float(t[k, 6]), store.at(i[k]), "LONG" if s[k] > 0 else "SHORT", store.at(i[k]), float(price[k]),
                               float(size), float(out[k]) if why[k] == 1 else None, float(out[k]) if why[k] == 2 else None, store.at(j[k]), float(out[k]),
                               {1: "TP", 2: "SL", 4: "END"}[int(why[k])], float(NOTIONAL * gross[k]), float(NOTIONAL * (gross[k] - net[k])), float(NOTIONAL * net[k]))
                store.write(rows())
                store.explain((first + k, {"anchor": number(t[k, 6], 8), "order": int(rung[k]), "orders": int(setting[1]), "share": number(w[k], 3), "side": int(s[k]),
                                           "setting": label, "signal_ms": int(m["t"][i[k]]), "values": {}, "checks": ["order_reached", "exit_reached", "account_adds_up"]}) for k in range(len(i)))
        store.settings(found["records"], found["configs"])


# ------------------------------------------------------------------ networks

def networks(directory, m, symbol):
    found = loads(directory, "audit-neural.json")
    with np.load(Path(directory) / "neural-inputs.npz") as f:
        x, names = f["x"], f["names"].tolist()
    with np.load(Path(directory) / "neural-signals.npz") as f:
        z, zx, znames = {k: f[k] for k in ("fill", "who", "px")}, f["x"], f["names"].tolist()
    out = {}
    for model in rn.PRICE_MODELS + rn.META_MODELS:
        file = Path(directory) / f"neural-{model}.npz"
        if file.exists():
            with np.load(file) as f:
                out[model] = f["out"]
    with np.load(Path(directory) / "neural-trades.npz") as f, Store(rn.STRATEGY, symbol, m) as store:
        told, order = {}, [r["strategy"] for r in found["records"]]

        def rows():
            for key in f.files:
                name, role = key.split("|")
                _, model, what = name.split("_")
                meta = model in rn.META_MODELS
                column = list(rn.META_EXITS).index(what) if meta else 0 if model == "POLICY" else rn.HORIZONS.index(int(what[:-1]) * 60)
                goal, stop, _ = rn.META_EXITS[what] if meta else (None, 0, 0)
                for r in f[key].tolist():
                    t = dict(zip(ut.TRADE_FIELDS, r))
                    i, j, s, k = (int(t[a]) for a in ("entry", "exit", "side", "signal"))
                    one = (order.index(name) + 1) * 10_000_000 + k
                    px = float(z["px"][k]) if meta else float(m["o"][i])
                    told[one] = (model, column, k, i, s)
                    yield (f"{name}_{'BASE' if role == 'BASE' else 'WF'}", one, what.lower(), model, px, store.at(i), "LONG" if s > 0 else "SHORT", store.at(i), px, NOTIONAL,
                           px * (1 + s * goal) if meta else None, round(px * (1 - s * stop), 1) if stop else None, store.at(j), px * (1 + s * t["gross"]), WHY[int(t["reason"])],
                           NOTIONAL * t["gross"], NOTIONAL * (t["gross"] - t["net"]), NOTIONAL * t["net"])
        store.write(rows())

        def reasons():
            for one, (model, column, k, i, s) in told.items():
                meta = model in rn.META_MODELS
                table, titles = (zx, znames) if meta else (x, names)
                d = {"model": model, "forecast": number(out[model][k, column], 4), "signal_ms": int(m["t"][i]), "side": s, "checks": ["past_only", "fill_is_next_open", "result_adds_up"],
                     "values": {n: number(table[k, titles.index(n)], 4) for n in SHOWN if n in titles}}
                if meta:
                    d.update(source=list(rs.SOURCES)[z["who"][k, 0]], situation=rs.SITUATIONS[z["who"][k, 1]], way="FT"[z["who"][k, 2]])
                yield one, d
        store.explain(reasons())
        store.settings([dict(r, learning=found["learning"].get(r["strategy"].split("_")[1])) for r in found["records"]], found["configs"])


def main(directory, *parts, symbol="BTCUSDT"):
    m = data.load(directory)
    todo = {"situations": situations, "grids": grids, "networks": networks}
    for name in parts or todo:
        todo[name](directory, m, symbol)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    main(*sys.argv[1:])
