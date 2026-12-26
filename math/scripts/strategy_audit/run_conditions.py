"""Search of entry conditions (``strategy_audit.conditions``) for every strategy of the audit.

    python -m strategy_audit.run_conditions <directory> [<directory> ...] [options]

Each directory holds one symbol's ``minutes.npz`` (``strategy_audit.data`` or
``strategy_audit.bybit_cache``); several directories are pooled into one set of
trades per strategy. Optional, per directory: ``book-minutes/`` (order book),
``book-templates/`` and ``book-bars-*.npz`` (``run_book features``),
``journal-*.npz`` (``run_journal export``), ``sources.json`` (proxy marks).

Options:
  --out DIR            results (default: <first directory>/conditions); one JSON per strategy
  --only TEXT          only strategies whose name contains TEXT (comma: any of them)
  --scalp TF,...       timeframes of the scalp generators (default 5m,15m,1h,4h)
  --levels NAME,...    level families (default: all of ``levels.FAMILIES``)
  --rules DIR          rule_replay runs: DIR/*/rule_trades.jsonl
  --holdout-from DAY   sealed from this UTC day (default: the last 20 % of each strategy's span)
  --min-trades N --min-days N --folds N
  --doc PATH           also write the Russian report (docs/CONDITION-SEARCH.md)
  --force              compute again what is already done

Resumable: a strategy whose JSON exists is not computed again. Runs below
normal priority and waits while the CPU is busy (live collection on the same machine).
Every base trade is taken (``overlap=True``: each signal is a trade), so a
filter removes trades and adds none.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parents[1]
for p in (HERE, HERE.parent / "python", HERE.parents[1] / "grid"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from strategy_audit import conditions as cs, data, engine, evaluate, levels as lv, signals  # noqa: E402
from strategy_audit.run_scalp import GENERATORS  # noqa: E402

SCALP_TF = {"5m": 5, "15m": 15, "1h": 60, "4h": 240}
SCALP_HOLD, SCALP_BUFFER = 48, .25
KINDS = {lv.BREAK: "LEVEL_BREAKOUT", lv.FALSE: "LEVEL_FALSE_BREAKOUT", lv.RETEST: "LEVEL_RETEST", lv.BOUNCE: "LEVEL_BOUNCE"}
CPU_LIMIT = 75


def low_priority():
    try:
        os.nice(10)
    except (AttributeError, OSError):          # pragma: no cover - Windows
        pass


def wait_for_cpu():
    try:
        import psutil
    except ImportError:                         # pragma: no cover
        return
    while psutil.cpu_percent(1) > CPU_LIMIT:
        time.sleep(5)


def safe(name):
    return re.sub(r"[^A-Za-z0-9_.-]+", "__", name)


class Levels(lv.Levels):
    """``levels.Levels`` that also takes a family without any event (a short history): its
    ``_table`` indexes an empty array with a mask of length one (levels.py, ``same = np.r_[False, ...]``)."""

    def _table(self, name, watch, w, ev):
        if len(ev):
            return super()._table(name, watch, w, ev)
        i8, f8 = np.empty(0, "i8"), np.empty(0, "f8")
        return {"bar": i8, "kind": i8, "dir": i8, "level": f8, "extreme": f8, "visits": i8, "age": i8, "held": i8,
                "t": i8, "fill": i8, "close": f8, "atr": f8, "bar_minutes": watch}


class Market:
    """One symbol's minutes and what is built from them, made when first needed."""

    def __init__(self, directory):
        self.dir = Path(directory)
        self.name = self.dir.name
        self._m = self._ctx = self._L = None
        self._bars = {}
        src = self.dir / "sources.json"
        raw = json.loads(src.read_text(encoding="utf-8")) if src.exists() else {}
        self.sources = {k: cs.PROXY if "proxy" in str(v) else cs.NO_DATA if "no data" in str(v) else "есть" for k, v in raw.items()}

    @property
    def m(self):
        if self._m is None:
            self._m = data.load(self.dir)
        return self._m

    def bars(self, minutes):
        if minutes not in self._bars:
            self._bars[minutes] = data.resample(self.m, minutes)
        return self._bars[minutes]

    @property
    def L(self):
        if self._L is None:
            self._L = Levels(self.m)
        return self._L

    @property
    def ctx(self):
        if self._ctx is None:
            book = None
            if any((self.dir / "book-minutes").glob("*.npz")):
                from strategy_audit import books
                book = lv.Book(self.m, books.load(self.dir))
            self._ctx = cs.Context(self.m, levels=self.L, book=book, sources=self.sources)
            if book is None:
                self.sources.setdefault("book", cs.NO_DATA)
        return self._ctx


