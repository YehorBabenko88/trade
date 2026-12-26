"""Trades of the strategy audit in the strategy journal, so Terminan draws them like every other strategy.

    python -m strategy_audit.publish <directory>       (POSTGRES_DSN)

Three variants per audited strategy: ``<NAME>_BASE`` (its fixed parameters, whole
history), ``<NAME>_WF`` (the variant chosen on the past, 2022-2025) and
``<NAME>_2026`` (the sealed period). Simulation only. Nothing is replaced or
deleted: trades already stored stay as they are, so another set of rules needs
another version. The one-bar templates (hundreds of thousands of trades each) are not stored.
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import data, engine

STRATEGY = ("strategy_audit", "1.0")
NOTIONAL = 100.0
ROLES = ("BASE", "WF", "2026")
FIELDS = ("entry", "exit", "side", "reason", "gross", "net", "stop_dist", "tp_dist")
REASONS = {engine.TP: "TP", engine.SL: "SL", engine.TIME: "TIME", engine.GAP: "GAP"}
SQL = """INSERT INTO strategy_journal_trades(strategy_id,strategy_version,symbol,variant,level_id,timeframe,level_type,level_price,
  level_start,direction,entry_ts,entry_price,notional,take_profit,stop_loss,exit_ts,exit_price,exit_reason,gross_pnl,fees,net_pnl)
  VALUES(%s,%s,%s,%s,%s,'1m','AUDIT',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING"""


def label(name, role):
    """A variant name Terminan accepts: capitals, digits, underscores, at most 40."""
    tail = "_" + role
    return re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")[:40 - len(tail)] + tail


def save(directory, kept):
    """``kept``: {strategy: {role: Trades}} of ``evaluate.assess(keep=...)``."""
    folder = Path(directory) / "audit-trades"
    folder.mkdir(exist_ok=True)
    for name, roles in kept.items():
        for role, tr in roles.items():
            np.savez(folder / f"{label(name, role)}.npz", rows=np.column_stack([getattr(tr, f).astype("f8") for f in FIELDS]))


def rows(m, variant, table, symbol):
    """Journal rows; prices follow from the minutes, results are those of the audit."""
    at = lambda i: datetime.fromtimestamp(int(m["t"][i]) / 1000, timezone.utc)                     # noqa: E731
    out = []
    for i, j, side, reason, gross, net, stop, goal in table.tolist():
        i, j, side = int(i), int(j), int(side)
        px = float(m["o"][i])
        out.append((*STRATEGY, symbol, variant, i, px, at(i), "LONG" if side > 0 else "SHORT", at(i), px, NOTIONAL,
                    px * (1 + side * goal), px * (1 - side * stop), at(j), px * (1 + side * gross), REASONS[int(reason)],
                    NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net))
    return out


def main(directory, symbol="BTCUSDT"):
    import psycopg
    m = data.load(directory)
    with psycopg.connect(os.environ["POSTGRES_DSN"]) as con, con.cursor() as cur:
        for f in sorted((Path(directory) / "audit-trades").glob("*.npz")):
            with np.load(f) as z:
                found = rows(m, f.stem, z["rows"], symbol)
            cur.executemany(SQL, found)
            print(f.stem, len(found), flush=True)
        ends = [datetime.fromtimestamp(int(m["t"][k]) / 1000, timezone.utc) for k in (0, -1)]
        cur.execute("""INSERT INTO strategy_journal_state(strategy_id,strategy_version,symbol,first_ts,through,minutes,status)
          VALUES(%s,%s,%s,%s,%s,%s,'CURRENT') ON CONFLICT(strategy_id,strategy_version,symbol) DO UPDATE SET
          through=EXCLUDED.through,minutes=EXCLUDED.minutes,updated_at=now()""", (*STRATEGY, symbol, *ends, len(m["t"])))


if __name__ == "__main__":
    main(*sys.argv[1:3])
