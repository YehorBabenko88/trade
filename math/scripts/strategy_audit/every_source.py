"""Every trade of every setting of the strategies that are not methods of ``run_known``, into ``strategy_every_trade``.

    python -m strategy_audit.every_source <directory> <source> [source ...]      (POSTGRES_DSN)

Nothing is simulated by other rules here: each source runs the code of its own audit on the same files and hands over what that code compares.

* ``RECORDED``: audits that judge a dictionary {setting: trades}. Their own ``assess`` runs with the judge replaced by a recorder; what such an
  audit would write to files is not written, so the published results stay as they are;
* the others keep their trades in their own form and have a reader below.

Each name is stored whole; a repeated run goes on after the last one (``Book.has``).
"""
from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, every_trade as et

MARKET, MAKER = engine.COSTS.taker + engine.COSTS.slip_bps / 1e4, engine.COSTS.maker
AUDIT = ("strategy_audit", "1.0")

# module: (strategy, call, timeframe where neither name nor setting tells it)
RECORDED = {"run_clusters": (AUDIT, ("assess",), "1h"), "run_levels": (AUDIT, ("main", "strategies"), "1h"), "run_new": (AUDIT, ("main",), "4h"),
            "run_scalp": (AUDIT, ("main", evaluate.TRIALS), "15m"), "run_book": (AUDIT, ("assess",), "5m"), "run_templates": (AUDIT, ("assess",), "1h"),
            "run_untouched": (("untouched_levels", "1.0"), ("assess",), "1m"), "run_smart": (("smart_money", "1.0"), ("assess",), "1h"),
            "run_neural": (("neural_walk", "1.0"), ("assess",), "1h"), "run_footprint": (("footprint_scalp", "1.0"), ("assess",), "5m"),
            "accounts": (("accounts", "1.0"), ("assess",), "1d"), "trader_rules": (("trader_rules", "1.0"), ("assess",), "30m")}
FIXED = {"trader_rules", "accounts"}                         # a number in their settings is a holding time
MONTH = {("run_untouched", "1m"): "1mo"}                     # the month a level is from
FRAME = re.compile(r"(?:^|[_/])(\d+)(M|H|D|W|m|h|d|w)(?=$|[_/])")


def frame_of(name, config, usual):
    """The timeframe a setting or a name begins with."""
    for text in (str(config).split("/")[0], name):
        q = FRAME.search(text)
        if q:
            return q[1] + q[2].lower()
        if re.search(r"(?:^|_)(RANGE|VOL)(?:_|$)", text):
            return re.search(r"(RANGE|VOL)", text)[1].lower()
    return usual


class Loose(dict):
    """A record nobody reads: every figure in it is missing."""
    def __missing__(self, key):
        return None


def nothing(*args, **kw):
    return None


def recorded(directory, module):
    strategy, (call, *args), usual = RECORDED[module]
    m, made = data.load(directory), {}
    book = et.Book(strategy, m)

    def record(m_, name, variants, *rest, **kw):
        if not book.has(name):
            kept = {k: v for k, v in variants.items() if len(v)}
            if m_["t"][0] != m["t"][0]:                      # an audit that reads the minutes from a later day on
                shift = int(np.searchsorted(m["t"], m_["t"][0]))
                kept = {k: dict(v.__dict__, entry=v.entry + shift, exit=v.exit + shift) for k, v in kept.items()}
            frame = (lambda config: usual) if module in FIXED else (lambda config: MONTH.get((module, f := frame_of(name, config, usual)), f))
            book.write(name, frame, kept)
            print(name, len(kept), "settings", sum(len(v) for v in variants.values()), "trades", flush=True)
        made[name] = len(variants)
        return Loose(strategy=name, whole_history=Loose(), verdict="recorded")

    def record_all(directory_, m_, found, default):
        for name, v in found.items():
            record(m_, name, v)
        raise Finished

    class Finished(Exception):
        pass
    evaluate.assess, evaluate.control, evaluate.judge, evaluate.line = record, nothing, nothing, lambda rec: ""
    evaluate.describe = lambda *a, **kw: Loose()
    importlib.import_module("strategy_audit.run_clusters").assess_all = record_all
    importlib.import_module("strategy_audit.publish").save = nothing
    Path.write_text = np.savez = np.savez_compressed = np.save = data.replace = nothing
    source = importlib.import_module("strategy_audit." + module)
    try:
        getattr(source, call)(directory, *args)
    except Finished:
        pass
    print(module, len(made), "names", book.settings, "settings", book.trades, "trades", flush=True)