def _pack(mk, tr, X, checks):
    m = mk.m
    return {"entry": m["t"][tr.entry], "exit": m["t"][tr.exit], "net": tr.net, "X": X, "checks": checks, "symbol": mk.name}


def scalp(mk, gen, tf):
    minutes = SCALP_TF[tf]
    b = mk.bars(minutes)
    s = GENERATORS[gen](b, minutes * data.MIN)
    if not len(s):
        return None
    stop, target, reach = signals.policy_exits(b, s, SCALP_HOLD, SCALP_BUFFER)
    tr = engine.simulate(mk.m, b["i1"][s.bar], s.side, stop, target, np.full(len(s), SCALP_HOLD * minutes), overlap=True, max_reach=reach)
    if not len(tr):
        return None
    bar = s.bar[tr.signal]
    X = mk.ctx.at(tr.entry, tr.side, bars=b, bar=bar)
    atr, rank, volume = signals.volatility(b)
    X["bar_volume_x"], X["bar_atr_pct"] = volume[bar], rank[bar]
    decided = b["t"][bar] + minutes * data.MIN
    checks = {"fill_after_signal": float((mk.m["t"][tr.entry] >= decided).mean()),
              "stop_on_its_side": float(((mk.m["o"][tr.entry] - stop[tr.signal]) * tr.side > 0).mean()),
              "signals": int(len(s)), "trades": int(len(tr))}
    return _pack(mk, tr, X, checks)


def level(mk, name, kind):
    from strategy_audit import run_levels
    L, m = mk.L, mk.m
    e = L.events[name]
    mine = np.flatnonzero((e["kind"] == kind) & (e["fill"] < len(m["t"])))
    if not len(mine):
        return None
    mine = mine[np.argsort(e["fill"][mine], kind="stable")]
    hold = run_levels.holding(name)
    stop = run_levels.stops(e, .25)
    raw = m["o"][np.minimum(e["fill"], len(m["t"]) - 1)]
    floor = engine.min_target(e["dir"], raw * (1 + e["dir"] * engine.COSTS.slip_bps / 1e4), stop, hold)
    goal = L.target(name, floor)
    tr = engine.simulate(m, e["fill"][mine], e["dir"][mine], stop[mine], goal[mine], np.full(len(mine), hold), overlap=True)
    if not len(tr):
        return None
    ev = mine[tr.signal]
    own, watch, _ = lv.FAMILIES[name]
    X = mk.ctx.at(tr.entry, tr.side, bars=L.bars[watch], bar=e["bar"][ev])
    count, poc, rounded = L.confluence(name)
    with np.errstate(invalid="ignore", divide="ignore"):
        X.update(level_tf=np.full(len(ev), float(own)), level_confluence=count[ev].astype("f8"), level_poc=poc[ev].astype("f8"),
                 level_round=rounded[ev].astype("f8"), level_touches=e["visits"][ev].astype("f8"),
                 level_age_hours=e["age"][ev] * watch / 60.0, level_first_touch=(e["visits"][ev] <= 1).astype("f8"),
                 level_distance_atr=(e["close"][ev] - e["level"][ev]) * e["dir"][ev] / e["atr"][ev],
                 level_has_target=np.isfinite(goal[ev]).astype("f8"))
    s = L.sets[name]
    lvl = e["level"][ev]
    order = np.lexsort((s["known"], s["price"]))
    price, since = s["price"][order], s["known"][order]
    j = np.minimum(np.searchsorted(price, lvl), len(price) - 1)
    exists = (price[j] == lvl) & (since[j] <= e["t"][ev])          # the level was known when the event was decided
    checks = {"fill_after_signal": float((m["t"][tr.entry] >= e["t"][ev]).mean()),
              "close_on_the_trade_side": float(((e["close"][ev] - lvl) * e["dir"][ev] >= 0).mean()),
              "level_exists": float(exists.mean()), "events": int(len(mine)), "trades": int(len(tr))}
    return _pack(mk, tr, X, checks)


def journal(mk, path):
    from strategy_audit import run_journal
    name = Path(path).stem.split("-")[1]
    with np.load(path) as z:
        rows, names = z["rows"], [str(x) for x in z["variants"]]
    counts = {v: int((rows[:, 0] == k + 1).sum()) for k, v in enumerate(names)}
    default = run_journal.DEFAULTS.get(name) or max(counts, key=counts.get)
    pick = rows[rows[:, 0] == names.index(default) + 1]
    tr = run_journal.trades(mk.m, pick, name == "legacy_grid")
    if not len(tr):
        return None
    X = mk.ctx.at(tr.entry, tr.side)
    out = _pack(mk, tr, X, {"variant": default, "trades": int(len(tr))})
    out["entry"], out["exit"] = np.sort(pick[:, 1]).astype("i8"), pick[np.argsort(pick[:, 1], kind="stable"), 2].astype("i8")
    return out


