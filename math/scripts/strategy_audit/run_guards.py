"""Entry guards on the trades of the strategy audit: do the entries meet their strategies' own conditions?

    python -m strategy_audit.run_guards all <directory> [--symbol BTCUSDT] [--out <report directory>]
    python -m strategy_audit.run_guards scalp|levels|micro|poc|rules <directory> [...]
    python -m strategy_audit.run_guards journal <directory> <trades.csv> [...]
    python -m strategy_audit.run_guards journal-export <trades.csv> [SYMBOL]          (POSTGRES_DSN, read only)

``<directory>`` holds ``minutes.npz`` (``data.export`` on the database machine, or
``cache_minutes`` from Bybit's public trade CSVs) and, if present,
``book-minutes/`` (``books``). The trades are made here by the audit's own code
(``signals``, ``levels``, ``engine``, the micro agents, ``poc_reversion``,
``rule_replay``) exactly as their runners make them; the conditions are then
checked by ``math_backtest.research.entry_guard`` from the minutes alone.

The report is ``entry-guards.json`` (for Terminan / Grid) and
``entry-guards.md`` in ``--out`` (default: ``<directory>``). Nothing trades.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parents[1]
for p in (HERE, HERE.parent / "python", HERE.parents[1] / "grid"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from math_backtest.research import entry_contracts as ec, entry_guard as eg  # noqa: E402
from strategy_audit import books, data, engine, signals  # noqa: E402

SCHEMA = "math.entry-guards.v1"
SCALP_TF = (5, 15, 60, 240)
SCALP_HOLD, SCALP_BUFFER = 48, .25            # the default variant of run_scalp
GENERATORS = {"SWEEP_RECLAIM": lambda b, step: signals.sweep_reclaim(b), "BREAKOUT_RETEST_VOLUME": signals.breakout_retest,
              "VOL_EXPANSION_CONTINUATION": lambda b, step: signals.expansion(b), "POC_RECLAIM": signals.poc_reclaim}
LEVEL_CHOICES = ("", "delta_with", "volume_spike")
MICRO_TF = (15, 60)
FRESH = eg.Condition("signal_known_before_fill", {"next": True, "max_delay_minutes": 1}, "",
                     "заявка исполнена не позже чем через минуту после сигнала (не после дыры в данных)",
                     policy=True, name="fill_not_stale")


def entries_from_trades(m, tr, signal_ms, level=None, group=None):
    """``engine.Trades`` -> ``entry_guard.Entries``; ``signal_ms`` / ``level`` are per signal row."""
    px = m["o"][tr.entry]
    sig = np.asarray(signal_ms, "f8")[tr.signal]
    return eg.Entries(side=tr.side, entry_ms=m["t"][tr.entry], signal_ms=sig, entry_price=px,
                      stop=px * (1 - tr.side * tr.stop_dist), take_profit=px * (1 + tr.side * tr.tp_dist),
                      hold_minutes=tr.hold, exit_ms=m["t"][tr.exit],
                      level=None if level is None else np.asarray(level, "f8")[tr.signal],
                      extra={} if group is None else {"group": np.asarray(group)[tr.signal]})


def with_fresh(contract, tf=None):
    """The contract plus the policy checks of the data: a fill not later than a minute after the signal and,
    for bar strategies, no hole in the 20 bars before the signal."""
    more = (FRESH,)
    if tf:
        more += (eg.Condition("contiguous_before", {"tf": tf, "bars": 20}, "",
                              "20 баров до сигнала идут без дыры в данных", policy=True, name="no_hole_before_signal"),)
    return eg.Contract(contract.strategy, contract.description, (*contract.conditions, *more), contract.sources,
                       contract.data, contract.notes)


def scalp(m):
    out = []
    for tf in SCALP_TF:
        b = data.resample(m, tf)
        contracts = ec.scalp_contracts(tf)
        for name, make in GENERATORS.items():
            s = make(b, tf * data.MIN)
            stop, target, reach = signals.policy_exits(b, s, SCALP_HOLD, SCALP_BUFFER)
            tr = engine.simulate(m, b["i1"][s.bar], s.side, stop, target, np.full(len(s), SCALP_HOLD * tf), max_reach=reach)
            e = entries_from_trades(m, tr, b["t"][s.bar] + tf * data.MIN, s.level)
            out.append((with_fresh(contracts[name], tf), e, {"signals": len(s), "trades": len(tr)}))
    return out


def levels(m, book=None):
    from strategy_audit import levels as lv, run_levels
    from strategy_audit.levels import Tape
    try:
        L, tape = lv.Levels(m), Tape(m)
    except IndexError as exc:            # levels._table fails on a family without events (reported, not fixed here)
        print("LEVELS FAILED:", repr(exc), flush=True)
        return [(eg.Contract("LEVEL_* (levels.Levels failed)", f"levels.Levels raised {exc!r}", ()),
                 eg.Entries(side=np.zeros(0), entry_ms=np.zeros(0)), {"error": repr(exc)[:300]})]
    kinds = {"LEVEL_BREAKOUT": lv.BREAK, "LEVEL_FALSE_BREAKOUT": lv.FALSE, "LEVEL_RETEST": lv.RETEST}
    out = []
    for name, kind in kinds.items():
        for family, e in L.events.items():
            mine = np.flatnonzero(e["kind"] == kind)
            if not len(mine):
                continue
            x = lv.features(L, tape, book, family)
            hold = run_levels.holding(family)
            stop = run_levels.stops(e, .25)
            raw = m["o"][np.minimum(e["fill"], len(m["t"]) - 1)]
            floor = engine.min_target(e["dir"], raw * (1 + e["dir"] * engine.COSTS.slip_bps / 1e4), stop, hold)
            goal = L.target(family, floor)
            for choice in LEVEL_CHOICES:
                ok = np.ones(len(mine), bool)
                for part in filter(None, choice.split("+")):
                    with np.errstate(invalid="ignore"):
                        ok &= np.asarray(lv.CONFIRMATIONS[part](x), bool)[mine]
                k = mine[ok]
                k = k[np.argsort(e["fill"][k], kind="stable")]
                if not len(k):
                    continue
                tr = engine.simulate(m, e["fill"][k], e["dir"][k], stop[k], goal[k], np.full(len(k), hold))
                en = entries_from_trades(m, tr, e["t"][k], e["level"][k])
                c = ec.level_contract(name, family, tuple(filter(None, choice.split("+"))))
                out.append((with_fresh(c, lv.FAMILIES[family][1]), en, {"events": int(len(mine)), "selected": int(len(k)), "trades": len(tr)}))
    return out


def micro(m):
    from strategy_audit.run_templates import TOKENS, agent_events, bar_trades
    out = []
    for tf in MICRO_TF:
        b = data.resample(m, tf)
        for token, at in agent_events(b).items():
            side = np.zeros(len(b["t"]), "i8")
            side[at] = TOKENS[token]
            k = np.flatnonzero(side)
            tr = bar_trades(m, b, side, tf)          # held one bar, as the audit's default
            e = entries_from_trades(m, tr, b["t"][k] + tf * data.MIN)
            out.append((with_fresh(ec.micro_contract(token, tf), tf), e, {"signals": int(len(k)), "trades": len(tr)}))
    return out


def _poc_rows(m):
    """Contiguous minutes for ``poc_reversion``: a minute absent inside a stored day had no trades
    (quiet); a minute of a day that is not stored at all is missing."""
    t = m["t"]
    days = set((t // data.DAY).tolist())
    pos = {int(x): i for i, x in enumerate(t.tolist())}
    rows = []
    for ts in range(int(t[0]), int(t[-1]) + data.MIN, data.MIN):
        i = pos.get(ts)
        if i is None:
            rows.append([ts, 0, 0, 0, 0, "quiet" if ts // data.DAY in days else "missing", 0, 0, 0])
            continue
        vol = float(m["buy"][i] + m["sell"][i])
        poc = float(m["poc"][i])
        ok = np.isfinite(vol) and vol > 0 and np.isfinite(poc) and m["l"][i] - 1e-8 <= poc <= m["h"][i] + 1e-8
        rows.append([ts, *(float(m[k][i]) for k in "ohlc"), "bar" if ok else "quiet", poc if ok else 0,
                     vol if ok else 0, float(m["buy"][i] - m["sell"][i]) if ok else 0])
    return rows


def poc(m, symbol):
    from math_backtest import poc_reversion
    from math_backtest.journal import MAX_STEP_MINUTES, STEP_SCHEMA
    rows, state, closed = _poc_rows(m), None, []
    for a in range(0, len(rows), MAX_STEP_MINUTES):
        got = poc_reversion.run_step({"schema": STEP_SCHEMA, "symbol": symbol, "state": state,
                                      "candles": rows[a:a + MAX_STEP_MINUTES]})
        state, closed = got["state"], closed + got["closed"]
    out = []
    for variant in poc_reversion.VARIANTS:
        tt = sorted((x for x in closed if x["variant"] == variant), key=lambda x: x["entry_time"])
        side = np.array([1 if x["direction"] == "LONG" else -1 for x in tt], "i8")
        f = lambda key: np.array([x[key] for x in tt], "f8")  # noqa: E731
        e = eg.Entries(side=side, entry_ms=f("entry_time"), signal_ms=f("entry_time"), entry_price=f("entry_price"),
                       stop=f("stop_loss"), take_profit=f("take_profit"), hold_minutes=np.full(len(tt), 30.0),
                       exit_ms=f("exit_time"), extra={"level_start": f("level_start")})
        c = ec.POC_REVERSION
        conds = c.conditions + ((ec.POC_REVERSION_FLOW,) if variant == "FLOW" else ())
        c = eg.Contract(f"{c.strategy}/{variant}", c.description, conds, c.sources)
        out.append((with_fresh(c), e, {"trades": len(tt), "net_usd": round(sum(x["net_pnl"] for x in tt), 2)}))
    return out


def _rule_rows(m):
    for i in range(len(m["t"])):
        d = m["buy"][i] - m["sell"][i]
        yield int(m["t"][i]), [float(m["o"][i]), float(m["h"][i]), float(m["l"][i]), float(m["c"][i]), float(m["v"][i]),
                               float(d) if np.isfinite(d) else None, float(m["n"][i]) if np.isfinite(m["n"][i]) else None,
                               float(m["poc"][i]) if np.isfinite(m["poc"][i]) else None, None, None]


DEFAULT_RULES = {"weekly_toward_delta": None, "smc_default": '{"kind": "smc", "smc": {}}'}


def rules(m, texts=None):
    from math_backtest import rule_replay
    out = []
    for name, text in (texts or DEFAULT_RULES).items():
        rule, fields = rule_replay.normalize(text if text is not None else json.dumps(rule_replay.DEFAULT))
        orders = []
        rule_replay.run(_rule_rows(m), rule, fields, orders.append)
        side = np.array([1 if o["side"] == "LONG" else -1 for o in orders], "i8")
        f = lambda key: np.array([o[key] for o in orders], "f8")  # noqa: E731
        extra = {}
        level = None
        if rule["kind"] == "smc":
            z = [o.get("smc_zone") or {} for o in orders]
            extra = {k: np.array([x.get(src, np.nan) for x in z], "f8") for k, src in
                     (("zone_low", "low"), ("zone_high", "high"), ("zone_known_ms", "known_ms"))}
            level = np.where(side > 0, extra["zone_low"], extra["zone_high"]) if len(orders) else None
        e = eg.Entries(side=side, entry_ms=f("entry_ms"), signal_ms=f("entry_ms"), entry_price=f("entry_price"),
                       stop=f("stop_loss"), take_profit=f("take_profit"),
                       hold_minutes=np.full(len(orders), float(rule["max_holding_minutes"])), exit_ms=f("exit_ms"),
                       level=level, extra=extra)
        out.append((with_fresh(ec.rule_contract(rule, name)), e, {"trades": len(orders)}))
    return out


JOURNAL_SQL = """COPY (SELECT strategy_id,strategy_version,variant,level_id,timeframe,level_type,level_price,
  (extract(epoch FROM level_start)*1000)::bigint,direction,(extract(epoch FROM entry_ts)*1000)::bigint,entry_price,
  take_profit,stop_loss,(extract(epoch FROM exit_ts)*1000)::bigint
  FROM strategy_journal_trades WHERE symbol=%s AND exit_ts IS NOT NULL ORDER BY strategy_id,entry_ts) TO STDOUT (FORMAT csv, HEADER)"""
JOURNAL_COLUMNS = ("strategy_id", "strategy_version", "variant", "level_id", "timeframe", "level_type", "level_price",
                   "level_start_ms", "direction", "entry_ms", "entry_price", "take_profit", "stop_loss", "exit_ms")
TF_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440, "1w": 10080, "1M": None}


def journal_export(target, symbol="BTCUSDT"):
    """Closed journal trades of ``symbol`` to CSV, read only."""
    import psycopg
    with psycopg.connect(os.environ["POSTGRES_DSN"], options="-c default_transaction_read_only=on") as con, \
            open(target, "wb") as fh, psycopg.ClientCursor(con) as cur, cur.copy(JOURNAL_SQL, (symbol,)) as copy:
        for chunk in copy:
            fh.write(bytes(chunk))


def journal(m, path):
    """Journal trades (``journal-export``) checked against the journal strategies' contracts."""
    with open(path, newline="", encoding="utf-8") as fh:
        r = csv.reader(fh)
        head = next(r)
        rows = [dict(zip(head, x)) for x in r]
    contracts = ec.journal_contracts()
    out = []
    for sid in sorted({x["strategy_id"] for x in rows}):
        c = contracts.get(sid)
        mine = [x for x in rows if x["strategy_id"] == sid]
        if c is None:
            out.append((eg.Contract(sid, "нет контракта", ()), eg.Entries(side=np.zeros(0), entry_ms=np.zeros(0)),
                        {"trades": len(mine), "note": "no contract"}))
            continue
        fl = lambda k: np.array([float(x[k]) if x[k] not in ("", None) else np.nan for x in mine], "f8")  # noqa: E731
        side = np.array([1 if x["direction"].upper() in ("LONG", "BUY") else -1 for x in mine], "i8")
        group = np.array([f"{x['variant']}/{x['level_id']}" if sid == "legacy_grid" else x["variant"] for x in mine])
        minutes = np.array([TF_MINUTES.get(x["timeframe"]) or np.nan for x in mine], "f8")
        entry = fl("entry_ms")
        e = eg.Entries(side=side, entry_ms=entry // data.MIN * data.MIN, signal_ms=entry // data.MIN * data.MIN,
                       entry_price=fl("entry_price"), stop=fl("stop_loss"), take_profit=fl("take_profit"),
                       exit_ms=fl("exit_ms"), level=fl("level_price"),
                       extra={"group": group, "level_start": fl("level_start_ms"), "period_minutes": minutes,
                              "level_type": np.array([x["level_type"] for x in mine])})
        out.append((c, e, {"trades": len(mine)}))
    return out