# ------------------------------------------------------------------ sources with a form of their own

def channels(directory):
    from . import run_channel_sweep as x
    m = data.load(directory)
    book = et.Book(x.STRATEGY, m)
    for frame, kind, settings in x.research(m):
        tf = f"{frame}m" if frame < 60 else f"{frame // 60}h" if frame < 1440 else "1d"
        name = f"CH_{tf.upper()}_{kind.replace('channel_', '').upper()}"
        if not book.has(name):
            book.write(name, tf, settings)
    return book


def patterns(directory):
    """The twelve timeframes of ``run_pattern_timeframes``, by the two functions its study is made of."""
    from . import known, run_known as rk, run_pattern_timeframes as x
    m = data.load(directory)
    book = et.Book(x.STRATEGY, m)
    for tf, width in x.FRAMES.items():
        frame = None
        for key, detector, _ in x.METHODS:
            name = f"PT_{tf.upper()}_{key}"
            if book.has(name):
                continue
            frame = frame or known.Frame(m, width)
            signal = detector(frame)
            change, out = rk.turning(frame, signal), {}
            for setting, (tr, ids) in rk.variants(m, frame, signal).items():
                out[setting] = tr.take(x.keep_completed(m, tr, change[ids] + 1 if setting.endswith("/flip") else -1))
            book.write(name, tf, out)
        print(tf, book.settings, "settings", book.trades, "trades", flush=True)
    return book


def _levels(directory, strategy, market, label, minimum=100):
    from . import run_clusters as rc, run_situations as rs
    m = market.m
    book = et.Book(strategy, m)
    for key, q in rs.signals(m, rs.sources(m, rc.load(directory)[1])).items():
        name = rs.title(*key)
        if len(q["fill"]) < minimum or book.has(name):
            continue
        j, why, price = market.exits(q)
        out = {}
        for c in range(len(market.configs)):
            gross, net, _ = market.result(q, j[:, c], why[:, c], price[:, c])
            out[label(c)] = {"entry": q["fill"], "exit": j[:, c], "side": q["side"], "reason": why[:, c], "price": q["px"], "gross": gross, "net": net}
        book.write(name, frame_of(key[0], "", "1d"), out)
        print(name, book.settings, "settings", book.trades, "trades", flush=True)
    return book


def situations(directory):
    from . import run_situations as rs
    market = rs.Market(data.load(directory))
    return _levels(directory, rs.STRATEGY, market, market.label)


def liquidation(directory):
    from . import run_liquidation as x
    market = x.Market(data.load(directory))
    return _levels(directory, x.STRATEGY, market, x.label)


WHY = {"TP": engine.TP, "SL": engine.SL, "TRAIL": engine.SL, "TIME": engine.TIME, "MOMENTUM": engine.TIME, "FADE": engine.TIME, "FLOW": engine.TIME, "GAP": engine.GAP}


def of_seconds(m, t, net, rows, T, reasons):
    """Trades on seconds as rows of the minutes; the moments themselves are kept."""
    t = t[rows]
    a, b = ((t[:, T[k]] * 1000).astype("i8") for k in ("entry_s", "exit_s"))
    i, j = et.rows_of(m, a), et.rows_of(m, b)
    ok = (i >= 0) & (j >= i)
    code = np.array([WHY[r] for r in reasons])
    return {"entry": i[ok], "exit": j[ok], "side": t[ok, T["side"]], "reason": code[t[ok, T["reason"]].astype(int)], "price": t[ok, T["px"]], "gross": t[ok, T["gross"]], "net": net[rows][ok],
            "entry_ms": a[ok], "exit_ms": b[ok]}


