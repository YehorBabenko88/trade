"""Verdicts on the strategies of the trade journal from every trade it stores.

    python -m strategy_audit.run_journal export <directory>       (POSTGRES_DSN)
    python -m strategy_audit.run_journal assess <directory>

The journal's own simulators made these trades (minute bars for the walked
strategies, every order book message for the archive ones), so nothing is
simulated again here. ``legacy_grid`` charges only the taker fee: slippage and
the exchange's funding are added to it. The others include their costs.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, stats

LATEST = (("legacy_grid", "1.0"), ("legacy_grid", "2.0"),
          ("volatility_harvest", "2.0"), ("volatility_harvest", "3.0"), ("poc_reversion", "2.0"), ("density_bounce", "2.0"),
          ("book_tape_scalp", "2.0"), ("book_tape_scalp", "1.0"))
DEFAULTS = {"legacy_grid": "BASE", "poc_reversion": "ALL"}
SQL = """COPY (SELECT v.n::float8,(extract(epoch FROM entry_ts)*1000)::float8,(extract(epoch FROM exit_ts)*1000)::float8,
  CASE WHEN upper(direction) IN ('LONG','BUY') THEN 1 ELSE -1 END::float8,
  CASE WHEN exit_reason LIKE 'TP%%' THEN 1 WHEN exit_reason LIKE 'SL%%' OR exit_reason='STOP' THEN 2 ELSE 3 END::float8,
  gross_pnl/notional,net_pnl/notional,abs(stop_loss/entry_price-1),abs(take_profit/entry_price-1)
  FROM strategy_journal_trades j JOIN unnest(%s::text[]) WITH ORDINALITY v(name,n) ON v.name=j.variant
  WHERE strategy_id=%s AND strategy_version=%s AND symbol=%s AND exit_ts IS NOT NULL ORDER BY entry_ts)
  TO STDOUT (FORMAT binary)"""
NAMES = ("variant", "entry", "exit", "side", "reason", "gross", "net", "stop", "target")


def export(directory, symbol="BTCUSDT"):
    import psycopg
    with psycopg.connect(os.environ["POSTGRES_DSN"], options="-c default_transaction_read_only=on") as con:
        for name, version in LATEST:
            variants = [r[0] for r in con.execute("""SELECT DISTINCT variant FROM strategy_journal_trades WHERE symbol=%s
              AND strategy_id=%s AND strategy_version=%s ORDER BY 1""", (symbol, name, version))]
            reasons = con.execute("""SELECT exit_reason,count(*) FROM strategy_journal_trades WHERE symbol=%s AND strategy_id=%s
              AND strategy_version=%s GROUP BY 1""", (symbol, name, version)).fetchall()
            with psycopg.ClientCursor(con) as cur, cur.copy(SQL, (variants, name, version, symbol)) as copy:
                rows = data.parse_copy(b"".join(bytes(x) for x in copy), len(NAMES))
            np.savez(Path(directory) / f"journal-{name}-{version}.npz", rows=rows, variants=np.array(variants),
                     reasons=np.array([f"{a}={b}" for a, b in reasons]))
            print(name, version, len(rows), dict(reasons), flush=True)


def trades(m, rows, more_costs):
    i, j = (np.clip(np.searchsorted(m["t"], rows[:, k], side="right") - 1, 0, None) for k in (1, 2))
    side = rows[:, 3].astype("i8")
    net, paid = rows[:, 6].copy(), np.zeros(len(rows))
    if more_costs:
        total = np.cumsum(np.nan_to_num(m["funding"]))
        paid = side * (total[j] - total[i])
        net -= paid + 2 * engine.COSTS.slip_bps / 1e4
    order = np.argsort(rows[:, 1], kind="stable")
    nothing = np.zeros(len(rows))
    t = engine.Trades(i, j, side, rows[:, 4].astype("i8"), rows[:, 5], net, paid, nothing, nothing, np.arange(len(rows)),
                      rows[:, 7], rows[:, 8], np.full(len(rows), 1 << 40))
    return t.take(order)


def main(directory):
    m = data.load(directory)
    labels = stats.regimes(m)
    records = []
    for name, version in LATEST:
        path = Path(directory) / f"journal-{name}-{version}.npz"
        if not path.is_file():
            continue
        with np.load(path) as z:
            rows, names, reasons = z["rows"], [str(x) for x in z["variants"]], [str(x) for x in z["reasons"]]
        if not len(rows):
            continue
        variants = {v: trades(m, rows[rows[:, 0] == k + 1], name == "legacy_grid") for k, v in enumerate(names)}
        default = DEFAULTS.get(name) or max(variants, key=lambda v: len(variants[v]))
        walked = name in ("legacy_grid", "poc_reversion", "volatility_harvest")
        end = int(rows[:, 2].max()) + 1
        rec = evaluate.assess(m, f"{name} {version}", variants, default, evaluate.TRIALS, labels, end, runs=0)
        rec["exit_reasons"] = reasons
        rec["each_variant"] = {v: {k: d.get(k) for k in ("trades", "gross_bps", "gross_ci", "net_bps", "net_ci", "exits")}
                               for v, d in ((v, evaluate.describe(m, t)) for v, t in variants.items())}
        if walked:                       # stops and targets survive on minute bars; the archive ones last seconds
            t = variants[default]
            some = t.take(np.sort(np.random.default_rng(0).permutation(len(t))[:20_000]))
            rec["random_control"] = evaluate.control(m, some, 20)
        records.append(rec)
        print(evaluate.line(rec), flush=True)
    (Path(directory) / "audit-journal.json").write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    {"export": export, "assess": main}[sys.argv[1]](sys.argv[2])
