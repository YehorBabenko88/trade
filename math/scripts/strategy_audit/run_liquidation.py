"""The level situations again without any stop, but a position whose margin is gone is closed by the exchange.

    python -m strategy_audit.run_liquidation assess <directory> [processes]   (audit-liquidation.json, liquidation-trades.npz)
    python -m strategy_audit.run_liquidation check <directory>                (a second reading of the stored trades)
    python -m strategy_audit.run_liquidation publish <directory>              (POSTGRES_DSN; ``level_liquidation 1.0``)

Signals, take-profits and costs are those of ``run_situations``. The order is the same 100 USD of position; the margin set
aside for it is ``100 / LEVERAGE`` USD, isolated: a loss never touches the rest of the account and nothing is added to it.

* LIQUIDATION. Bybit closes an isolated position when its loss reaches the margin less the maintenance margin (0.5 % of the
  position for BTCUSDT): at ``entry * (1 -+ (1 / leverage - 0.005))``. The WHOLE margin is then lost, whatever the market
  does next: the result is ``-1 / leverage`` and the fees. Looked at first within a minute, and also in the minute of entry.
  The exchange compares its mark price, the history here has the last price: a spike of the last price alone would not
  liquidate, so the counts are an upper estimate.
* There is no other stop. ``1x`` is a position without borrowed money: a long can only be closed by a fall to nearly zero.
* Longest holding time: none, or 7 days. Funding is paid from the free balance and does not move the liquidation price.

The setting reported for the whole history is 1 % net take-profit, 10x, no time limit. Everything else (choice on the past
only, half year by half year; 2026 sealed; entries at any other time of the month beside it) is as in ``run_situations``.
``pooled`` adds up all signals of all strategies for each setting. Written before any result was looked at.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, run_clusters as rc, run_situations as rs, stats

STRATEGY = ("level_liquidation", "1.0")
LEVERAGE = (1, 2, 3, 5, 10, 20, 25, 50, 100)
MAINTENANCE = rs.MAINTENANCE
HOLDS = (0, 7 * rs.DAYS)
CONFIGS = tuple((goal, lev, hold) for goal in rs.GOALS for lev in LEVERAGE for hold in HOLDS)
DEFAULT = CONFIGS.index((.0115, 10, 0))
CHECKS = ("known_before_fill", "fill_price", "exit_matches_prices", "margin_is_the_most_lost", "result_adds_up")
LIQUIDATED = engine.SL


def label(k):
    goal, lev, hold = CONFIGS[k]
    return f"tp{goal if goal == 'NEXT' else f'{goal * 100:g}'}/{lev}x/{f'{hold // rs.DAYS}d' if hold else 'open'}"


class Market(rs.Market):
    configs, default, label = CONFIGS, DEFAULT, staticmethod(label)
    beside = tuple(CONFIGS.index((.0115, lev, hold)) for lev in LEVERAGE for hold in HOLDS)

    def exits(self, q, configs=None):
        """As of a stop at the liquidation price that always fills at the price where nothing of the margin is left."""
        configs = self.configs if configs is None else configs
        rows, why, out = super().exits(q, tuple((goal, 1 / lev - MAINTENANCE, hold) for goal, lev, hold in configs))
        for c, (_, lev, _) in enumerate(configs):
            out[:, c] = np.where(why[:, c] == LIQUIDATED, q["px"] * (1 - q["side"] / lev), out[:, c])
        return rows, why, out


def verify(m, q, trades, sample=250, seed=0):
    """(trades, checks) for a sample, by slices of the raw minutes; shares no code with the simulation."""
    pick = np.random.default_rng(seed).permutation(len(trades))[:sample]
    out = []
    for k, v, j, why, price, gross, net, paid, worst in trades[pick]:
        k, j, (goal, lev, hold) = int(k), int(j), CONFIGS[int(v)]
        i, s, px = int(q["fill"][k]), int(q["side"][k]), float(q["px"][k])
        good = [q["start"][k] <= i and m["t"][i] - m["t"][i - 1] == 60_000 and q["born"][k] < m["t"][i],
                (m["l"][i] <= px if s > 0 else m["h"][i] >= px) if q["rests"] else px == m["o"][i]]
        tp = (q["goal"][k] if np.isfinite(q["goal"][k]) else px * (1 + s * .04)) if goal == "NEXT" else px * (1 + s * goal)
        dead = px * (1 - s * (1 / lev - .005))
        hi, lo = m["h"][i:j + 1], m["l"][i:j + 1]
        won = (hi > tp) if s > 0 else (lo < tp)
        ahead = (lo - dead) * s if s > 0 else (hi - dead) * s                    # what is left before the liquidation; one tick of rounding
        if q["rests"]:
            won[0] = False
        if why == engine.TP:
            fine = won[-1] and not won[:-1].any() and ahead.min() > -.051 and abs(price / tp - 1) < 1e-9
        elif why == LIQUIDATED:
            fine = ahead[-1] <= .051 and (j == i or ahead[:-1].min() > -.051) and not won[:-1].any() and abs(gross + 1 / lev) < 1e-9
        else:
            fine = not won.any() and ahead.min() > -.051 and price == m["c"][j] and (j == len(m["t"]) - 1 or hold and m["t"][j] < m["t"][i] + hold * 60_000 <= m["t"][j + 1])
        good.append(bool(fine))
        good.append(gross >= -1 / lev - 1e-9)
        f = m["funding"][i + 1:j + 1]
        ok = np.isfinite(f)
        owed = s * float((f[ok] * m["o"][i + 1:j + 1][ok]).sum()) / px
        fee = (.0002 if q["rests"] else .00075) + (.0002 if why == engine.TP else .00075) * price / px
        good.append(abs(paid - owed) < 1e-7 and abs((price / px - 1) * s - fee - owed - net) < 1e-7)
        out.append(good)
    return pick, np.array(out, bool).reshape(-1, len(CHECKS))


# ------------------------------------------------------------------ run

def _start(directory):
    global MARKET, SIGNALS, TABLE
    m = data.load(directory)
    MARKET, SIGNALS = Market(m), rs.signals(m, rs.sources(m, rc.load(directory)[1]))
    with np.load(Path(directory) / "liquidation-usual.npz") as z:
        TABLE = int(z["first"]), z["table"]


def sums(market, q):
    """For the pooled view: per setting (trades, liquidated, won, open, sum gross, sum net, sum of the others) by year, and daily values."""
    m, n = market.m, len(q["fill"])
    j, why, price = market.exits(q)
    year = m["t"][q["fill"]].astype("datetime64[ms]").astype("datetime64[Y]").astype(int) - 50
    years = 1 + int(m["t"][-1:].astype("datetime64[ms]").astype("datetime64[Y]").astype(int)[0]) - 50
    table, daily = np.zeros((len(market.configs), years, 7)), np.zeros((len(market.configs), len(market.days)))
    for c in range(len(market.configs)):
        gross, net, paid = market.result(q, j[:, c], why[:, c], price[:, c])
        for f, x in enumerate((np.ones(n), why[:, c] == LIQUIDATED, net > 0, why[:, c] == engine.GAP, gross, net, paid)):
            table[c, :, f] = np.bincount(year, x, years)
        daily[c] = market.daily(q, j[:, c], net)
    return table, daily


def _job(job):
    key, trials = job
    q = SIGNALS[key]
    record, save, rows = rs.one(MARKET, rs.title(*key), q, TABLE, trials)
    for x in (record["default"], record["default_one_at_a_time"], record.get("walk_forward"), record.get("holdout")):
        if x:
            x.pop("leverage", None)
    bad = {}
    for role, x in save.items():
        for c, count in zip(CHECKS, (~verify(MARKET.m, q, x)[1]).sum(0)):
            if count:
                bad[f"{role}:{c}"] = int(count)
    record["failed_checks"], record["checked"] = bad, int(sum(min(250, len(x)) for x in save.values()))
    return key, record, save, rows, sums(MARKET, q)


def pooled(market, parts):
    """Every setting over all signals of a group of strategies: the result per trade, per margin, before 2026 and in it."""
    table, daily = sum(p[0] for p in parts), sum(p[1] for p in parts)
    cut = np.searchsorted(market.days * data.DAY, evaluate.ms(evaluate.HOLDOUT))
    last = 2026 - 2020
    out = []
    for c, (goal, lev, hold) in enumerate(CONFIGS):
        old, new = table[c, :last].sum(0), table[c, last:].sum(0)
        row = {"config": label(c), "goal": goal, "leverage": lev, "hold_days": hold // rs.DAYS}
        for name, x, d in (("before", old, daily[c, :cut]), ("in_2026", new, daily[c, cut:])):
            n = max(x[0], 1)
            row[name] = {"trades": int(x[0]), "liquidated": round(x[1] / n, 4), "won": round(x[2] / n, 4), "open": int(x[3]), "gross_bps": rs.bps(x[4] / n), "net_bps": rs.bps(x[5] / n),
                         "net_usd": round(100 * x[5], 0), "of_margin_pct": round(100 * lev * x[5] / n, 3), "ci": rs.interval(d, x[0])}
        row["years"] = {2020 + y: [int(table[c, y, 0]), rs.bps(table[c, y, 5] / max(table[c, y, 0], 1)), round(table[c, y, 1] / max(table[c, y, 0], 1), 4)] for y in range(table.shape[1])}
        out.append(row)
    return out


def assess(directory, workers=3):
    from concurrent.futures import ProcessPoolExecutor
    from .seconds import low_priority
    sys.stdout.reconfigure(encoding="utf-8")
    low_priority()
    m = data.load(directory)
    market = Market(m)
    sig = rs.signals(m, rs.sources(m, rc.load(directory)[1]))
    first, table = rs.usual(market)
    np.savez(Path(directory) / "liquidation-usual.npz", first=first, table=table)
    keys = [k for k, q in sig.items() if len(q["fill"]) >= 100]
    trials = evaluate.TRIALS + len(keys) * (len(CONFIGS) + len(rs.CONFIGS))
    print(len(keys), "strategies,", len(keys) * len(CONFIGS), "configurations,", sum(len(sig[k]["fill"]) for k in keys), "signals", flush=True)
    del sig
    records, configs, trades, parts = [], {}, {}, {}
    with ProcessPoolExecutor(workers, initializer=_start, initargs=(directory,)) as pool:
        for key, record, save, rows, part in pool.map(_job, [(k, trials) for k in keys]):
            records.append(record)
            configs[record["strategy"]] = rows
            trades.update({f"{record['strategy']}|{role}": x for role, x in save.items()})
            parts[key] = part
            d, w, h = record["default"], record.get("walk_forward") or {}, record.get("holdout") or {}
            print(f"{record['strategy']:<30}{d['trades']:>7} n{d['net_bps']} liq{d['stop_rate']} edge{d['edge_bps']}{d['edge_ci']} | wf n{w.get('valued_bps')} {w.get('net_ci')} dsr{w.get('dsr')}"
                  f" | 2026 n{h.get('net_bps')} | {record['verdict']} {record['failed_checks'] or ''}", flush=True)
    np.savez_compressed(Path(directory) / "liquidation-trades.npz", **trades)
    groups = {"ALL": pooled(market, list(parts.values()))}
    for place in (0, 1):
        for name in dict.fromkeys(k[place] for k in keys):
            groups[name] = pooled(market, [p for k, p in parts.items() if k[place] == name])
    bad = {f"{r['strategy']}|{c}": n for r in records for c, n in r["failed_checks"].items()}
    out = {"records": records, "configs": configs, "pooled": groups, "checked": sum(r["checked"] for r in records), "failed_checks": bad, "minutes_until": int(m["t"][-1])}
    (Path(directory) / "audit-liquidation.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(out["checked"], "trades read again; failed:", bad or "none", flush=True)
    print("verdicts:", {v: sum(r["verdict"] == v for r in records) for v in stats.VERDICTS})
    for row in groups["ALL"]:
        if row["goal"] == .0115:
            print(row["config"], row["before"], row["in_2026"], flush=True)


def check(directory, sample=400):
    m, file = data.load(directory), Path(directory) / "audit-liquidation.json"
    sig = {rs.title(*k): q for k, q in rs.signals(m, rs.sources(m, rc.load(directory)[1])).items()}
    out, total, bad = json.loads(file.read_text(encoding="utf-8")), 0, {}
    with np.load(Path(directory) / "liquidation-trades.npz") as z:
        for name in z.files:
            ok = verify(m, sig[name.split("|")[0]], z[name], sample, seed=7)[1]
            total += len(ok)
            for c, count in zip(CHECKS, (~ok).sum(0)):
                if count:
                    bad[f"{name}:{c}"] = int(count)
    out["checked"], out["failed_checks"] = total, bad
    file.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(total, "trades read again; failed:", bad or "none")


def publish(directory, symbol="BTCUSDT"):
    from . import run_neural as rn
    from .publish_research import NOTIONAL, Store, WHY, loads, number, signal_numbers
    found = loads(directory, "audit-liquidation.json")
    if found["failed_checks"]:
        raise SystemExit("trades failed the second reading: nothing stored")
    m = data.load(directory)
    sig = rs.signals(m, rs.sources(m, rc.load(directory)[1]))
    why_of = {**WHY, LIQUIDATED: "LIQ"}
    own = lambda name: "LQ_" + name[3:]                                          # noqa: E731  the journal of ``run_situations`` has the LS_ names
    with np.load(Path(directory) / "liquidation-trades.npz") as z, Store(STRATEGY, symbol, m, replace=True) as store:
        for key, q in sig.items():
            name = rs.title(*key)
            if key[0] not in rn.META_SOURCES or f"{name}|BASE" not in z.files:
                continue
            ids, (kind, _, tf) = signal_numbers(m, key, q), key[0].partition("_")

            def rows():
                for role in ("BASE", "WF", "2026"):
                    if f"{name}|{role}" not in z.files:
                        continue
                    for k, v, j, why, price, gross, net, paid, worst in z[f"{name}|{role}"].tolist():
                        k, (goal, lev, hold) = int(k), CONFIGS[int(v)]
                        px, s = float(q["px"][k]), int(q["side"][k])
                        tp = (q["goal"][k] if np.isfinite(q["goal"][k]) else px * (1 + s * .04)) if goal == "NEXT" else px * (1 + s * goal)
                        dead = px * (1 - s * (1 / lev - MAINTENANCE))
                        yield (f"{own(name)}_{'BASE' if role == 'BASE' else 'WF'}", int(ids[k]), tf.lower() or "-", kind, float(q["level"][k]), datetime.fromtimestamp(int(q["born"][k]) / 1000, timezone.utc),
                               "LONG" if s > 0 else "SHORT", store.at(q["fill"][k]), px, NOTIONAL, float(tp), round(float(dead), 1), store.at(j), price, why_of[int(why)],
                               NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
            store.write(rows())
            store.explain((int(ids[k]), {"level": number(q["level"][k], 8), "born_ms": int(q["born"][k]), "signal_ms": int(m["t"][q["fill"][k]]), "signal_price": number(m["c"][q["fill"][k] - 1], 8),
                                         "side": int(q["side"][k]), "values": {}, "checks": list(CHECKS)}) for k in range(len(ids)))
        store.settings([dict(r, strategy=own(r["strategy"])) for r in found["records"]], {own(k): v for k, v in found["configs"].items()})


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4) or sys.argv[1] not in ("assess", "check", "publish"):
        raise SystemExit(__doc__)
    {"assess": assess, "check": check, "publish": publish}[sys.argv[1]](sys.argv[2], *map(int, sys.argv[3:]))