def tape(directory):
    from . import run_flow as F, run_tape as x, scalper_report as P
    whole, home = data.load(directory), Path(directory) / "tape-patterns"
    book, m = et.Book(x.STRATEGY, whole), x._ready(directory)
    ev = np.load(home / "events.npy", mmap_mode="r")
    for k, setup in enumerate(x.SETUPS):
        names = [f"TP_{setup}_{way}_{tag}" for way in x.WAYS for tag in x.FILTERS]
        if all(map(book.has, names)):
            continue
        t = np.fromfile(home / f"setup-{k}.bin").reshape(-1, len(F.TRADE))
        net = P.net_of(t, P.funding_of(t, m))
        code = np.where(t[:, x.T["control"]] == 0, t[:, 1], -1).astype("i4")
        order = np.argsort(code, kind="stable")
        cut = np.searchsorted(code[order], np.arange(2 * len(x.CFG) + 1))
        for way_, way in enumerate(x.WAYS):
            for tag in x.FILTERS:
                name, out = f"TP_{setup}_{way}_{tag}", {}
                if book.has(name):
                    continue
                for c in range(len(x.CFG)):
                    q = c + way_ * len(x.CFG)
                    out[x.name_of(c)] = of_seconds(whole, t, net, x.filtered(ev, t, order[cut[q]:cut[q + 1]], tag, way_), x.T, F.REASONS)
                book.write(name, "1s", out)
        print(setup, book.settings, "settings", book.trades, "trades", flush=True)
    return book


def flow(directory):
    from . import run_flow as x, scalper_report as P
    m, (ev, t, _) = data.load(directory), x.load(directory)
    book = et.Book(x.STRATEGY, m)
    net = P.net_of(t, P.funding_of(t, {k: v[m["t"] >= evaluate.ms("2022-12-01")] for k, v in m.items()}))
    setup, real = ev[t[:, 0].astype(int), x.E["setup"]].astype(int), t[:, x.T["control"]] == 0
    for k, label in enumerate(x.SETUPS):
        for tag in x.FILTERS:
            name = f"FL_{label}_{tag}"
            if not book.has(name):
                book.write(name, "1s", {x.name_of(c): of_seconds(m, t, net, x.filters(ev, t, net, np.flatnonzero(real & (setup == k) & (t[:, 1] == c)), tag), x.T, x.REASONS) for c in range(len(x.CFG))})
    return book


def scalper(directory):
    from . import run_scalper as R, scalper_report as x
    whole, (ev, fe, _, t) = data.load(directory), x.load(directory)
    m = {k: v[whole["t"] >= evaluate.ms("2022-12-01")] for k, v in whole.items()}
    book, net = et.Book(x.STRATEGY, whole), x.net_of(t, x.funding_of(t, m))
    for name, v in x.strategies(ev, fe, t, net, m)[0].items():
        if not book.has(name):
            book.write(name, "1s", {k: of_seconds(whole, t, net, rows, x.T, R.REASONS) for k, rows in v.items()})
    return book


def pairs(directory):
    """Each leg is a trade of its own. Every pair, whatever the hour: the conditions WHEN only choose among them."""
    from . import run_pairs as x
    m = data.load(directory)
    book, starts, todo = et.Book(x.STRATEGY, m), x.slots(m), x.configs()
    why = np.array([0, engine.TP, engine.SL, engine.TIME, engine.GAP, engine.SL, engine.TIME])
    for name in dict.fromkeys(map(x.name_of, todo)):
        if book.has(name):
            continue
        out = {}
        for c in (c for c in todo if x.name_of(c) == name):
            q = x.run(m, starts, c, record=True)[1]
            q = q[np.argsort(q[:, 2], kind="stable")]
            out[x.label(c)] = {"entry": q[:, 2], "exit": q[:, 4], "side": q[:, 1], "reason": why[q[:, 6].astype(int)], "price": q[:, 3], "gross": q[:, 7], "net": q[:, 8]}
        book.write(name, "4h", out)
        print(name, book.settings, "settings", book.trades, "trades", flush=True)
    return book


def grids(directory):
    """Every filled order of every grid and basket, its result per its own size."""
    from . import publish_research as pr, run_grids as x
    m = data.load(directory)
    book, market = et.Book(x.STRATEGY, m), x.Market(m, x.levels_of(m, directory))
    for name, (kind, side, end, start, settings) in x.strategies().items():
        if book.has(name):
            continue
        out = {}
        for setting in settings:
            value, _, _, t = market.run(kind, side, end, start, setting, True)
            if not len(t):
                continue
            i, j, s, price, _, w, _, why, gross, net = pr.checked_grid_trades(market, t, value[-1] * (2 if side == "N" else 1), kind)
            o = np.argsort(i, kind="stable")
            out[x.name_of(kind, setting)] = {"entry": i[o], "exit": j[o], "side": s[o], "reason": why[o], "price": price[o], "gross": (gross / w)[o], "net": (net / w)[o]}
        book.write(name, "1m", out)
        print(name, book.settings, "settings", book.trades, "trades", flush=True)
    return book