def run(m, jobs, book=None):
    market = eg.Market(m, book)
    results, contracts = [], {}
    for contract, e, info in jobs:
        began = time.time()
        v = eg.verify(e, market, contract)
        s = v["summary"]
        s["info"] = {**info, "seconds": round(time.time() - began, 1)}
        results.append(s)
        contracts[contract.strategy] = contract.document()
        print(f"{contract.strategy:55s} {len(e):6d} {s['verdict']:18s}", " ".join(
            f"{r['condition']}={r['fail']}/{r['pass'] + r['fail']}" + (f"(?{r['unknown']})" if r["unknown"] else "")
            for r in s["conditions"]), flush=True)
    return results, contracts


def report(results, contracts, meta, out):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    doc = {"schema": SCHEMA, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **meta,
           "verdicts": {s["strategy"]: {"verdict": s["verdict"], "verdict_ru": s["verdict_ru"],
                                        "policy_verdict": s.get("policy_verdict"), "entries": s["entries"]} for s in results},
           "strategies": results, "contracts": list(contracts.values()), "trading_authorized": False}
    for name, text in (("entry-guards.json", json.dumps(doc, ensure_ascii=False, indent=1, allow_nan=False)),
                       ("entry-guards.md", markdown(doc))):
        part = out / f"{name}.{os.getpid()}.part"
        part.write_text(text, encoding="utf-8")
        os.replace(part, out / name)
    return doc


