"""Simulated strategies on archive data through the existing research protocol.

Research only: no orders, no production database, every result carries
``trading_authorized=false``. Each hypothesis is a ``math.strategy.spec.v1``
StrategySpec whose features are registry chains (``math_research_methods``)
and is evaluated by ``math_backtest.research.experiment_protocol.run_protocol``
(walk-forward folds with purge + embargo, sealed final holdout, taker fee +
bounded spread/slippage + funding from data, baselines, ablations, DSR, SPA).

Steps (``--steps`` picks a subset):

1. ``fetch``     Bybit public trades (primary: the venue the system trades) for
                 ``BYBIT_SYMBOLS`` over ``--bybit-start..--bybit-end``,
                 aggregated per minute then deleted; Binance USD-M klines,
                 funding and metrics (proxy market) for ``--binance-months``,
                 each zip verified against its ``.CHECKSUM``.
2. ``run``       build ``math.backtest.market-history.v2`` documents, run every
                 spec with its sealed holdout, count every configuration.
3. ``holdout``   reveal the holdout ONCE for development survivors (verdict
                 ``OOS_RESEARCH_CANDIDATE``) with the frozen final model.
4. ``report``    compact summary JSON (``--report``) and a markdown table.

Usage::

    PYTHONPATH=math/python python math/scripts/run_archive_strategies.py \\
        --cache /path/to/cache --out docs/archive-strategies-results.json

Raw data are never written to the repository.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import archive_data as A  # noqa: E402

from math_backtest import market_store  # noqa: E402
from math_backtest.research import experiment_protocol as EP  # noqa: E402
from math_backtest.research.strategy_spec import normalize_spec, search_candidates  # noqa: E402

DAY_MS = 86_400_000
H_MS = 3_600_000
COST = {"id": "archive-research-v1", "maker_fee_rate": 0.0002, "taker_fee_rate": 0.0005,
        "fallback_half_spread_bps": 1.0, "fallback_slippage_bps": 2.0, "latency_bars": 1,
        "funding": "data", "perpetual": True}
PROTOCOL = {"folds": 4, "holdout_fraction": 0.2, "min_trades": 30, "min_holdout_trades": 10,
            "bootstrap": 300, "seed": 0}
BINANCE_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]
BYBIT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]


def ms(d):
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)


# ----------------------------------------------------------------- documents

def _derivative_rows(funding, metrics, lo, hi):
    rows = {}
    for t, rate in funding:
        if lo <= t <= hi:
            rows.setdefault(t, {"open_time": t})["funding_rate"] = rate
    for m in metrics:
        t = m["t"]
        if not lo <= t <= hi:
            continue
        r = rows.setdefault(t, {"open_time": t})
        if m["oi"] is not None and m["oi"] >= 0:
            r["open_interest"] = m["oi"]
        if m["ls"] is not None and m["ls"] > 0:
            # count_long_short_ratio = long accounts / short accounts
            r["long_short_buy_ratio"] = m["ls"] / (1 + m["ls"])
            r["long_short_sell_ratio"] = 1 / (1 + m["ls"])
    return [rows[t] for t in sorted(rows) if len(rows[t]) > 1]


def binance_document(cache, symbol, first_month, last_month, receipts):
    mos = list(A.months(first_month, last_month))
    candles, tape = A.binance_klines(cache, symbol, mos, receipts)
    funding = A.binance_funding(cache, symbol, mos, receipts)
    lo = candles[0]["open_time"]
    hi = candles[-1]["open_time"]
    days = list(A.days_between(datetime.fromtimestamp(lo / 1000, timezone.utc).date(),
                               datetime.fromtimestamp(hi / 1000, timezone.utc).date()))
    metrics = A.binance_metrics(cache, symbol, days, receipts)
    for c in candles:
        c["quality"] = "KLINE"
    return {"schema": market_store.MARKET_HISTORY_SCHEMA_V2, "symbol": symbol, "start_ms": lo, "end_ms": hi,
            "candles_1m": candles, "trade_aggregates_1m": tape,
            "derivatives": _derivative_rows(funding, metrics, lo, hi)}, funding, metrics


def bybit_document(cache, symbol, first, last, funding, metrics):
    """Bybit trade candles from complete daily trade files, quality
    ``ARCHIVE_VERIFIED`` in Grid's sense (whole exchange day aggregated; Bybit
    publishes no checksum, the download SHA-256 is recorded). The tape is the
    same per-minute aggregation Grid stores in ``candles_1m``. Derivatives are
    the Binance proxy (Bybit's history needs api.bybit.com, unreachable here)."""
    candles, tape, extra, profiles = [], [], {}, {}
    for d in A.days_between(first, last):
        got = A.bybit_minutes(cache, symbol, d)
        if got is None:
            continue
        rows, profile = got
        profiles[ms(d)] = profile
        for r in rows:
            v = r["buy_volume"] + r["sell_volume"]
            candles.append({"open_time": r["t"], "open": r["open"], "high": r["high"], "low": r["low"],
                            "close": r["close"], "volume": v, "turnover": r["turnover"],
                            "quality": "ARCHIVE_VERIFIED"})
            tape.append({"open_time": r["t"], "buy_volume": r["buy_volume"], "sell_volume": r["sell_volume"],
                         "trade_count": r["trade_count"]})
            extra[r["t"]] = r
    lo, hi = candles[0]["open_time"], candles[-1]["open_time"]
    return ({"schema": market_store.MARKET_HISTORY_SCHEMA_V2, "symbol": symbol, "start_ms": lo, "end_ms": hi,
             "candles_1m": candles, "trade_aggregates_1m": tape,
             "derivatives": _derivative_rows(funding, metrics, lo, hi)}, extra, profiles)


# ----------------------------------------------------------------- events

def session_events(times, step, hours):
    """Token ``utc_hour=HH`` on the bar whose CLOSE is at HH:00 UTC (known at the close)."""
    out = []
    for t in times:
        close = t + step
        if close % H_MS == 0:
            h = (close // H_MS) % 24
            if h in hours:
                out.append({"t": close, "tokens": [f"utc_hour={h:02d}"]})
    return out


def prior_day_levels(profiles):
    """{day_ms: (poc, vah, val)} of the PREVIOUS complete UTC day (Math
    ``market_math.volume_profile_value_area`` on the day's tick profile)."""
    from market_math import volume_profile_value_area
    out = {}
    for day in sorted(profiles):
        prof = {}
        for p, b, s in profiles[day]:
            prof[Decimal(repr(p))] = Decimal(repr(b + s))
        va = volume_profile_value_area(prof) if prof else None
        if va is not None:
            out[day + DAY_MS] = (float(va["poc"]), float(va["vah"]), float(va["val"]))
    return out


def poc_events(candles, step, levels):
    """Bars that cross the prior-day POC: ``poc_reclaim`` (open below, close
    above) and ``poc_reject`` (open above, close below). Known at the close."""
    out = []
    for c in candles:
        lv = levels.get(c.open_time // DAY_MS * DAY_MS)
        if lv is None:
            continue
        poc = lv[0]
        if c.open < poc < c.close:
            out.append({"t": c.open_time + step, "tokens": ["poc_reclaim"]})
        elif c.open > poc > c.close:
            out.append({"t": c.open_time + step, "tokens": ["poc_reject"]})
    return out


# ----------------------------------------------------------------- specs

def chain(fid, method, **params):
    return {"id": fid, "chain": [{"method": method, "params": params}]}


def spec(name, tf, features, side, conditions=None, holding=(4,), search=(), peer=None, trades=False,
         tokens=None, funding=True):
    raw = {"name": name, "source": {"kind": "strategy-spec-v1", "ref": "archive-strategies-v1:" + name},
           "data": {"timeframe": tf, "symbols": [], "peer_symbol": peer,
                    "requires": {"trades": trades, "funding": funding}},
           "features": features, "cost_model": COST,
           "exit": {"max_holding_bars": holding[0]}, "horizon_bars": holding[0]}
    if tokens:
        raw["entry"] = {"mode": "event_tokens", "side": side, "tokens": tokens}
    else:
        raw["entry"] = {"mode": "threshold", "side": side, "conditions": conditions}
    s = [dict(d) for d in search]
    if len(holding) > 1:
        s.append({"path": "exit.max_holding_bars", "values": list(holding)})
    raw["search"] = s
    return raw


def q(feature, op, threshold, kind="train_quantile"):
    return {"feature": feature, "op": op, "threshold": threshold, "threshold_kind": kind}


def hypotheses():
    """(id, hypothesis, universe, symbols, spec raw, events kind)."""
    H = []
    alts = ["ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]
    # H1 funding extremes (carry crowding) -> contrarian, 1h, 12 months proxy.
    fz = [chain("fz", "deriv.funding_zscore", window=168)]
    H.append(("H1s", "funding z-score high -> crowded longs pay, fade (short)", "binance", BINANCE_SYMBOLS,
              spec("arch.h1.funding_fade_short", "1h", fz, "short", [q("fz", ">", 2.0, "value")], (8, 24),
                   [{"path": "entry.conditions.0.threshold", "values": [1.5, 2.0, 2.5]}]), None))
    H.append(("H1l", "funding z-score low -> crowded shorts pay, fade (long)", "binance", BINANCE_SYMBOLS,
              spec("arch.h1.funding_fade_long", "1h", fz, "long", [q("fz", "<", -2.0, "value")], (8, 24),
                   [{"path": "entry.conditions.0.threshold", "values": [-1.5, -2.0, -2.5]}]), None))
    # H2 OI x price: a breakdown while OI falls is a long liquidation flush -> revert;
    # a breakout while OI falls is short covering -> revert.
    oi = [chain("doi", "deriv.oi_change", window=4), chain("brk", "vol.range_breakout", window=16)]
    H.append(("H2l", "breakdown below 16-bar low while OI falls (long liquidation) -> long revert", "binance",
              BINANCE_SYMBOLS,
              spec("arch.h2.oi_flush_long", "15m", oi, "long", [q("doi", "<", 0.1), q("brk", "<", 0.0, "value")],
                   (4, 16), [{"path": "entry.conditions.0.threshold", "values": [0.05, 0.1]}]), None))
    H.append(("H2s", "breakout above 16-bar high while OI falls (short covering) -> short revert", "binance",
              BINANCE_SYMBOLS,
              spec("arch.h2.oi_cover_short", "15m", oi, "short", [q("doi", "<", 0.1), q("brk", ">", 0.0, "value")],
                   (4, 16), [{"path": "entry.conditions.0.threshold", "values": [0.05, 0.1]}]), None))
    # H2d OI moving against price on a range break (new shorts into a breakdown / covering
    # into a breakout) -> fade. This variant was the first H2 run (mis-specified sign in
    # its description); it is kept and counted as its own hypothesis.
    dv = [chain("div", "deriv.oi_price_divergence", window=4), chain("brk", "vol.range_breakout", window=16)]
    H.append(("H2l_div", "breakdown while OI rises (new shorts) -> long fade", "binance", BINANCE_SYMBOLS,
              spec("arch.h2d.new_shorts_fade_long", "15m", dv, "long",
                   [q("div", "<", 0.1), q("brk", "<", 0.0, "value")], (4, 16),
                   [{"path": "entry.conditions.0.threshold", "values": [0.05, 0.1]}]), None))
    H.append(("H2s_div", "breakout while OI falls (covering) -> short fade, divergence form", "binance",
              BINANCE_SYMBOLS,
              spec("arch.h2d.covering_fade_short", "15m", dv, "short",
                   [q("div", "<", 0.1), q("brk", ">", 0.0, "value")], (4, 16),
                   [{"path": "entry.conditions.0.threshold", "values": [0.05, 0.1]}]), None))
    # H3 CVD / taker-imbalance divergence (absorption) on Bybit trades, 15m.
    cvd = [chain("cvd", "micro.cvd_divergence", window=8)]
    H.append(("H3s", "taker buying absorbed (CVD up, price flat) -> short", "bybit", BYBIT_SYMBOLS,
              spec("arch.h3.cvd_absorb_short", "15m", cvd, "short", [q("cvd", ">", 0.95)], (4, 8, 16),
                   [{"path": "entry.conditions.0.threshold", "values": [0.9, 0.95]}], trades=True), None))
    H.append(("H3l", "taker selling absorbed (CVD down, price flat) -> long", "bybit", BYBIT_SYMBOLS,
              spec("arch.h3.cvd_absorb_long", "15m", cvd, "long", [q("cvd", "<", 0.05)], (4, 8, 16),
                   [{"path": "entry.conditions.0.threshold", "values": [0.05, 0.1]}], trades=True), None))
    # H3b same on the 12-month proxy tape (Binance kline taker-buy volume).
    H.append(("H3s_p", "H3s on the Binance kline taker tape (proxy, 12 months)", "binance", BINANCE_SYMBOLS,
              spec("arch.h3p.cvd_absorb_short", "15m", cvd, "short", [q("cvd", ">", 0.95)], (4, 8, 16),
                   [{"path": "entry.conditions.0.threshold", "values": [0.9, 0.95]}], trades=True), None))
    H.append(("H3l_p", "H3l on the Binance kline taker tape (proxy, 12 months)", "binance", BINANCE_SYMBOLS,
              spec("arch.h3p.cvd_absorb_long", "15m", cvd, "long", [q("cvd", "<", 0.05)], (4, 8, 16),
                   [{"path": "entry.conditions.0.threshold", "values": [0.05, 0.1]}], trades=True), None))
    # H4 volatility squeeze -> breakout continuation, 1h.
    sq = [chain("cmp", "vol.compression_ratio", short=8, long=96), chain("brk", "vol.range_breakout", window=24)]
    H.append(("H4l", "range breakout up after compression -> long continuation", "binance", BINANCE_SYMBOLS,
              spec("arch.h4.squeeze_break_long", "1h", sq, "long", [q("cmp", "<", 0.3), q("brk", ">", 0.0, "value")],
                   (6, 24), [{"path": "entry.conditions.0.threshold", "values": [0.2, 0.3]}]), None))
    H.append(("H4s", "range breakdown after compression -> short continuation", "binance", BINANCE_SYMBOLS,
              spec("arch.h4.squeeze_break_short", "1h", sq, "short", [q("cmp", "<", 0.3), q("brk", "<", 0.0, "value")],
                   (6, 24), [{"path": "entry.conditions.0.threshold", "values": [0.2, 0.3]}]), None))
    # H5 BTC -> alt lead-lag: alt lagging BTC over the last bar catches up.
    rs = [chain("rs", "cross.relative_strength", window=4)]
    H.append(("H5l", "alt lagged BTC over the last hour (4x15m) (own - BTC very negative) -> long alt", "binance", alts,
              spec("arch.h5.leadlag_long", "15m", rs, "long", [q("rs", "<", 0.05)], (1, 4),
                   [{"path": "entry.conditions.0.threshold", "values": [0.02, 0.05]}], peer="BTCUSDT"), None))
    H.append(("H5s", "alt ran ahead of BTC over the last hour -> short alt", "binance", alts,
              spec("arch.h5.leadlag_short", "15m", rs, "short", [q("rs", ">", 0.95)], (1, 4),
                   [{"path": "entry.conditions.0.threshold", "values": [0.95, 0.98]}], peer="BTCUSDT"), None))
    # H6 prior-day POC reaction (system level: Math volume_profile_value_area on the tick profile).
    H.append(("H6l", "15m close back above prior-day POC (reclaim) -> long", "bybit", BYBIT_SYMBOLS,
              spec("arch.h6.poc_reclaim_long", "15m", [], "long", tokens=["poc_reclaim"], holding=(4, 16)), "poc"))
    H.append(("H6s", "15m close below prior-day POC (rejection) -> short", "bybit", BYBIT_SYMBOLS,
              spec("arch.h6.poc_reject_short", "15m", [], "short", tokens=["poc_reject"], holding=(4, 16)), "poc"))
    # H7 session effects, a priori hours (Asia 00, Europe 08, US 14 UTC), 1h, both sides.
    for hour in (0, 8, 14):
        for side in ("long", "short"):
            H.append((f"H7{side[0]}{hour:02d}", f"{side} for 1-4h after the {hour:02d}:00 UTC session open",
                      "binance", BINANCE_SYMBOLS,
                      spec(f"arch.h7.session_{hour:02d}_{side}", "1h", [], side, tokens=[f"utc_hour={hour:02d}"],
                           holding=(1, 4)), "session"))
    # H8 crowd positioning (account long/short ratio) contrarian, 1h.
    ls = [chain("ls", "deriv.long_short_zscore", window=168)]
    H.append(("H8s", "accounts unusually long (L/S z high) -> short", "binance", BINANCE_SYMBOLS,
              spec("arch.h8.crowd_long_fade", "1h", ls, "short", [q("ls", ">", 2.0, "value")], (8, 24),
                   [{"path": "entry.conditions.0.threshold", "values": [1.5, 2.0]}]), None))
    H.append(("H8l", "accounts unusually short (L/S z low) -> long", "binance", BINANCE_SYMBOLS,
              spec("arch.h8.crowd_short_fade", "1h", ls, "long", [q("ls", "<", -2.0, "value")], (8, 24),
                   [{"path": "entry.conditions.0.threshold", "values": [-1.5, -2.0]}]), None))
    # H9 liquidity-regime filter: H3 absorption only in active markets (activity ratio > 1).
    cvd_act = cvd + [chain("act", "micro.activity_ratio", short=4, long=96)]
    H.append(("H9s", "H3s only when trading activity is above its 24h mean", "bybit", BYBIT_SYMBOLS,
              spec("arch.h9.cvd_absorb_short_active", "15m", cvd_act, "short",
                   [q("cvd", ">", 0.95), q("act", ">", 1.0, "value")], (4, 8, 16), trades=True), None))
    H.append(("H9l", "H3l only when trading activity is above its 24h mean", "bybit", BYBIT_SYMBOLS,
              spec("arch.h9.cvd_absorb_long_active", "15m", cvd_act, "long",
                   [q("cvd", "<", 0.05), q("act", ">", 1.0, "value")], (4, 8, 16), trades=True), None))
    return H


# ----------------------------------------------------------------- running

class Stores:
    """History documents validated by Math ``load_market_history`` once and
    reused: the protocol receives a stub document whose identity selects the
    loaded store (the protocol code itself is unchanged)."""

    def __init__(self):
        self.by_key = {}
        self.original = EP.load_market_history

    def add(self, universe, doc):
        store = market_store.load_market_history(doc)
        key = (universe, doc["symbol"])
        self.by_key[key] = store
        return {"schema": doc["schema"], "symbol": doc["symbol"], "start_ms": doc["start_ms"],
                "end_ms": doc["end_ms"], "_universe": universe}

    def __enter__(self):
        EP.load_market_history = lambda h: self.by_key[(h["_universe"], h["symbol"])]
        return self

    def __exit__(self, *exc):
        EP.load_market_history = self.original


def window(stub_docs, step):
    lo = max(d["start_ms"] for d in stub_docs)
    hi = min(d["end_ms"] for d in stub_docs)
    lo = -(-lo // DAY_MS) * DAY_MS          # first full UTC day
    hi = hi // step * step - step
    return lo, hi


def compact(result):
    """The parts of a protocol result kept in the results JSON."""
    keep = ("verdict", "dev_verdict", "reasons", "oos", "dsr", "spa", "baselines", "ablations", "regimes",
            "attempts", "execution_assumptions", "final_model", "holdout", "spec_sha256", "lineage_sha256",
            "trading_authorized", "execution_authority", "qualified", "compute", "window", "symbols",
            "data_sha256", "cost_model_sha256")
    out = {k: result.get(k) for k in keep if k in result}
    out["folds"] = [{k: f.get(k) for k in ("fold", "status", "params", "metrics", "test")}
                    for f in result.get("folds", [])]
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cache", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--steps", default="fetch,run,holdout")
    ap.add_argument("--only", default="", help="comma separated hypothesis ids")
    ap.add_argument("--bybit-start", default="2026-09-25")
    ap.add_argument("--bybit-end", default="2026-12-24")
    ap.add_argument("--binance-first", default="2025-12")
    ap.add_argument("--binance-last", default="2026-11")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--report", default="", help="compact results JSON for docs (step 'report')")
    a = ap.parse_args(argv)
    steps = set(a.steps.split(","))
    bfirst, blast = A.parse_day(a.bybit_start), A.parse_day(a.bybit_end)
    m1 = tuple(int(x) for x in a.binance_first.split("-"))
    m2 = tuple(int(x) for x in a.binance_last.split("-"))
    log = lambda m: print(time.strftime("%H:%M:%S"), m, flush=True)  # noqa: E731
    bybit_receipts = []
    if "fetch" in steps:
        bybit_receipts = A.fetch_bybit(a.cache, BYBIT_SYMBOLS, bfirst, blast, a.workers, log)
    hyps = hypotheses()
    if a.only:
        wanted = set(a.only.split(","))
        hyps = [h for h in hyps if h[0] in wanted]
    results = {"schema": "archive-strategies.results.v1", "generated_at": datetime.now(timezone.utc).isoformat(),
               "trading_authorized": False, "execution_authority": False, "cost_model": COST,
               "protocol": PROTOCOL, "hypotheses": [], "data": {}}
    if os.path.exists(a.out):
        prev = json.load(open(a.out))
        rerun = {x[0] for x in hyps} if "run" in steps else set()
        results["hypotheses"] = [h for h in prev.get("hypotheses", []) if h["id"] not in rerun]
        results["study"] = prev.get("study")
        results["data"] = prev.get("data", {})
    if "report" in steps and not ({"run", "holdout"} & steps):
        report(results, a.report)
        return 0
    if not ({"run", "holdout"} & steps):
        return 0
    # Every configuration of every hypothesis in the study is a trial for DSR.
    all_hyps = hypotheses()
    total_configs = sum(len(search_candidates(normalize_spec(h[4]).document())) for h in all_hyps)
    stores = Stores()
    stubs = {"binance": {}, "bybit": {}}
    extras = {}
    receipts = {"binance": [], "bybit": bybit_receipts}
    needed = {(h[2], s) for h in hyps for s in h[3]} | {("binance", "BTCUSDT") for h in hyps if h[4]["data"]["peer_symbol"]}
    proxy = {}
    for sym in BINANCE_SYMBOLS:
        if ("binance", sym) not in needed and ("bybit", sym) not in needed:
            continue
        log(f"binance document {sym}")
        doc, funding, metrics = binance_document(a.cache, sym, m1, m2, receipts["binance"])
        proxy[sym] = (funding, metrics)
        if ("binance", sym) in needed:
            stubs["binance"][sym] = stores.add("binance", doc)
        del doc
    for sym in BYBIT_SYMBOLS:
        if ("bybit", sym) not in needed:
            continue
        log(f"bybit document {sym}")
        if not bybit_receipts:
            for d in A.days_between(bfirst, blast):
                r = A.bybit_day(a.cache, sym, d)
                if r:
                    receipts["bybit"].append(r)
        # Binance funding/metrics end with the last monthly file; later Bybit bars use assumed funding (flagged).
        doc, extra, profiles = bybit_document(a.cache, sym, bfirst, blast, *proxy.get(sym, ([], [])))
        stubs["bybit"][sym] = stores.add("bybit", doc)
        extras[sym] = (extra, profiles)
        del doc
    data = results.setdefault("data", {})
    if stubs["binance"]:
        data["binance_proxy"] = {
            "files": len(receipts["binance"]),
            "all_checksums_verified": all(r["checksum_verified"] for r in receipts["binance"]),
            "months": f"{a.binance_first}..{a.binance_last}", "symbols": sorted(stubs["binance"]),
            "sha256_by_file": {r["file"]: r["sha256"] for r in receipts["binance"]}}
    if stubs["bybit"]:
        data["bybit"] = {
            "files": len(receipts["bybit"]), "days": f"{a.bybit_start}..{a.bybit_end}",
            "symbols": sorted(stubs["bybit"]), "trades": sum(r["trades"] for r in receipts["bybit"]),
            "minutes": sum(r["minutes"] for r in receipts["bybit"]),
            "rpi_trades": sum(r.get("rpi_trades", 0) for r in receipts["bybit"]),
            "checksum": "none published by Bybit; SHA-256 of every download recorded",
            "sha256_by_file": {r["file"]: r["sha256"] for r in receipts["bybit"]}}
    with stores:
        for hid, text, universe, symbols, raw, events_kind in hyps:
            doc = normalize_spec(raw).document()
            step = EP.TIMEFRAME_MS[doc["data"]["timeframe"]]
            syms = [s for s in symbols if s in stubs[universe]]
            hist = [stubs[universe][s] for s in syms]
            peer = doc["data"]["peer_symbol"]
            if peer:
                hist.append(stubs[universe][peer])
            lo, hi = window(hist, step)
            events = {}
            if events_kind:
                for s in syms:
                    store = stores.by_key[(universe, s)]
                    bars = list(store.iter_candles(s, doc["data"]["timeframe"], start_ms=lo, end_ms=hi))
                    if events_kind == "session":
                        hour = int(raw["entry"]["tokens"][0].split("=")[1])
                        events[s] = session_events([c.open_time for c in bars], step, {hour})
                    else:
                        events[s] = poc_events(bars, step, prior_day_levels(extras[s][1]))
            own = len(search_candidates(doc))
            request = {"schema": EP.REQUEST_SCHEMA, "spec": raw, "histories": hist, "symbols": syms,
                       "start_ms": lo, "end_ms": hi, "protocol": PROTOCOL, "events": events,
                       "prior_attempts": total_configs - own}
            entry = next((h for h in results["hypotheses"] if h["id"] == hid), None)
            if "run" in steps:
                log(f"run {hid} {raw['name']} {syms} {doc['data']['timeframe']}")
                t0 = time.time()
                res = EP.run_protocol(request)
                entry = {"id": hid, "hypothesis": text, "universe": universe, "name": raw["name"],
                         "timeframe": doc["data"]["timeframe"], "symbols": syms, "peer": peer,
                         "configurations": own, "events": {s: len(v) for s, v in events.items()},
                         "dev": compact(EP.planner_view(res)), "seconds": round(time.time() - t0, 1)}
                results["hypotheses"] = [h for h in results["hypotheses"] if h["id"] != hid] + [entry]
                log(f"  {hid}: {entry['dev']['verdict']} net={entry['dev']['oos']['net_pnl']:.1f} "
                    f"sharpe={entry['dev']['oos']['sharpe']:.2f} trades={entry['dev']['oos']['trades']} "
                    f"dsr={entry['dev']['dsr']['deflated_sharpe_ratio']:.3f} ({entry['seconds']}s)")
                _save(a.out, results)
            if "holdout" in steps and entry and entry["dev"]["verdict"] == "OOS_RESEARCH_CANDIDATE" \
                    and "revealed" not in entry:
                # One reveal per lineage, the frozen final model, no re-tuning afterwards.
                log(f"reveal holdout {hid}")
                res = EP.run_protocol(dict(request, reveal_holdout=True))
                entry["revealed"] = {"verdict": res["verdict"], "holdout": res["holdout"]}
                _save(a.out, results)
    total_attempts = sum(h["dev"]["attempts"]["this_run"] for h in results["hypotheses"])
    results["study"] = {"hypotheses": len(results["hypotheses"]), "configurations": total_configs,
                        "protocol_evaluations": total_attempts}
    _save(a.out, results)
    if "report" in steps:
        report(results, a.report)
    return 0


def _gross_edge_bps(oos):
    """Mean gross PnL per unit of traded notional, bps per round trip (fees are
    taker on both sides: notional ~= fees / (2 x taker))."""
    if not oos.get("fees"):
        return None
    return oos["gross_pnl"] / (oos["fees"] / (2 * COST["taker_fee_rate"])) * 1e4


def report(results, path):
    rows = []
    for h in results["hypotheses"]:
        d, o = h["dev"], h["dev"]["oos"]
        regimes = {k: {"trades": v["trades"], "net_pnl": round(v["net_pnl"], 2)}
                   for k, v in sorted(d.get("regimes", {}).items())}
        base = {k: round(v["risk_matched_sharpe_difference"], 3) for k, v in (d.get("baselines") or {}).items()}
        abl = [{"variant": a["variant"], "net_pnl": round(a["net_pnl"], 2), "trades": a["trades"],
                "risk_matched_contribution_annual": None if a.get("risk_matched_contribution_annual") is None
                else round(a["risk_matched_contribution_annual"], 4)} for a in d.get("ablations", [])]
        rows.append({"id": h["id"], "name": h["name"], "hypothesis": h["hypothesis"], "universe": h["universe"],
                     "timeframe": h["timeframe"], "symbols": h["symbols"], "configurations": h["configurations"],
                     "verdict": d["verdict"], "reasons": d["reasons"], "trades": o["trades"],
                     "gross_pnl": round(o["gross_pnl"], 2), "fees": round(o["fees"], 2),
                     "spread_slippage": round(o["spread_cost"] + o["slippage_cost"], 2),
                     "funding": round(o["funding"], 2), "net_pnl": round(o["net_pnl"], 2),
                     "total_return": round(o["total_return"], 5), "sharpe_annual": round(o["sharpe_annual"], 3),
                     "max_drawdown": round(o["max_drawdown"], 5), "hit_rate": round(o["hit_rate"], 3),
                     "profitable_folds": f"{o['profitable_folds']}/{o['folds_evaluated']}",
                     "gross_edge_bps_per_round_trip": None if _gross_edge_bps(o) is None
                     else round(_gross_edge_bps(o), 2),
                     "dsr": round(d["dsr"]["deflated_sharpe_ratio"], 4), "dsr_trials": d["dsr"]["trials"],
                     "spa_p": round(d["spa"]["spa_p_value"], 4), "baselines_sharpe_diff": base,
                     "ablations": abl, "regimes": regimes, "attempts_this_run": d["attempts"]["this_run"],
                     "execution_assumptions": d.get("execution_assumptions"),
                     "fold_params": [f.get("params") for f in d.get("folds", [])],
                     "revealed_holdout": h.get("revealed")})
    out = {"schema": "archive-strategies.summary.v1", "trading_authorized": False, "execution_authority": False,
           "cost_model": results["cost_model"], "protocol": results["protocol"], "study": results.get("study"),
           # Binance files equal their published .CHECKSUM (count kept); Bybit has no
           # published checksum, so the SHA-256 of every download is the only identity.
           "data": {k: {kk: vv for kk, vv in v.items() if kk != "sha256_by_file" or k == "bybit"}
                    for k, v in results.get("data", {}).items()},
           "hypotheses": rows}
    if path:
        _save(path, out)
    print("| id | verdict | trades | gross | costs | funding | net | Sharpe(ann) | maxDD | edge bps | DSR | SPA p |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        print(f"| {r['id']} | {r['verdict']} | {r['trades']} | {r['gross_pnl']} | "
              f"{round(r['fees'] + r['spread_slippage'], 1)} | {r['funding']} | {r['net_pnl']} | {r['sharpe_annual']} | "
              f"{r['max_drawdown']:.2%} | {r['gross_edge_bps_per_round_trip']} | {r['dsr']} | {r['spa_p']} |")
    return out


def _save(path, results):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(results, f, indent=1, sort_keys=True, default=str)
    os.replace(tmp, path)


if __name__ == "__main__":
    sys.exit(main())