def moving(directory):
    """The entries of every journal under every moving and fixed exit of ``run_moving``."""
    from . import moving_report as x, run_moving as M
    m, minute, of_minutes = x.groups(directory)
    book, pool = et.Book(M.STRATEGY, m), minute["pool"]
    with np.load(Path(directory) / "moving.npz") as f:
        if int(f["last"]) != int(m["t"][-1]):
            raise SystemExit("moving.npz is of other minutes")
    said = 0
    for a, b, variant, rows, _, _ in of_minutes():
        name = x.title(a, b, variant, "ALL")
        if book.has(name):
            continue
        rows = rows[np.argsort(minute["rows"][rows], kind="stable")]
        entry, side, price = (minute[k][rows] for k in ("rows", "side", "price"))
        book.write(name, "1m", {M.label(z): {"entry": entry, "exit": minute["end"][rows, z], "side": side, "reason": pool.why[rows, z], "price": price,
                                             "gross": pool.gross[rows, z], "net": pool.net[rows, z]} for z in range(len(M.SETTINGS))})
        if book.trades - said > 5_000_000:
            said = book.trades
            print(name, book.settings, "settings", book.trades, "trades", flush=True)
    return book


def journals(directory, symbol="BTCUSDT"):
    """The variants of every journal as they are shown on the chart (setting ``journal``): the defaults and the choices made on the past."""
    import os

    import psycopg

    from . import journal_export as je
    m, total = data.load(directory), [0, 0]
    with psycopg.connect(os.environ["POSTGRES_DSN"], options="-c default_transaction_read_only=on") as con:
        keys = [(a, b) for a, b, s in je._distinct(con, "strategy_id,strategy_version,symbol") if s == symbol]
        con.rollback()
        for a, b in keys:
            names, q = je.read(con, a, b, symbol)
            con.rollback()
            x = dict(zip(je.COLUMNS, q.T))
            i, j, v = et.rows_of(m, x["entry_ms"].astype("i8")), et.rows_of(m, x["exit_ms"].astype("i8")), x["variant"].astype("i8") - 1
            gross = np.where(np.isfinite(x["gross"]), x["gross"], x["net"])
            code = np.array([engine.TP, engine.SL, engine.TIME, engine.TIME, engine.GAP])[x["reason"].astype(int)] if "reason" in x else np.full(len(i), engine.TIME)
            ok = (i >= 0) & (j >= i) & np.isfinite(x["net"])
            order = np.flatnonzero(ok)[np.lexsort((x["entry_ms"][ok], v[ok]))]
            cut, book = np.searchsorted(v[order], np.arange(len(names) + 1)), et.Book((a, b), m, symbol)
            for k, name in enumerate(names):
                r = order[cut[k]:cut[k + 1]]
                if len(r) and not book.has(f"{name} (journal)"):
                    book.write(f"{name} (journal)", frame_of(name, "", "-"), {"journal": {"entry": i[r], "exit": j[r], "side": x["side"][r], "reason": code[r], "price": x["price"][r], "gross": gross[r],
                                                                                   "net": x["net"][r], "entry_ms": x["entry_ms"][r].astype("i8"), "exit_ms": x["exit_ms"][r].astype("i8")}})
            total = [total[0] + book.settings, total[1] + book.trades]
            print(a, b, book.settings, "variants", book.trades, "trades,", int((~ok).sum()), "outside the minutes", flush=True)
            book.con.close()
    print("journals", *total, flush=True)


READERS = {f.__name__: f for f in (channels, patterns, situations, liquidation, tape, flow, scalper, pairs, grids, moving, journals)}


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) < 3 or not set(sys.argv[2:]) <= set(READERS) | set(RECORDED):
        raise SystemExit(__doc__ + "\nsources: " + " ".join((*RECORDED, *READERS)))
    chosen = sys.argv[2:]
    if len(chosen) > 1 and set(chosen) & set(RECORDED):
        raise SystemExit("a recorded audit replaces the judge of its process: run it alone")
    for one in chosen:
        if one in RECORDED:
            recorded(sys.argv[1], one)
        else:
            done = READERS[one](sys.argv[1])
            if done:
                print(one, done.settings, "settings", done.trades, "trades", flush=True)