def markdown(doc):
    lines = [f"# Контроль входов ({doc.get('symbol', '')}, {doc.get('first', '')} — {doc.get('through', '')})", "",
             "| Стратегия | Сделок | Вердикт по условиям | Политика | Нарушения (доля среди проверенных) | Нет данных |",
             "|---|---:|---|---|---|---|"]
    for s in doc["strategies"]:
        bad = ", ".join(f"{r['condition']} {100 * r['violation_share']:.1f} %" for r in s["conditions"]
                        if r["fail"] and not r["policy"]) or "—"
        pol = ", ".join(f"{r['condition']} {100 * r['violation_share']:.1f} %" for r in s["conditions"] if r["fail"] and r["policy"])
        unk = ", ".join(f"{r['condition']} {r['unknown']}" for r in s["conditions"] if r["unknown"]) or "—"
        lines.append(f"| {s['strategy']} | {s['entries']} | {s['verdict_ru']} | {s.get('policy_verdict_ru') or '—'}"
                     f"{(': ' + pol) if pol else ''} | {bad} | {unk} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("what", choices=("all", "scalp", "levels", "micro", "poc", "rules", "journal", "journal-export"))
    ap.add_argument("directory")
    ap.add_argument("trades", nargs="?")
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    if a.what == "journal-export":
        return journal_export(a.directory, a.trades or a.symbol)
    m = data.load(a.directory)
    book = books.load(a.directory) if any((Path(a.directory) / "book-minutes").glob("*.npz")) else None
    jobs = []
    if a.what in ("all", "scalp"):
        jobs += scalp(m)
    if a.what in ("all", "levels"):
        from strategy_audit.levels import Book
        jobs += levels(m, Book(m, book) if book is not None else None)
    if a.what in ("all", "micro"):
        jobs += micro(m)
    if a.what in ("all", "poc"):
        jobs += poc(m, a.symbol)
    if a.what in ("all", "rules"):
        jobs += rules(m)
    if a.what == "journal":
        jobs += journal(m, a.trades)
    iso = lambda ms: datetime.fromtimestamp(int(ms) / 1000, timezone.utc).strftime("%Y-%m-%d")  # noqa: E731
    meta = {"symbol": a.symbol, "first": iso(m["t"][0]), "through": iso(m["t"][-1]), "minutes": int(len(m["t"])),
            "book_rows": 0 if book is None else int(len(book["t"])), "run": a.what}
    results, contracts = run(m, jobs, book)
    report(results, contracts, meta, a.out or a.directory)


if __name__ == "__main__":
    main()
