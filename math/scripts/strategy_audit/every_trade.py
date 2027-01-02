"""Every trade of every setting, and what an account of 1,000 USDT would have made of it.

The journal keeps the trades of the default and of the chosen settings; of the others it knew only the totals. Here each setting
of each strategy is one row of ``strategy_every_trade`` with all its trades as arrays, and the record of one ACCOUNT:

* deposit ``DEPOSIT``, never topped up; each order takes ``MARGIN`` of it at ``LEVERAGE``: its size is always ``SIZE`` and does not grow with the balance;
* profit stays on the account and may carry further orders; an order is skipped while the free balance does not cover margin and fee;
* ISOLATED margin: when a minute reaches the liquidation price (the margin less the maintenance margin ``KEPT``) the position is gone and so is its whole
  margin, never more. The minutes strictly before the exit are asked, and the exit itself when it lies beyond that price; a stop nearer than that comes first;
* the account is RUINED when nothing is open and the next order cannot be paid. It does not come back;
* results are those of the trades themselves: fees, slippage and funding included.

The liquidation price is asked of the traded price; the exchange uses its mark price, which has shorter wicks: real liquidations are not more frequent.
"""
from __future__ import annotations

import json
import os
import datetime as dt
import heapq  # noqa: F401 - the order of the heap below is that of heapq

import numpy as np

from . import engine, evaluate
from .engine import njit

DEPOSIT, MARGIN, LEVERAGE, KEPT = 1000.0, 100.0, 10, .005
SIZE = MARGIN * LEVERAGE
REACH = 1 / LEVERAGE - KEPT                                  # move against the position at which it is liquidated
OPENING = engine.COSTS.taker + engine.COSTS.slip_bps / 1e4
BLOCK = 256