def rule(mk, path):
    rows = [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]
    if not rows:
        return None
    m = mk.m
    entry = np.array([r["entry_ms"] for r in rows], "i8")
    order = np.argsort(entry, kind="stable")
    entry = entry[order]
    exit_ = np.array([r["exit_ms"] for r in rows], "i8")[order]
    side = np.array([1 if r["side"] == "LONG" else -1 for r in rows])[order]
    net = np.array([r["net_pct"] / 100 for r in rows], "f8")[order]
    fill = np.clip(np.searchsorted(m["t"], entry, side="right") - 1, 0, None)
    X = mk.ctx.at(fill, side)
    return {"entry": entry, "exit": exit_, "net": net, "X": X, "checks": {"trades": len(rows)}, "symbol": mk.name}


def book_template(mk, template):
    """Trades of one ``run_book`` template, every timeframe and liquidity pooled (they are features)."""
    from strategy_audit import run_book
    m = mk.m
    parts = []
    for tf, minutes in run_book.TIMEFRAMES.items():
        bars_file = mk.dir / f"book-bars-{tf}.npz"
        if not bars_file.exists():
            continue
        with np.load(bars_file) as z:
            b = {k: z[k] for k in z.files}
        for f in sorted((mk.dir / "book-templates").glob(f"{tf}-*.npz")):
            with np.load(f) as z:
                names, rows = [str(x) for x in z["names"]], z["rows"]
            for k, name in enumerate(names):
                tpl, liquidity, side = name.split("/")
                if tpl != template:
                    continue
                x = rows[rows[:, 0] == k]
                if template == "level_imbalance_filter":
                    x = x[np.isfinite(x[:, 4]) & (x[:, 4] * (1 if side == "long" else -1) > 0)]
                x = x[np.isfinite(x[:, 2]) & np.isfinite(x[:, 3])]
                if len(x):
                    parts.append((tf, minutes, b, 1 if side == "long" else -1, liquidity, x))
    out = []
    for tf, minutes, b, s, liquidity, x in parts:
        x = x[np.argsort(x[:, 1], kind="stable")]
        i = np.searchsorted(b["t"], x[:, 1])
        px = b["c"][i]
        side = np.full(len(i), s)
        tr = engine.simulate(m, b["i1"][i], side, px * (1 - side * x[:, 3] / 1e4), px * (1 + side * x[:, 2] / 1e4),
                             np.full(len(i), run_book.HOLDING[tf] * minutes), overlap=True)
        if not len(tr):
            continue
        X = mk.ctx.at(tr.entry, tr.side, bars=b, bar=i[tr.signal])
        X["book_tf"] = np.full(len(tr), float(minutes))
        X["liquidity_band"] = np.full(len(tr), float(liquidity == "band"))
        out.append(_pack(mk, tr, X, {"trades": int(len(tr))}))
    return merge(out)


def merge(parts):
    parts = [p for p in parts if p is not None and len(p["net"])]
    if not parts:
        return None
    keys = sorted(set().union(*(p["X"] for p in parts)))
    X = {k: np.concatenate([p["X"].get(k, np.full(len(p["net"]), np.nan)) for p in parts]) for k in keys}
    out = {"entry": np.concatenate([p["entry"] for p in parts]), "exit": np.concatenate([p["exit"] for p in parts]),
           "net": np.concatenate([p["net"] for p in parts]), "X": X,
           "checks": {}, "symbols": {}}
    for p in parts:
        for sym, n in (p.get("symbols") or {p.get("symbol", "?"): len(p["net"])}).items():
            out["symbols"][sym] = out["symbols"].get(sym, 0) + n
        for k, v in p["checks"].items():
            if isinstance(v, float) and k != "variant":
                out["checks"].setdefault(k, []).append((v, len(p["net"])))
    out["checks"] = {k: round(sum(a * n for a, n in v) / max(sum(n for _, n in v), 1), 4) for k, v in out["checks"].items()}
    return out


