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
from array import array
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parents[1]
for p in (HERE, HERE.parent / "python", HERE.parents[1] / "grid"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from math_backtest.research import entry_contracts as ec, entry_guard as eg  # noqa: E402
from strategy_audit import books, data, engine, signals  # noqa: E402
from strategy_audit.run_scalp import GENERATORS  # noqa: E402

SCHEMA = "math.entry-guards.v1"
SCALP_TF = (5, 15, 60, 240)
SCALP_HOLD, SCALP_BUFFER = 48, .25            # the default variant of run_scalp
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
    out, days = [], signals.day_profiles(m)
    for tf in SCALP_TF:
        b = data.resample(m, tf)
        contracts = ec.scalp_contracts(tf)
        for name, make in GENERATORS.items():
            s = make(b, tf * data.MIN, days)
            stop, target, reach = signals.policy_exits(b, s, SCALP_HOLD, SCALP_BUFFER)
            tr = engine.simulate(m, b["i1"][s.bar], s.side, stop, target, np.full(len(s), SCALP_HOLD * tf), max_reach=reach,
                                 history=engine.history(tf))
            e = entries_from_trades(m, tr, b["t"][s.bar] + tf * data.MIN, s.level)
            out.append((with_fresh(contracts[name], tf), e, {"signals": len(s), "trades": len(tr)}))
    return out


def levels(m, book=None):
    from strategy_audit import levels as lv, run_levels
    from strategy_audit.levels import Tape
    L, tape = lv.Levels(m), Tape(m)
    kinds = {"LEVEL_BREAKOUT": lv.BREAK, "LEVEL_FALSE_BREAKOUT": lv.FALSE, "LEVEL_RETEST": lv.RETEST, "LEVEL_BOUNCE": lv.BOUNCE}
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
                tr = engine.simulate(m, e["fill"][k], e["dir"][k], stop[k], goal[k], np.full(len(k), hold),
                                     history=engine.history(lv.FAMILIES[family][1]))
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
    """Contiguous minutes for ``poc_reversion`` as Grid gives them (``strategy_journal.POC_SQL``): a minute absent
    inside a stored day had no trades (quiet). A minute of a day that is not stored at all, or one that has prices
    but no POC of its trades, is missing: price may have crossed levels in it unseen."""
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
        rows.append([ts, *(float(m[k][i]) for k in "ohlc"), "bar" if ok else "missing", poc if ok else 0,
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


def book_templates(m, directory):
    """The five order book templates on the days of ``run_book features`` (nothing before that was run)."""
    from strategy_audit import run_book
    if not any((Path(directory) / "book-templates").glob("*.npz")):
        return
    merged, bars = run_book.found_signals(directory)
    for template, sets in merged.items():
        for key, both in sets.items():
            tf, liquidity = key.split("/")
            found, tr, i = run_book.trades(m, template, key, both, bars)
            if not len(tr):
                continue
            step = run_book.TIMEFRAMES[tf]
            c = with_fresh(ec.book_template_contracts(step, liquidity)[template], step)
            yield c, entries_from_trades(m, tr, bars[tf, "b"]["t"][i] + step * data.MIN), {"signals": found}


JOURNAL_SQL = """COPY (SELECT strategy_id,strategy_version,variant,level_id,timeframe,level_type,level_price,
  (extract(epoch FROM level_start)*1000)::bigint AS level_start_ms,direction,(extract(epoch FROM entry_ts)*1000)::bigint AS entry_ms,
  entry_price,take_profit,stop_loss,(extract(epoch FROM exit_ts)*1000)::bigint AS exit_ms
  FROM strategy_journal_trades WHERE symbol=%s AND exit_ts IS NOT NULL ORDER BY strategy_id,entry_ts) TO STDOUT (FORMAT csv, HEADER)"""
JOURNAL_COLUMNS = ("strategy_id", "strategy_version", "variant", "level_id", "timeframe", "level_type", "level_price",
                   "level_start_ms", "direction", "entry_ms", "entry_price", "take_profit", "stop_loss", "exit_ms")
TF_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1H": 60, "1h": 60, "4H": 240, "4h": 240, "1D": 1440, "1d": 1440,
              "1W": 10080, "1w": 10080}


TAPE_SQL = """SELECT (extract(epoch FROM ts)*1000)::float8,open::float8,high::float8,low::float8,close::float8,
  buy_volume::float8,sell_volume::float8,coalesce(poc_price::float8,'NaN')
  FROM candles_1m WHERE symbol='{symbol}' AND quality_status='ARCHIVE' AND buy_volume+sell_volume>0 ORDER BY ts"""


def tape_export(directory, symbol="BTCUSDT"):
    """``tape.npz``: the minutes of the trade archive, which ``poc_reversion`` is walked over. Their open is the first
    trade; the exchange's kline (``minutes.npz``) opens at the close before it."""
    import psycopg
    if not symbol.isalnum():
        raise ValueError("symbol")
    with psycopg.connect(os.environ["POSTGRES_DSN"], options="-c default_transaction_read_only=on") as con, \
            con.cursor().copy(f"COPY ({TAPE_SQL.format(symbol=symbol)}) TO STDOUT (FORMAT binary)") as copy:
        x = data.parse_copy(b"".join(bytes(b) for b in copy), 8)
    part = Path(directory) / "tape.part.npz"
    np.savez(part, t=x[:, 0].astype("i8"), **dict(zip(("o", "h", "l", "c", "buy", "sell", "poc"), x[:, 1:].T)))
    os.replace(part, Path(directory) / "tape.npz")


def journal_export(target, symbol="BTCUSDT"):
    """Closed journal trades of ``symbol`` to CSV and the minutes of the trade archive beside it, read only."""
    tape_export(Path(target).parent, symbol)
    import psycopg
    with psycopg.connect(os.environ["POSTGRES_DSN"], options="-c default_transaction_read_only=on") as con, \
            open(target, "wb") as fh, psycopg.ClientCursor(con) as cur, cur.copy(JOURNAL_SQL, (symbol,)) as copy:
        for chunk in copy:
            fh.write(bytes(chunk))


def _calendar_minutes(start, unit):
    """Minutes of the month (``M``) or year (``Y``) that ``start`` lies in."""
    d = np.asarray(start, "f8").astype("datetime64[ms]").astype(f"datetime64[{unit}]")
    return ((d + np.timedelta64(1, unit)).astype("datetime64[m]") - d.astype("datetime64[m]")).astype("f8")


def _journal_columns(path, only=None):
    """{(strategy, version): columns}; texts as small arrays, numbers as float8."""
    number = ("level_price", "level_start_ms", "entry_ms", "entry_price", "take_profit", "stop_loss", "exit_ms")
    text = ("variant", "level_id", "timeframe", "level_type", "direction")
    out = {}
    with open(path, newline="", encoding="utf-8") as fh:
        r = csv.reader(fh)
        at = {k: i for i, k in enumerate(next(r))}
        for x in r:
            key = x[at["strategy_id"]], x[at["strategy_version"]]
            if only is not None and key not in only:
                out[key] = out.get(key, 0) + 1
                continue
            got = out.get(key)
            if got is None:
                got = out[key] = {**{k: array("d") for k in number}, **{k: ([], {}) for k in text}}
            for k in number:
                got[k].append(float(x[at[k]]) if x[at[k]] else np.nan)
            for k in text:
                codes, names = got[k]
                codes.append(names.setdefault(x[at[k]], len(names)))
    for got in out.values():
        if isinstance(got, dict):
            for k in number:
                got[k] = np.frombuffer(got[k], "f8")
            for k in text:
                got[k] = np.array(got[k][0], "i8"), np.array(list(got[k][1]))
    return out


def _tape(path):
    f = Path(path).parent / "tape.npz"
    if not f.exists():
        return None
    with np.load(f) as z:
        return {k: z[k] for k in z.files}


def journal(m, path, tape=None):
    """Journal trades (``journal-export``) checked against the contracts of the CURRENT strategy versions, one
    strategy after the other. Older versions are replaced: they are counted, not judged by rules they never had.
    ``tape``: the trade archive's minutes; without them the prices of ``poc_reversion`` can only be confirmed."""
    contracts = {tuple(c.strategy.split(" ")): c for c in ec.journal_contracts().values()}
    for sid, old, current in (("legacy_grid", "1.0", "2.0"), ("volatility_harvest", "2.0", "3.0")):
        contracts[sid, current] = replace(contracts[sid, old], strategy=f"{sid} {current}")
    columns = _journal_columns(path, set(contracts))
    for (sid, version), x in sorted(columns.items()):
        c = contracts.get((sid, version))
        if c is None:
            now = [v for s, v in contracts if s == sid]
            why = f"заменена версией {now[0]}, не проверяется" if now else "нет контракта"
            yield (eg.Contract(f"{sid} {version}", why, ()), eg.Entries(side=np.zeros(0), entry_ms=np.zeros(0)), {"trades": x, "note": why})
            continue
        names = x["variant"][1][x["variant"][0]]
        done = np.zeros(len(names), bool)
        for prefix, part, without in ec.JOURNAL_PARTS.get(sid, (("", "", ()),)):
            k = np.flatnonzero(np.char.startswith(names, prefix) & ~done)
            done[k] = True
            if not len(k):
                continue
            text = {f: x[f][1][x[f][0][k]] for f in ("timeframe", "level_type", "direction")}
            up = np.isin(text["direction"], ("LONG", "BUY"))
            group = x["variant"][0][k]
            if sid == "legacy_grid":                        # one position per level
                group = group * len(x["level_id"][1]) + x["level_id"][0][k]
            elif sid == "volatility_harvest":               # one per side (SPIKE) and line of the grid (GRID)
                group = (group * len(x["timeframe"][1]) + x["timeframe"][0][k]) * 2 + up
            entry, start = x["entry_ms"][k], x["level_start_ms"][k].copy()
            minutes = np.array([TF_MINUTES.get(t, np.nan) for t in x["timeframe"][1]] or [np.nan], "f8")[x["timeframe"][0][k]]
            for unit in "MY":
                those = text["timeframe"] == f"1{unit}"
                minutes[those] = _calendar_minutes(start[those], unit)
            if sid == "book_tape_scalp":                    # records when the level became known: the END of its period
                start -= minutes * data.MIN
            minute = entry // data.MIN * data.MIN
            e = eg.Entries(side=np.where(up, 1, -1), entry_ms=minute, signal_ms=minute, entry_price=x["entry_price"][k],
                           stop=x["stop_loss"][k], take_profit=x["take_profit"][k], exit_ms=x["exit_ms"][k], level=x["level_price"][k],
                           extra={"group": group, "level_start": start, "period_minutes": minutes, "level_type": text["level_type"],
                                  "entry_exact": entry})
            own = eg.Contract(f"{c.strategy}{'/' + part if part else ''}", c.description,
                              tuple(replace(q, params={**q.params, "approximate": True})
                                    if sid == "poc_reversion" and tape is None and q.check in ("signal_known_before_fill", "poc_level_untouched")
                                    else q for q in c.conditions if q.check not in without), c.sources, c.data, c.notes)
            yield own, e, {**({"market": tape} if sid == "poc_reversion" and tape is not None else {}),
                           "trades": int(len(k)), "variants": int(len(np.unique(x["variant"][0][k])))}


def run(m, jobs, book=None, part=None):
    """``jobs``: (contract, entries, info) of the report's ``part``; ``info["market"]``: minutes to use instead of ``m``."""
    common = eg.Market(m, book)
    results, contracts = [], {}
    for contract, e, info in jobs:
        began = time.time()
        other = info.pop("market", None)
        market = common if other is None else eg.Market(other, book)
        v = eg.verify(e, market, contract, keep_rows=False)
        s = v["summary"]
        s["info"] = {**info, "seconds": round(time.time() - began, 1)}
        s["run"] = part
        results.append(s)
        contracts[contract.strategy] = contract.document()
        print(f"{contract.strategy:55s} {len(e):6d} {s['verdict']:18s}", " ".join(
            f"{r['condition']}={r['fail']}/{r['pass'] + r['fail']}" + (f"(?{r['unknown']})" if r["unknown"] else "")
            for r in s["conditions"]), flush=True)
    return results, contracts


def _kept(path, meta, parts):
    """(results, contracts, book rows) of the parts another run wrote to the same file from the same minutes."""
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], {}, 0
    if old.get("schema") != SCHEMA or any(old.get(k) != meta.get(k) for k in ("symbol", "first", "through", "minutes")):
        return [], {}, 0
    results = [s for s in old["strategies"] if s.get("run") and s["run"] not in parts]
    names = {s["strategy"] for s in results}
    return results, {c["strategy"]: c for c in old["contracts"] if c["strategy"] in names}, old.get("book_rows") or 0


def report(results, contracts, meta, out):
    """One report per directory: ``all`` and ``journal`` are separate runs, and each replaces only its own parts."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    kept, their, rows = _kept(out / "entry-guards.json", meta, {s.get("run") for s in results} | {None})
    results, contracts = kept + results, {**their, **contracts}
    meta = {**meta, "book_rows": max(rows, meta.get("book_rows") or 0)}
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
    ap.add_argument("what", choices=("all", "scalp", "levels", "micro", "poc", "rules", "book", "journal", "journal-export"))
    ap.add_argument("directory")
    ap.add_argument("trades", nargs="?", help="journal: the exported CSV; rules: JSON {name: instructions} instead of the two defaults")
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    if a.what == "journal-export":
        return journal_export(a.directory, a.trades or a.symbol)
    m = data.load(a.directory)
    book = books.load(a.directory) if any((Path(a.directory) / "book-minutes").glob("*.npz")) else None
    from strategy_audit.levels import Book
    own = json.loads(Path(a.trades).read_text(encoding="utf-8")) if a.what == "rules" and a.trades else None
    parts = {"scalp": lambda: scalp(m), "levels": lambda: levels(m, Book(m, book) if book is not None else None),
             "micro": lambda: micro(m), "poc": lambda: poc(m, a.symbol), "rules": lambda: rules(m, own),
             "book": lambda: book_templates(m, a.directory),
             "journal": lambda: journal(m, a.trades, _tape(a.trades))}
    iso = lambda ms: datetime.fromtimestamp(int(ms) / 1000, timezone.utc).strftime("%Y-%m-%d")  # noqa: E731
    meta = {"symbol": a.symbol, "first": iso(m["t"][0]), "through": iso(m["t"][-1]), "minutes": int(len(m["t"])),
            "book_rows": 0 if book is None else int(len(book["t"])), "run": a.what}
    results, contracts = [], {}
    for part in (list(parts)[:-1] if a.what == "all" else [a.what]):
        got = run(m, parts[part](), book, part)
        results += got[0]
        contracts.update(got[1])
    report(results, contracts, meta, a.out or a.directory)


if __name__ == "__main__":
    main()