@njit(cache=True)
def _blocks(h, l):
    n = len(h) // BLOCK + 1
    top, low = np.full(n, -np.inf), np.full(n, np.inf)
    for i in range(len(h)):
        top[i // BLOCK], low[i // BLOCK] = max(top[i // BLOCK], h[i]), min(low[i // BLOCK], l[i])
    return top, low


@njit(cache=True)
def liquidated(h, l, top, low, entry, exit_, side, price, gross, reach):
    """Row at which each position is liquidated, -1: never."""
    out = np.full(len(entry), -1, np.int64)
    for k in range(len(entry)):
        bound, i, j = price[k] * (1 - side[k] * reach), entry[k], exit_[k]
        while i < j:
            b = i // BLOCK
            if i % BLOCK == 0 and i + BLOCK <= j and (low[b] > bound if side[k] > 0 else top[b] < bound):
                i += BLOCK
                continue
            if (l[i] <= bound) if side[k] > 0 else (h[i] >= bound):
                out[k] = i
                break
            i += 1
        if out[k] < 0 and gross[k] <= -reach:
            out[k] = j
    return out


@njit(cache=True)
def _account(entry, exit_, money, deposit, margin, fee):
    """Trades in order of entry -> (1 taken, 0 skipped; balance after each close in order of closing; trade of each close; row of ruin or -1)."""
    n = len(entry)
    taken, after, which = np.zeros(n, np.int8), np.empty(n), np.empty(n, np.int64)
    heap, size, closes, balance, ruined = np.empty(n, np.int64), 0, 0, deposit, -1
    for k in range(n + 1):
        while size and (k == n or exit_[heap[0]] <= entry[k]):
            q = heap[0]
            size -= 1
            x, at = heap[size], 0
            while True:                                      # the last one sinks from the top
                down = 2 * at + 1
                if down >= size:
                    break
                if down + 1 < size and exit_[heap[down + 1]] < exit_[heap[down]]:
                    down += 1
                if exit_[heap[down]] >= exit_[x]:
                    break
                heap[at] = heap[down]
                at = down
            heap[at] = x
            balance += money[q]
            after[closes], which[closes] = balance, q
            closes += 1
        if k == n:
            break
        if balance - size * margin < margin + fee:
            if not size:
                ruined = entry[k]
                break
            continue
        taken[k] = 1
        at = size
        size += 1
        while at and exit_[heap[(at - 1) // 2]] > exit_[k]:
            heap[at] = heap[(at - 1) // 2]
            at = (at - 1) // 2
        heap[at] = k
    return taken, after[:closes], which[:closes], ruined


def blocks(m, _kept={}):                                     # noqa: B006 - on purpose: one pass over the minutes per process
    if _kept.get("of") is not m["h"]:
        _kept.update(of=m["h"], value=_blocks(m["h"], m["l"]))
    return _kept["value"]


def day(ms):
    return str(dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).date())


def account(m, entry, exit_, side, price, gross, net):
    """The record of one account; trades are rows of the minutes, results are shares of the notional."""
    if not len(entry):
        return None
    order = np.argsort(entry, kind="stable")
    entry, exit_, side, price, gross, net = (np.asarray(v)[order] for v in (entry, exit_, side, price, gross, net))
    entry, exit_ = entry.astype("i8"), exit_.astype("i8")
    gone = liquidated(m["h"], m["l"], *blocks(m), entry, exit_, side.astype("i8"), price.astype("f8"), gross.astype("f8"), REACH)
    out = np.where(gone >= 0, gone, exit_)
    money = np.where(gone >= 0, -(MARGIN + SIZE * OPENING), SIZE * net)
    taken, after, which, ruined = _account(entry, out, money, DEPOSIT, MARGIN, SIZE * OPENING)
    won, when = money[which], m["t"][out[which]]
    line = np.r_[DEPOSIT, after]
    peak = np.maximum.accumulate(line)
    fall = peak - line
    worst = int(np.argmax(fall / peak))
    lost, streak = won <= 0, 0
    if lost.any():
        edge = np.flatnonzero(np.diff(np.r_[0, lost.astype("i1"), 0]))
        streak = int((edge[1::2] - edge[::2]).max())
    year = 1970 + when.astype("datetime64[ms]").astype("datetime64[Y]").astype(int)
    sealed = when >= evaluate.ms(evaluate.HOLDOUT)
    week = (when - m["t"][entry[0]]) // (7 * evaluate.DAY)
    each = np.bincount(week, won, week.max() + 1)
    gain, loss = float(won[won > 0].sum()), float(-won[won < 0].sum())
    held = (out - entry + 1)[taken > 0]
    r = lambda x, k=2: round(float(x), k)                                                             # noqa: E731
    return {"balance": r(line[-1]), "profit": r(line[-1] - DEPOSIT), "trades": int(taken.sum()), "skipped": int(len(entry) - taken.sum()), "liquidations": int((gone[which] >= 0).sum()),
            "ruined": day(m["t"][ruined]) if ruined >= 0 else None, "won": r((won > 0).mean(), 4), "profit_factor": r(gain / loss, 3) if loss else None,
            "drawdown": r(fall.max()), "drawdown_pct": r(100 * fall[worst] / peak[worst]), "lowest": r(line.min()), "highest": r(line.max()), "losing_streak": streak,
            "mean": r(won.mean(), 3), "best": r(won.max()), "worst": r(won.min()), "t": r(won.mean() / won.std() * len(won) ** .5) if len(won) > 1 and won.std() > 0 else None,
            "t_week": r(each.mean() / each.std() * len(each) ** .5) if len(each) > 1 and each.std() > 0 else None,
            "costs": r(SIZE * (gross - net)[(taken > 0) & (gone < 0)].sum() + SIZE * OPENING * (gone[which] >= 0).sum()), "hours": r(np.median(held) / 60),
            "before_2026": r(won[~sealed].sum()), "in_2026": r(won[sealed].sum()), "trades_2026": int(sealed.sum()),
            "years": {int(y): [int((year == y).sum()), r(won[year == y].sum())] for y in np.unique(year)}, "first": day(m["t"][entry[0]]), "last": day(m["t"][entry[-1]])}


# ------------------------------------------------------------------ the table

# The same statements are migration 91 of Grid (``grid/migrations.py``); whoever comes first makes the table.
TABLE = ("""CREATE TABLE IF NOT EXISTS strategy_every_trade(strategy_id text NOT NULL,strategy_version text NOT NULL,symbol text NOT NULL,name text NOT NULL,config text NOT NULL,
  timeframe text NOT NULL,trades integer NOT NULL,until_ms bigint NOT NULL,net_bps double precision,balance double precision,liquidations integer,account jsonb,
  entry_s integer[],exit_s integer[],side_reason smallint[],entry_price real[],gross real[],net real[],stored_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(strategy_id,strategy_version,symbol,name,config))""",
         "CREATE INDEX IF NOT EXISTS strategy_every_trade_balance ON strategy_every_trade(symbol,balance DESC NULLS LAST)",
         """CREATE OR REPLACE VIEW strategy_every_trade_rows AS SELECT e.strategy_id,e.strategy_version,e.symbol,e.name,e.config,e.timeframe,to_timestamp(t.entry_s) AS entry_ts,
  to_timestamp(t.exit_s) AS exit_ts,CASE WHEN t.side_reason>0 THEN 'LONG' ELSE 'SHORT' END AS direction,(ARRAY['TP','SL','TIME','END'])[abs(t.side_reason)] AS exit_reason,
  t.entry_price,t.entry_price*(1+sign(t.side_reason)*t.gross) AS exit_price,t.gross,t.net FROM strategy_every_trade e,
  LATERAL unnest(e.entry_s,e.exit_s,e.side_reason,e.entry_price,e.gross,e.net) AS t(entry_s,exit_s,side_reason,entry_price,gross,net)""")
COLUMNS = "strategy_id,strategy_version,symbol,name,config,timeframe,trades,until_ms,net_bps,balance,liquidations,account,entry_s,exit_s,side_reason,entry_price,gross,net"
KINDS = {"i4": (23, 4), "i2": (21, 2), "f4": (700, 4)}


def _array(v, kind):
    """A one-dimensional array in PostgreSQL's binary form."""
    oid, size = KINDS[kind]
    cells = np.empty(len(v), np.dtype([("n", ">i4"), ("v", ">" + kind)]))
    cells["n"], cells["v"] = size, v
    return np.array([1, 0, oid, len(v), 1], ">i4").tobytes() + cells.tobytes() if len(v) else np.array([0, 0, oid], ">i4").tobytes()


def _row(values):
    return len(values).to_bytes(2, "big") + b"".join(b"\xff\xff\xff\xff" if v is None else len(v).to_bytes(4, "big") + v for v in values)


class Book:
    """Writes settings as they are computed: every name whole or not at all. ``has`` tells what an earlier, interrupted run has stored from the same minutes."""

    def __init__(self, strategy, m, symbol="BTCUSDT"):
        import psycopg
        self.key, self.m, self.until = (*strategy, symbol), m, int(m["t"][-1])
        self.con = psycopg.connect(os.environ["POSTGRES_DSN"])
        for sql in TABLE if self.con.execute("SELECT to_regclass('strategy_every_trade_rows') IS NULL").fetchone()[0] else ():
            self.con.execute(sql)
        self.con.commit()
        self.done = {n for n, in self.con.execute("SELECT DISTINCT name FROM strategy_every_trade WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s) AND until_ms=%s", (*self.key, self.until))}
        self.con.commit()
        self.trades = self.settings = 0

    def has(self, name):
        return name in self.done

    def write(self, name, timeframe, settings):
        """``timeframe``: a text, or a function of the setting. ``settings``: {setting: engine.Trades or a dict of entry, exit (rows), side, reason, gross, net and, where known, price, entry_ms, exit_ms}."""
        rows, t = [], self.m["t"]
        for config, tr in settings.items():
            q = tr if isinstance(tr, dict) else tr.__dict__
            a, b, s = q["entry"].astype("i8"), q["exit"].astype("i8"), q["side"].astype("i8")
            if not len(a):
                continue
            price = np.asarray(q["price"] if "price" in q else self.m["o"][a], "f8")
            r = account(self.m, a, b, s, price, q["gross"], q["net"])
            f8 = lambda x: np.array(x, ">f8").tobytes()                                                # noqa: E731
            rows.append(_row([*(v.encode() for v in (*self.key, name, str(config), timeframe(config) if callable(timeframe) else timeframe)), len(a).to_bytes(4, "big"), self.until.to_bytes(8, "big"), f8(1e4 * q["net"].mean()), f8(r["balance"]),
                              r["liquidations"].to_bytes(4, "big"), b"\x01" + json.dumps(r).encode(), _array(q.get("entry_ms", t[a]) // 1000, "i4"), _array(q.get("exit_ms", t[b]) // 1000, "i4"),
                              _array(s * q["reason"].astype("i8"), "i2"), _array(price, "f4"), _array(q["gross"], "f4"), _array(q["net"], "f4")]))
            self.trades += len(a)
            self.settings += 1
        with self.con.transaction():
            cur = self.con.cursor()
            cur.execute("DELETE FROM strategy_every_trade WHERE (strategy_id,strategy_version,symbol,name)=(%s,%s,%s,%s)", (*self.key, name))
            with cur.copy(f"COPY strategy_every_trade({COLUMNS}) FROM STDIN (FORMAT binary)") as copy:
                copy.write(b"PGCOPY\n\xff\r\n\0" + bytes(8))
                for r in rows:
                    copy.write(r)
                copy.write(b"\xff\xff")
        self.done.add(name)


def suites(directory, which, *frames):
    """Every setting of the methods of ``run_known`` on the bars that were assessed there already; its trades were read a second time then."""
    from . import data, economy_methods, known, news_methods, run_known as rk
    m, suite = data.load(directory), {s.file: s for s in rk.SUITES}[which]
    if which in ("news", "economy"):
        {"news": news_methods, "economy": economy_methods}[which].use(directory)
    book = Book(suite.strategy, m)
    for frame in frames or rk.FRAMES:
        x = None
        for method, f in suite.methods.items():
            name = rk.title(frame, method, suite)
            if book.has(name):
                continue
            x = x or known.Frame(m, rk.ALL_FRAMES[frame])
            z = f(x)
            if len(z["i"]):
                book.write(name, frame.lower(), {k: tr for k, (tr, _) in rk.variants(m, x, z).items()})
        print(which, frame, book.settings, "settings", book.trades, "trades", flush=True)


def recount(directory, lane=0, lanes=1):
    """Accounts again from the stored trades, where they were counted before ``t_week`` was known."""
    import psycopg

    from . import data
    m, n, lane, lanes = data.load(directory), 0, int(lane), int(lanes)
    key = "strategy_id,strategy_version,symbol,name,config"
    with psycopg.connect(os.environ["POSTGRES_DSN"]) as con:
        todo = con.execute(f"SELECT {key} FROM strategy_every_trade WHERE until_ms=%s AND NOT account ? 't_week' AND abs(hashtext(name))%%%s=%s", (int(m["t"][-1]), lanes, lane)).fetchall()
        for k in range(0, len(todo), 200):
            part = []
            for one in todo[k:k + 200]:
                a, b, s, price, gross, net = (np.array(v) for v in con.execute(
                    f"SELECT entry_s,exit_s,side_reason,entry_price,gross,net FROM strategy_every_trade WHERE ({key})=(%s,%s,%s,%s,%s)", one, binary=True).fetchone())
                r = account(m, rows_of(m, a.astype("i8") * 1000), rows_of(m, b.astype("i8") * 1000), np.sign(s), price, gross, net)
                part.append((json.dumps(r), r["balance"], r["liquidations"], *one))
            con.cursor().executemany(f"UPDATE strategy_every_trade SET account=%s,balance=%s,liquidations=%s WHERE ({key})=(%s,%s,%s,%s,%s)", part)
            con.commit()
            n += len(part)
    print(n, "accounts counted again", flush=True)


# ------------------------------------------------------------------ the strategies whose trades the journal holds

def rows_of(m, ms):
    """Row of the minute that holds each moment; -1 outside the minutes or in a hole."""
    k = np.searchsorted(m["t"], ms, side="right") - 1
    return np.where((k >= 0) & (ms - m["t"][np.maximum(k, 0)] < 60_000), k, -1)


def journals(directory, symbol="BTCUSDT"):
    """An account for every variant of every journal: ``accounts-journals.json``. Trades outside the minutes of ``minutes.npz`` wait for the next export."""
    from pathlib import Path

    import psycopg

    from . import data, journal_export as je
    m, out = data.load(directory), []
    with psycopg.connect(os.environ["POSTGRES_DSN"], options="-c default_transaction_read_only=on") as con:
        for strategy, version, sym in je._distinct(con, "strategy_id,strategy_version,symbol"):
            if sym != symbol:
                continue
            file = Path(directory) / "journal" / f"{strategy}-{version}.npz"
            if file.exists():
                with np.load(file) as z:
                    names, x = z["variants"].tolist(), {k: z[k] for k in ("variant", "entry_ms", "exit_ms", "side", "price", "gross", "net")}
            else:
                names, q = je.read(con, strategy, version, symbol)
                x = dict(zip(je.COLUMNS, q.T))
            a, b, v = rows_of(m, x["entry_ms"].astype("i8")), rows_of(m, x["exit_ms"].astype("i8")), x["variant"].astype("i8") - 1
            gross = np.where(np.isfinite(x["gross"]), x["gross"], x["net"])
            ok = (a >= 0) & (b >= a)
            order = np.flatnonzero(ok)[np.argsort(v[ok], kind="stable")]
            cut = np.searchsorted(v[order], np.arange(len(names) + 1))
            for k, name in enumerate(names):
                q = order[cut[k]:cut[k + 1]]
                r = account(m, a[q], b[q], x["side"][q], x["price"][q], gross[q], x["net"][q])
                if r:
                    out.append({"strategy": strategy, "version": version, "name": name, "config": "journal", "account": r})
            print(strategy, version, len(names), "variants", len(order), "trades,", int((~ok).sum()), "outside the minutes", flush=True)
    part = Path(directory) / "accounts-journals.part.json"
    part.write_text(json.dumps({"minutes_until": int(m["t"][-1]), "rows": out}), encoding="utf-8")
    data.replace(part, Path(directory) / "accounts-journals.json")


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 3 or sys.argv[1] not in ("journals", "suites", "recount"):
        raise SystemExit(__doc__)
    {"journals": journals, "suites": suites, "recount": recount}[sys.argv[1]](*sys.argv[2:])
