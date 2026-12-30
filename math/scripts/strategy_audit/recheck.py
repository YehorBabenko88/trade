"""Do the stored trades of every strategy agree with the exchange's own minutes? A random sample, read again with nothing shared.

    python -m strategy_audit.recheck [per cent of the journal's pages]      (POSTGRES_DSN; read-only)

The strategies were simulated on minutes built from the trade archive; this compares what the journal STORES with
``ohlcv_1m``, the exchange's own candles, in plain SQL and Python: prices were on the market, the result follows from
the prices, no price was better than the market, no stop or target was passed before the exit. Prints one line per strategy.
"""
from __future__ import annotations

import os
import sys
from collections import Counter

EPS, MOST = 2e-4, 600                      # the two sources of minutes may differ by a tick or two
OWN_WAY = ("grid_baskets", "moving_exits", "learned_filter", "second_scalper", "density_bounce", "book_tape_scalp")   # moving or several exits, seconds instead of minutes
INSIDE = ("volatility_harvest", "legacy_grid")       # filled inside a minute: whether its extreme came before or after is unknown, the target waits for the next one
SAMPLE = """WITH s AS (SELECT *,row_number() OVER (PARTITION BY strategy_id ORDER BY random()) k FROM strategy_journal_trades TABLESAMPLE SYSTEM (%s)
    WHERE symbol='BTCUSDT' AND exit_ts IS NOT NULL)
  SELECT s.strategy_id,s.variant,s.direction,s.entry_ts,s.entry_price,s.exit_ts,s.exit_price,s.exit_reason,s.take_profit,s.stop_loss,s.notional,s.gross_pnl,s.fees,s.net_pnl,
    a.low,a.high,z.low,z.high,p.low,p.high
  FROM s LEFT JOIN ohlcv_1m a ON a.symbol=s.symbol AND a.ts=date_trunc('minute',s.entry_ts) LEFT JOIN ohlcv_1m z ON z.symbol=s.symbol AND z.ts=date_trunc('minute',s.exit_ts)
  LEFT JOIN LATERAL (SELECT min(low) low,max(high) high FROM ohlcv_1m WHERE symbol=s.symbol AND ts>=date_trunc('minute',s.entry_ts) AND ts<date_trunc('minute',s.exit_ts)
    AND s.exit_ts<s.entry_ts+interval '10 days') p ON true
  WHERE k<=%s"""


def faults(r):
    """Names of the checks one row fails."""
    (sid, _, side, t0, entry, t1, out, why, tp, sl, notional, gross, fees, net), (lo0, hi0, lo1, hi1, low, high) = r[:14], [None if x is None else float(x) for x in r[14:]]
    s, bad = 1 if side == "LONG" else -1, []
    if abs(gross - fees - net) > 1e-6:
        bad.append("net = gross - costs")
    if abs(notional * s * (out / entry - 1) - gross) > 1e-6 * notional and sid not in ("grid_baskets",):
        bad.append("gross follows from the prices")
    if t1 < t0:
        bad.append("exit after entry")
    # An order the market jumped over is filled at its own price, WORSE than the market: cautious, not a fault.
    # A grid's entry is the average of several fills, the later ones after this minute.
    if lo0 is not None and "GRID" not in r[1] and (entry < lo0 * (1 - EPS) if s > 0 else entry > hi0 * (1 + EPS)):
        bad.append("entry price was on the market")
    if lo1 is not None and (out > hi1 * (1 + EPS) if s > 0 else out < lo1 * (1 - EPS)):
        bad.append("exit price was on the market")
    if low is not None and sid not in OWN_WAY:
        if (sl or 0) > 0 and (low < sl * (1 - EPS) if s > 0 else high > sl * (1 + EPS)):
            bad.append("no stop passed before the exit")
        if (tp or 0) > 0 and sid not in INSIDE and (high > tp * (1 + EPS) if s > 0 else low < tp * (1 - EPS)):
            bad.append("no target passed before the exit")
    return bad


def main(share=1.0):
    import psycopg
    with psycopg.connect(os.environ["POSTGRES_DSN"]) as con:
        con.read_only = True
        rows = con.execute(SAMPLE, (float(share), MOST)).fetchall()
    seen, bad, shown = Counter(r[0] for r in rows), Counter(), {}
    for r in rows:
        for f in faults(r):
            bad[r[0], f] += 1
            shown.setdefault((r[0], f), r)
    for sid, n in sorted(seen.items()):
        mine = {f: c for (x, f), c in bad.items() if x == sid}
        print(f"{sid}: {n} trades read again, {'all agree' if not mine else mine}")
    for (sid, f), r in shown.items():
        print("  example", sid, "|", f, "|", *map(str, r[1:]))


if __name__ == "__main__":
    main(*sys.argv[1:])