def strategies(markets, scalp_tf, families, rules_dir=None):
    """{name: job}; a job returns (TradeSet, features, meta) of every market pooled, or None."""
    jobs = {}

    def job(make):
        def run():
            got = merge([make(mk) for mk in markets])
            if got is None:
                return None
            if got.get("checks", {}).get("fill_after_signal", 1.0) < 1.0:
                raise AssertionError("a trade filled before its signal")
            sources = {}
            for mk in markets:
                sources.update(mk.sources)
            meta = {"checks": got["checks"], "symbols": got["symbols"], "sources": sources}
            return cs.TradeSet(got["entry"], got["exit"], got["net"]), got["X"], meta
        return run
    for gen in GENERATORS:
        for tf in scalp_tf:
            jobs[f"{gen}/{tf}"] = job(lambda mk, g=gen, t=tf: scalp(mk, g, t))
    for kind, label in KINDS.items():
        for name in families:
            jobs[f"{label}/{name}"] = job(lambda mk, n=name, k=kind: level(mk, n, k))
        if len(families) > 1:
            jobs[f"{label}/all"] = job(lambda mk, k=kind: merge([level(mk, n, k) for n in families]))
    first = markets[0].dir
    for f in sorted(first.glob("journal-*.npz")):
        jobs[f"JOURNAL/{f.stem[8:]}"] = job(lambda mk, f=f: journal(mk, mk.dir / f.name) if (mk.dir / f.name).exists() else None)
    if (first / "book-templates").is_dir():
        from math_backtest.research.book_strategies import TEMPLATES
        for t in TEMPLATES:
            jobs[f"BOOK/{t}"] = job(lambda mk, t=t: book_template(mk, t) if (mk.dir / "book-templates").is_dir() else None)
    if rules_dir:
        for f in sorted(Path(rules_dir).glob("*/rule_trades.jsonl")):
            jobs[f"RULE/{f.parent.name}"] = job(lambda mk, f=f: rule(mk, f) if mk is markets[0] else None)
    return jobs


def run_all(jobs, out, cfg, polite=False):
    """Search every job not done yet; returns {name: record}. A record is written when it is complete.
    ``polite``: wait while the machine is busy before each strategy."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    done = {}
    for name, job in jobs.items():
        path = out / f"{safe(name)}.json"
        if path.exists():
            done[name] = json.loads(path.read_text(encoding="utf-8"))
            continue
        if polite:
            wait_for_cpu()
        began = time.time()
        got = job()
        if got is None:
            rec = {"strategy": name, "trades": 0, "verdict": "мало данных", "summary": ["Сделок нет."]}
        else:
            trades, X, meta = got
            sources = meta.pop("sources", None) if isinstance(meta, dict) else None
            rec = cs.search(trades, X, cfg, sources=sources)
            rec.update(strategy=name, **(meta or {}))
        rec["seconds"] = round(time.time() - began, 1)
        part = path.with_suffix(".part")
        part.write_text(json.dumps(rec, ensure_ascii=False, default=_json), encoding="utf-8")
        os.replace(part, path)
        done[name] = rec
        print(name, rec.get("trades"), rec.get("verdict"), rec["seconds"], "s", flush=True)
    return done


def _json(x):
    if isinstance(x, np.generic):
        return x.item()
    if isinstance(x, np.ndarray):
        return x.tolist()
    raise TypeError(type(x))


def main(argv):
    args, opts = [], {}
    it = iter(argv)
    for a in it:
        if a.startswith("--"):
            opts[a[2:]] = True if a == "--force" else next(it)
        else:
            args.append(a)
    if not args:
        raise SystemExit(__doc__)
    low_priority()
    markets = [Market(d) for d in args]
    out = Path(opts.get("out") or Path(args[0]) / "conditions")
    if opts.get("force") and out.exists():
        for f in out.glob("*.json"):
            f.unlink()
    cfg = cs.Config(min_trades=int(opts.get("min-trades", 30)), min_days=int(opts.get("min-days", 10)), folds=int(opts.get("folds", 4)),
                    holdout_from_ms=evaluate.ms(opts["holdout-from"]) if "holdout-from" in opts else None)
    scalp_tf = opts.get("scalp", ",".join(SCALP_TF)).split(",")
    families = opts.get("levels", ",".join(lv.FAMILIES)).split(",")
    jobs = strategies(markets, scalp_tf, families, opts.get("rules"))
    if "only" in opts:
        want = opts["only"].split(",")
        jobs = {k: v for k, v in jobs.items() if any(w in k for w in want)}
    done = run_all(jobs, out, cfg, polite=True)
    table = [{k: r.get(k) for k in ("strategy", "trades", "verdict", "summary", "conditions_tested", "base_oos", "checks", "symbols")}
             for r in done.values()]
    (out.parent / "conditions.json").write_text(json.dumps(table, ensure_ascii=False, indent=1, default=_json), encoding="utf-8")
    if "doc" in opts:
        from strategy_audit import condition_report
        Path(opts["doc"]).write_text(condition_report.render(done, markets, cfg), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1:])
