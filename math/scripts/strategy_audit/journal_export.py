"""Every closed trade of the strategy journal as arrays, one file per strategy (POSTGRES_DSN, read only).

    python -m strategy_audit.journal_export <directory>        (journal/<strategy>-<version>.npz)

A file is written again only when that journal changed. ``END`` trades (still open when their data ended) are kept with that
reason: a strategy without a stop closes its winners and keeps its losers.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import numpy as np

from . import data

# Made from other strategies' trades: they must not feed themselves.
# ``trader_rules`` were learned from 2026: on earlier years they know the future.
# ``level_liquidation`` has the entries of ``level_situations``: with it they would count twice.
DERIVED = ("moving_exits", "learned_filter", "level_liquidation", "trader_rules", "winners_losers", "hedge_pairs", "auto_search", "market_models", "accounts", "conductor")
COLUMNS = ("variant", "id", "entry_ms", "exit_ms", "side", "price", "gross", "net", "reason", "tp", "sl")
REASONS = ("TP", "SL", "TIME", "OTHER", "END")
FORMAT = "2"                          # a file of another format is written again
KEYS = """WITH RECURSIVE k AS ((SELECT {c} FROM strategy_journal_trades {w} ORDER BY {c} LIMIT 1) UNION ALL
 SELECT n.* FROM k, LATERAL (SELECT {t} FROM strategy_journal_trades t {w2} ({t})>({k}) ORDER BY {t} LIMIT 1) n) SELECT * FROM k"""


def _distinct(con, columns, where="", args=()):
    c = columns.split(",")
    sql = KEYS.format(c=columns, w=f"WHERE {where}" if where else "", w2=f"WHERE {where} AND" if where else "WHERE", t=",".join("t." + x for x in c), k=",".join("k." + x for x in c))
    return con.execute(sql, (*args, *args)).fetchall()


def mark(con, strategy, version, symbol):
    """The state row of the journal without what only appending changes within a day."""
    row = con.execute("SELECT first_ts,through,updated_at FROM strategy_journal_state WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s)", (strategy, version, symbol)).fetchone()
    day = con.execute("SELECT now()::date").fetchone()[0].isocalendar()[:2]
    if row is None:
        return f"week {day}"
    return f"{row[0]}|{row[1]:%Y-%m-%d}" if (row[2] - row[1]).total_seconds() < 86_400 else f"{row[0]}|{row[2]}"


def read(con, strategy, version, symbol):
    """(names of the variants, rows of ``COLUMNS`` in order of entry) of one journal; ``variant`` counts from 1."""
    where = "strategy_id=%s AND strategy_version=%s AND symbol=%s"
    names = sorted(v for v, in _distinct(con, "variant", where, (strategy, version, symbol)))
    sql = f"""COPY (SELECT v.k::float8,t.level_id::float8,(extract(epoch FROM t.entry_ts)*1000)::float8,(extract(epoch FROM t.exit_ts)*1000)::float8,
     (CASE WHEN upper(t.direction)='LONG' THEN 1 ELSE -1 END)::float8,t.entry_price,coalesce(t.gross_pnl/t.notional,'NaN')::float8,(t.net_pnl/t.notional)::float8,
     (CASE t.exit_reason WHEN 'TP' THEN 0 WHEN 'SL' THEN 1 WHEN 'TIME' THEN 2 WHEN 'END' THEN 4 ELSE 3 END)::float8,coalesce(t.take_profit,'NaN')::float8,coalesce(t.stop_loss,'NaN')::float8
     FROM strategy_journal_trades t JOIN unnest(%s::text[]) WITH ORDINALITY v(variant,k) USING(variant)
     WHERE t.strategy_id=%s AND t.strategy_version=%s AND t.symbol=%s AND t.exit_ts IS NOT NULL AND t.net_pnl IS NOT NULL AND t.notional>0) TO STDOUT (FORMAT binary)"""
    with con.cursor().copy(sql, (names, strategy, version, symbol)) as copy:
        x = data.parse_copy(b"".join(bytes(b) for b in copy), len(COLUMNS))
    return names, x[np.lexsort((x[:, 0], x[:, 1], x[:, 2]))]


def export(directory, symbol="BTCUSDT"):
    import psycopg
    home = Path(directory) / "journal"
    home.mkdir(exist_ok=True)
    changed = []
    with psycopg.connect(os.environ["POSTGRES_DSN"], options="-c default_transaction_read_only=on") as con:
        for strategy, version, sym in _distinct(con, "strategy_id,strategy_version,symbol"):
            if sym != symbol or strategy in DERIVED:
                continue
            now, file = f"{FORMAT}|{mark(con, strategy, version, symbol)}", home / f"{strategy}-{version}.npz"
            if file.exists():
                with np.load(file) as z:
                    if str(z["mark"]) == now:
                        continue
            names, x = read(con, strategy, version, symbol)
            part = file.with_suffix(".part.npz")
            np.savez(part, mark=now, variants=np.array(names), **{c: x[:, i].astype("i8" if c in ("id", "entry_ms", "exit_ms") else "i4" if c in ("variant", "side", "reason") else "f8")
                                                                   for i, c in enumerate(COLUMNS)})
            data.replace(part, file)
            changed.append(f"{strategy}-{version}")
            print(json.dumps([strategy, version, len(x), len(names)]), flush=True)
    return changed


def load(directory):
    """{(strategy, version): columns}; ``variant`` counts from 0."""
    out = {}
    for f in sorted((Path(directory) / "journal").glob("*-*.npz")):
        key = tuple(f.stem.rsplit("-", 1))
        if ".part" in f.name or key[0] in DERIVED:
            continue
        with np.load(f) as z:
            x = {k: z[k] for k in (*COLUMNS, "variants")}
        x["variant"] = x["variant"] - 1
        out[key] = x
    return out


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    export(*sys.argv[1:3])
