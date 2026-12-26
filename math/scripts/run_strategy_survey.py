"""Strategy survey: what do the system's existing strategies earn on real history?

Research only. Nothing here places orders or grants authority; every output
row carries ``trading_authorized=false``.

Usage (from the repo root; PYTHONPATH must contain math/python, grid and math/scripts):

  python math/scripts/survey_data.py binance --cache $CACHE      # verified Binance zips
  python math/scripts/survey_data.py bybit   --cache $CACHE      # Bybit trades -> 1m bars
  python math/scripts/run_strategy_survey.py --cache $CACHE --out docs/strategy-survey-results.json

Stages (each uses the system's own engine):

* ``legacy``   Math builtin ``legacy_grid`` (28 variants) through
               ``engine.executor.execute_strategy`` on 1m bars; costs re-priced
               to the survey cost model; variant chosen walk-forward.
* ``scalp``    the EXECUTABLE research hypotheses (``research_scalp``):
               ``scalp_entries`` generators + ``pattern_evaluation`` (5 folds,
               ``execution.simulate_trade``) on 5m/15m bars, a small grid,
               matched-frequency random-entry control.
* ``protocol`` StrategySpec templates through ``experiment_protocol.run_protocol``
               (walk-forward, purge/embargo, sealed holdout, DSR, SPA, baselines):
               series-composition methods, research-orchestrator node chains,
               Grid micro-agent (Delta/Volume) consensus events and a random
               event control at matched frequency.

The holdout is revealed once, after all development results are fixed, with
``experiment_protocol.evaluate_holdout`` on the frozen final model.
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
import os
import random
import statistics as st
import sys
import time
from multiprocessing import Pool

import survey_history as H

AUTH = {"trading_authorized": False, "execution_authority": False, "qualified": False}
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]
FEE_TAKER = 0.0005
FEE_MAKER = 0.0002
HALF_SPREAD_BPS = 1.0
SLIPPAGE_BPS = 2.0
COST_MODEL = {"id": "survey-taker5bp", "maker_fee_rate": FEE_MAKER, "taker_fee_rate": FEE_TAKER,
              "fallback_half_spread_bps": HALF_SPREAD_BPS, "fallback_slippage_bps": SLIPPAGE_BPS,
              "latency_bars": 1, "funding": "data", "assumed_funding_bps_per_8h": 1.0,
              "max_book_participation": None, "perpetual": True}
HOLDOUT_FRACTION = 0.2
EXIT_POLICY = "min-net"     # docs/EXIT-POLICY.md; "legacy" = the old 1.5R scalp exits (comparison only)
DAY = 86_400_000


# ------------------------------------------------------------------ helpers

def _ms_date(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).date()


def daily_series(pnls_by_ms, lo_ms, hi_ms):
    """Sum of values per UTC day for every day in [lo, hi) (missing day = 0)."""
    days = {}
    for t, v in pnls_by_ms:
        days[t // DAY] = days.get(t // DAY, 0.0) + v
    return [days.get(k, 0.0) for k in range(lo_ms // DAY, (hi_ms - 1) // DAY + 1)]


def series_stats(daily, notional):
    """Annualized Sharpe (365 d), max drawdown in USD and as a fraction of the notional."""
    if len(daily) < 2:
        return {"sharpe_annual": 0.0, "max_drawdown_usd": 0.0, "max_drawdown_frac": 0.0}
    m = st.fmean(daily)
    sd = st.pstdev(daily)
    eq = peak = dd = 0.0
    for x in daily:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {"sharpe_annual": (m / sd * math.sqrt(365)) if sd > 0 else 0.0, "max_drawdown_usd": dd,
            "max_drawdown_frac": dd / notional if notional else None}


def dsr_spa(candidate_daily, selected_daily, trials, seed=0):
    """Protocol statistics on daily PnL series: DSR of the selected series with
    ``trials`` configurations, Hansen SPA / White RC of all candidates vs flat."""
    from math_backtest.research.protocol_statistics import deflated_sharpe, sharpe, spa_test
    srs = [sharpe(s) for s in candidate_daily if len(s) > 1]
    var = st.pvariance(srs) if len(srs) > 1 and len(set(srs)) > 1 else None
    dsr = deflated_sharpe(selected_daily, max(1, trials), var)
    spa = spa_test(candidate_daily or [selected_daily], [0.0] * len(selected_daily), bootstrap=500, seed=seed)
    return {"dsr": dsr["deflated_sharpe_ratio"], "dsr_trials": trials, "psr_zero": dsr.get("psr_zero"),
            "spa_p": spa["spa_p_value"], "rc_p": spa["rc_p_value"]}


def regime_labeler(store, symbol, lo_ms, train_hi_ms):
    """Protocol regime labels (vol tercile x 32-bar trend sign) on 15m bars,
    tercile bounds fitted on [lo, train_hi] only. Returns label(t_ms) for the
    last 15m bar CLOSED at or before t."""
    from math_backtest.research import experiment_protocol as ep
    candles = list(store.iter_candles(symbol, "15m", start_ms=lo_ms))
    d = ep.SymbolData(symbol, candles, 900_000)
    d.vol = ep._rolling_std(d.r, 64)
    d.trend = ep._rolling_sum(d.r, 32)
    th = ep.regime_thresholds([d], train_hi_ms)
    closes = [t + 900_000 for t in d.t]

    def label(t_ms):
        i = bisect.bisect_right(closes, t_ms) - 1
        return ep.regime_label(d, i, th) if i >= 0 else "UNKNOWN"
    return label


def buy_and_hold(store, symbol, lo_ms, hi_ms, notional=100.0):
    c = [x for x in store.iter_candles(symbol, "1d", start_ms=lo_ms, end_ms=hi_ms - 1)]
    if len(c) < 2:
        return None
    daily = [notional * (b.close / a.close - 1.0) for a, b in zip(c, c[1:])]
    s = series_stats(daily, notional)
    return {"net_pnl_usd_per_100": notional * (c[-1].close / c[0].open - 1.0) - 2 * notional * FEE_TAKER, **s}


def windows(lo_ms, hi_ms, folds=4):
    """Development [lo, hold) split into folds+1 chunks (chunk 0 = first train), and the holdout."""
    span = hi_ms - lo_ms
    hold = lo_ms + int(span * (1 - HOLDOUT_FRACTION)) // DAY * DAY
    b = [lo_ms + (hold - lo_ms) * j // (folds + 1) // DAY * DAY for j in range(folds + 2)]
    b[-1] = hold
    return hold, [(b[k], b[k + 1]) for k in range(1, folds + 1)]


# ------------------------------------------------------------------ legacy grid

def _legacy_trade_net(t):
    """Re-price a legacy trade with the survey cost model: taker fee and
    3 bps (half spread + slippage) on entry and on SL/END exits; TP exits are
    resting at the target (maker fee, no slippage) as in the protocol."""
    qty = 100.0 / t["entry_price"]
    adv = (HALF_SPREAD_BPS + SLIPPAGE_BPS) / 1e4
    sgn = 1 if t["direction"] == "LONG" else -1
    entry = t["entry_price"] * (1 + sgn * adv)
    tp = t["exit_reason"] == "TP"
    exit_ = t["exit_price"] * (1 - sgn * adv) if not tp else t["exit_price"]
    fees = entry * qty * FEE_TAKER + exit_ * qty * (FEE_MAKER if tp else FEE_TAKER)
    return sgn * qty * (exit_ - entry) - fees


def run_legacy(args):
    source, cache, symbol, start, end = args
    from math_backtest.market_store import load_market_history
    from math_backtest.strategies.registry import default_registry
    from math_backtest.engine.executor import execute_strategy
    t0 = time.process_time()
    doc = H.history_document(cache, source, symbol, start, end, with_funding=False)
    store = load_market_history(doc)
    definition = [x for x in default_registry().discover() if x.id == "legacy_grid"][0]
    lo, hi = doc["start_ms"], doc["end_ms"] + 60_000
    res = execute_strategy(definition, store, symbol, start_ms=doc["start_ms"], end_ms=doc["end_ms"])
    hold, folds = windows(lo, hi)
    label = regime_labeler(store, symbol, lo, hold)
    variants = {}
    daily = {}
    for name, v in res.output["variants"].items():
        trades = v["trades"]
        rows = []
        for t in trades:
            rows.append((t["entry_time"], t["exit_time"], _legacy_trade_net(t), t["net_pnl"], t["direction"],
                         t["exit_reason"]))
        variants[name] = rows
        daily[name] = daily_series([(r[1], r[2]) for r in rows], lo, hi)
    # Walk-forward: before each fold pick the variant with the best Sharpe of
    # daily after-cost PnL on everything before the fold; evaluate it on the fold.
    nd = lambda ms: (ms - lo) // DAY
    oos_daily, picks = [], []
    for a, b in folds:
        best = max(variants, key=lambda n: (series_stats(daily[n][:nd(a)], 100)["sharpe_annual"], n))
        picks.append(best)
        oos_daily += daily[best][nd(a):nd(b)]
    dev_lo = folds[0][0]
    oos_trades = [r for (a, b), n in zip(folds, picks) for r in variants[n] if a <= r[0] < b]
    final = max(variants, key=lambda n: (series_stats(daily[n][:nd(hold)], 100)["sharpe_annual"], n))
    cand_dev = [daily[n][nd(dev_lo):nd(hold)] for n in variants]
    stats = dsr_spa(cand_dev, oos_daily, len(variants))

    def summary(rows, ser, lo_ms, hi_ms):
        nets = [r[2] for r in rows]
        conc = _max_concurrency(rows)
        exposure = sum(min(r[1] + 60_000, hi_ms) - max(r[0], lo_ms) for r in rows) / max(1, hi_ms - lo_ms)
        return {"trades": len(rows), "net_pnl_usd": math.fsum(nets),
                "net_pnl_native_fee_usd": math.fsum(r[3] for r in rows),
                "win_rate": (sum(1 for x in nets if x > 0) / len(nets)) if nets else None,
                "avg_trade_usd": (math.fsum(nets) / len(nets)) if nets else None,
                "avg_trade_bps": (math.fsum(nets) / len(nets) * 100) if nets else None,
                "turnover_usd": 200.0 * len(rows), "avg_open_positions": exposure,
                "max_open_positions": conc, **series_stats(ser, 100.0)}

    per_variant = {}
    for n, rows in variants.items():
        dev_rows = [r for r in rows if dev_lo <= r[0] < hold]
        per_variant[n] = summary(dev_rows, daily[n][nd(dev_lo):nd(hold)], dev_lo, hold)
        per_variant[n]["by_direction"] = {d: math.fsum(r[2] for r in dev_rows if r[4] == d) for d in ("LONG", "SHORT")}
        per_variant[n]["by_exit"] = {e: sum(1 for r in dev_rows if r[5] == e) for e in ("TP", "SL", "END_OF_DATA")}
    regimes = {}
    for r in oos_trades:
        g = regimes.setdefault(label(r[0]), {"trades": 0, "net_pnl_usd": 0.0})
        g["trades"] += 1
        g["net_pnl_usd"] += r[2]
    hold_rows = [r for r in variants[final] if r[0] >= hold]
    return {"stage": "legacy", "source": source, "symbol": symbol, "strategy": "legacy_grid", "timeframe": "1m",
            "window": [lo, hi], "holdout_start_ms": hold, "folds": folds, "picks": picks,
            "attempts": len(variants),
            "oos": summary(oos_trades, oos_daily, dev_lo, hold), "stats": stats, "regimes_oos": regimes,
            "variants_dev": per_variant, "final_variant": final,
            "holdout": summary(hold_rows, daily[final][nd(hold):], hold, hi),
            "buy_and_hold_dev": buy_and_hold(store, symbol, dev_lo, hold),
            "buy_and_hold_holdout": buy_and_hold(store, symbol, hold, hi),
            "cpu_seconds": time.process_time() - t0, **AUTH}


def _max_concurrency(rows):
    ev = sorted([(r[0], 1) for r in rows] + [(r[1] + 60_000, -1) for r in rows])
    cur = best = 0
    for _, d in ev:
        cur += d
        best = max(best, cur)
    return best


# ------------------------------------------------------------------ scalp generators

SCALP_GRID = {
    # generator -> list of (config name, kwargs); index 0 = system default
    "SCALP_SWEEP_RECLAIM": [("default", {})],
    "SCALP_BREAKOUT_RETEST_VOLUME": [("default", {}), ("tol30_vol150", {"retest_tolerance": .003,
                                                                       "min_volume_expansion": 1.5})],
    "SCALP_VOL_EXPANSION_CONTINUATION": [("default", {}), ("vol200_pct80", {"min_volume_expansion": 2.0,
                                                                          "min_percentile": .8})],
    "SCALP_POC_RECLAIM": [("default", {})],
}


def _bars(store, symbol, tf, lo, hi):
    return [{"t": c.open_time, "open": c.open, "high": c.high, "low": c.low, "close": c.close,
             "volume": c.volume, "turnover": c.turnover or 0.0}
            for c in store.iter_candles(symbol, tf, start_ms=lo, end_ms=hi - 1)]


def _smc_events(bars, step, chunk=2000, warm=200):
    """``smc.market_structure`` is quadratic in the bar count; run it on
    overlapping chunks (each chunk sees ``warm`` bars of history) and keep the
    events decided inside the chunk. Every event stays causal."""
    from math_backtest.research.smc import market_structure
    out = []
    for s in range(0, len(bars), chunk):
        part = bars[max(0, s - warm):s + chunk]
        first = bars[s]["t"]
        last = bars[min(len(bars), s + chunk) - 1]["t"]
        for e in market_structure(part, bar_ms=step):
            if first <= e.event_time <= last and e.kind in ("bullish_liquidity_sweep", "bearish_liquidity_sweep",
                                                            "bullish_bos", "bearish_bos"):
                out.append(e)
    return out


def _daily_profiles(bars, step):
    """Previous UTC day's proxy volume profile, known at that day's end."""
    from math_backtest.research.volume_profile import proxy_profile
    by_day = {}
    for b in bars:
        by_day.setdefault(b["t"] // DAY, []).append(b)
    out = []
    for d, rows in sorted(by_day.items()):
        try:
            out.append(proxy_profile(rows, known_at=(d + 1) * DAY))
        except ValueError:
            pass
    return out


def _bar_flow(store, symbol, tf, step, lo, hi):
    acc = {}
    for r in store.iter_public_trade_aggregates(symbol, "1m", start_ms=lo, end_ms=hi - 1):
        k = r["open_time"] // step * step
        acc[k] = acc.get(k, 0.0) + r["buy_volume"] - r["sell_volume"]
    return [{"t": k, "known_at": k + step, "delta": v} for k, v in sorted(acc.items())]


def _exit_kw(exit_policy):
    """Generator exit arguments: the min-net policy with the survey costs, or the old 1.5R rule."""
    from math_backtest.research.exit_policy import ExitCosts
    if exit_policy is None:
        return {"exit_policy": None}
    return {"exit_policy": exit_policy,
            "costs": ExitCosts(FEE_TAKER, FEE_TAKER, HALF_SPREAD_BPS + SLIPPAGE_BPS, HALF_SPREAD_BPS + SLIPPAGE_BPS)}


def _gen_entries(name, kw, bars, smc, vol, profiles, flow, step):
    from math_backtest.research import scalp_entries as se
    if name == "SCALP_SWEEP_RECLAIM":
        return se.sweep_reclaim_entries(bars, smc, vol, bar_ms=step, **kw)
    if name == "SCALP_BREAKOUT_RETEST_VOLUME":
        # the generator scans every bar per event; give it the bars after each event only
        out = []
        ts = [b["t"] for b in bars]
        for e in smc:
            if e.kind not in ("bullish_bos", "bearish_bos"):
                continue
            i = bisect.bisect_left(ts, e.event_time)
            out += se.breakout_retest_volume_entries(bars[i:i + 25], [e], _vol_slice(vol, e.event_time, step),
                                                     bar_ms=step, **kw)
        return tuple(out)
    if name == "SCALP_VOL_EXPANSION_CONTINUATION":
        return se.volatility_expansion_entries(bars, vol, bar_ms=step, **kw)
    if name == "SCALP_POC_RECLAIM":
        return _poc_reclaim_fast(se, bars, profiles, flow, vol, step, kw)
    raise KeyError(name)


def _vol_slice(vol, t, step):
    times = [v.event_time for v in vol]
    i = bisect.bisect_left(times, t - step)
    return vol[max(0, i - 1):i + 30]


def _poc_reclaim_fast(se, bars, profiles, flow, vol, step, kw):
    """``poc_reclaim_entries`` scans all profiles/flow/vol per bar (quadratic).
    Call it day by day with the inputs visible that day: same decisions."""
    out = []
    by_day = {}
    for i, b in enumerate(bars):
        by_day.setdefault(b["t"] // DAY, []).append(i)
    pk = [p.known_at for p in profiles]
    fk = [f["known_at"] for f in flow]
    vk = [v.known_at for v in vol]
    for d, idx in sorted(by_day.items()):
        lo_i = max(0, idx[0] - 1)
        rows = bars[lo_i:idx[-1] + 1]
        t_hi = (d + 1) * DAY + step
        p = profiles[max(0, bisect.bisect_right(pk, d * DAY) - 1):bisect.bisect_right(pk, t_hi)]
        f = flow[max(0, bisect.bisect_left(fk, d * DAY) - 2):bisect.bisect_right(fk, t_hi)]
        v = vol[max(0, bisect.bisect_left(vk, d * DAY) - 2):bisect.bisect_right(vk, t_hi)]
        for e in se.poc_reclaim_entries(rows, p, f, v, bar_ms=step, **kw):
            if e.decision_time >= bars[idx[0]]["t"] + step:   # first bar of the day handled by the previous day
                out.append(e)
    return tuple(out)


def _random_control(entries, bars, step, vol, seed, exit_kw=None):
    """Random entries at matched frequency: same count, uniformly random bar
    closes and sides, SL/TP built the same way as the generators' (the exit
    policy, or ``scalp_entries._risk`` for the old rule)."""
    from math_backtest.research import scalp_entries as se
    from math_backtest.research.execution import Signal
    rng = random.Random(seed)
    vmap = {v.event_time: v for v in vol}
    picks = sorted(rng.sample(range(len(bars) - 1), min(len(entries), len(bars) - 1)))
    out = []
    ekw = exit_kw if exit_kw is not None else {"exit_policy": None}
    for i in picks:
        b = bars[i]
        side = rng.choice(("long", "short"))
        v = vmap.get(b["t"])
        dec = b["t"] + step
        x = se._exit("RANDOM", side, b["close"], v.atr_pct if v else .002, rows=bars, i=i, bar_ms=step,
                     exit_policy=ekw.get("exit_policy"), costs=ekw.get("costs", se.DEFAULT_SCALP_COSTS), skips=None,
                     decision=dec, stop_level=b["low"] if side == "long" else b["high"])
        if x is None:
            continue
        sl, tp, _ = x
        out.append(se.ScalpEntry("RANDOM", dec, side, b["close"], Signal(dec, side, "market", None, sl, tp), {}))
    return tuple(out)


def run_scalp(args):
    source, cache, symbol, start, end, tf = args
    from math_backtest.market_store import load_market_history, TIMEFRAME_MS
    from math_backtest.research.execution import ExecutionPolicy
    from math_backtest.research.pattern_evaluation import evaluate_entry_signals
    from math_backtest.research.volatility import VolatilityObservatory
    t0 = time.process_time()
    step = TIMEFRAME_MS[tf]
    doc = H.history_document(cache, source, symbol, start, end, with_funding=False)
    store = load_market_history(doc)
    lo, hi = doc["start_ms"], doc["end_ms"] + 60_000
    hold, folds = windows(lo, hi)
    label = regime_labeler(store, symbol, lo, hold)
    bars = _bars(store, symbol, tf, lo, hi)
    vol = VolatilityObservatory(window=20, percentile_lookback=252).snapshots(bars, bar_ms=step)
    smc = _smc_events(bars, step)
    profiles = _daily_profiles(bars, step)
    flow = _bar_flow(store, symbol, tf, step, lo, hi)
    from math_backtest.research.exit_policy import DEFAULT_EXIT_POLICY
    exit_policy = None if EXIT_POLICY == "legacy" else DEFAULT_EXIT_POLICY
    ekw = _exit_kw(exit_policy)
    policy = ExecutionPolicy(step, fee_rate=FEE_TAKER, slippage_bps=HALF_SPREAD_BPS + SLIPPAGE_BPS,
                             exit_policy=exit_policy)
    dev_bars = [b for b in bars if b["t"] < hold]
    hold_bars = [b for b in bars if b["t"] >= hold]
    out = []
    for name, grid in SCALP_GRID.items():
        cands, rows = [], []
        for cname, kw in grid:
            entries = _gen_entries(name, {**kw, **ekw}, bars, smc, vol, profiles, flow, step)
            dev_e = [e for e in entries if e.decision_time < hold]
            hold_e = [e for e in entries if e.decision_time >= hold]
            ev = evaluate_entry_signals(name, dev_e, dev_bars, policy=policy, folds=5, min_samples=30)
            trades = _trades(dev_e, dev_bars, policy, name)
            ctrl = _trades(_random_control(dev_e, dev_bars, step, vol, seed=7, exit_kw=ekw), dev_bars, policy,
                           "RANDOM")
            hold_tr = _trades(hold_e, hold_bars, policy, name)
            d_daily = daily_series([(t.exit_time, t.net_pnl) for t in trades], lo, hold)
            cands.append(d_daily)
            regimes = {}
            for t in trades:
                g = regimes.setdefault(label(t.entry_time), {"trades": 0, "net_pnl_usd": 0.0})
                g["trades"] += 1
                g["net_pnl_usd"] += t.net_pnl
            rows.append({"config": cname, "params": kw, "signals_total": len(entries),
                         "signals_per_day": len(entries) / max(1, (hi - lo) / DAY),
                         "signal_bar_fraction": len(entries) / max(1, len(bars)),
                         "verdict": ev.verdict.status, "verdict_reasons": list(ev.verdict.reasons),
                         "bootstrap_lower_usd": ev.bootstrap_lower, "dev": _tsum(trades, d_daily, lo, hold, step),
                         "random_control_dev": _tsum(ctrl, None, lo, hold, step), "regimes_dev": regimes,
                         "holdout": _tsum(hold_tr, daily_series([(t.exit_time, t.net_pnl) for t in hold_tr], hold, hi),
                                          hold, hi, step)})
        stats = dsr_spa(cands, cands[0], len(grid))
        out.append({"stage": "scalp", "source": source, "symbol": symbol, "strategy": name, "timeframe": tf,
                    "window": [lo, hi], "holdout_start_ms": hold, "attempts": len(grid), "configs": rows,
                    "stats_default": stats, **AUTH})
    for r in out:
        r["buy_and_hold_dev"] = buy_and_hold(store, symbol, lo, hold)
        r["cpu_seconds"] = time.process_time() - t0
    return out


def _trades(entries, bars, policy, pattern):
    """Same rule as ``pattern_evaluation``: one position at a time, market entry next open."""
    from math_backtest.research.execution import simulate_trade
    ts = [b["t"] for b in bars]
    out, busy = [], None
    for e in sorted(entries, key=lambda x: x.decision_time):
        if busy is not None and e.decision_time <= busy:
            continue
        fut = bars[bisect.bisect_left(ts, e.decision_time):]
        if not fut:
            continue
        try:
            t = simulate_trade(e.signal, fut, policy, {"pattern": pattern})
        except ValueError:
            continue
        out.append(t)
        busy = t.exit_time
    return out


def _tsum(trades, daily, lo, hi, step):
    nets = [t.net_pnl for t in trades]
    held = sum(t.exit_time + step - t.entry_time for t in trades)
    s = {"trades": len(trades), "net_pnl_usd": math.fsum(nets),
         "win_rate": (sum(1 for x in nets if x > 0) / len(nets)) if nets else None,
         "avg_trade_bps": (math.fsum(nets) / len(nets) * 100) if nets else None,
         "fees_usd": math.fsum(t.fees for t in trades), "exposure": held / max(1, hi - lo),
         "turnover_usd": 200.0 * len(trades),
         "exit_reasons": {k: sum(1 for t in trades if t.exit_reason == k) for k in {t.exit_reason for t in trades}}}
    from math_backtest.research.exit_policy import exit_summary
    ex = exit_summary(trades)
    s.update(exit_shares=ex["shares"], tp_min_net_pct=ex["tp_min_net_pct"], tp_invariant_ok=ex["tp_invariant_ok"])
    if daily is not None:
        s.update(series_stats(daily, 100.0))
    return s


# ------------------------------------------------------------------ protocol specs

SERIES_METHODS = ["momentum", "volatility", "lag1", "cycle", "turn", "tortuosity", "quadratic_surface_z",
                  "surface_cycle", "trend_shape", "curvature_cycle", "volatility_lag"]
NODE_FAMILIES = {"time_series": ["time_series"], "volatility": ["volatility"], "regimes": ["regime"],
                 "spectral": ["spectral"], "geometry": ["geometry", "dynamics", "algebraic_geometry"],
                 "microstructure": ["microstructure"]}
BAR_SOURCES = ["PriceSeries", "ReturnSeries", "OHLCSeries", "VolumeSeries"]


def orchestrator_specs(symbol, tf):
    """Every depth-1 chain each research-orchestrator node can propose, as the
    node's own ``spec_template`` builds it (linear forecast, hold 1 bar,
    min-edge search 0/2/5 bps)."""
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "grid"))
    from market_compute_api import research_method_chains
    from grid.research_orchestrator import spec_template
    plan = {"timeframes": [tf], "symbols": [symbol], "peer_symbol": None, "cost_model": COST_MODEL}
    out = []
    for node, fams in NODE_FAMILIES.items():
        src = BAR_SOURCES + (["TradeTape"] if node == "microstructure" else [])
        res = research_method_chains({"schema": "math.methods.chains.v1", "sources": src, "max_depth": 1,
                                      "budget": 500, "families": fams})
        for names in res["chains"]:
            chain = [{"method": m, "params": {}} for m in names]
            raw = spec_template("survey", node, chain, plan, name=f"orc.{node}.{names[0]}"[:64].lower())
            out.append((f"orchestrator:{node}:{names[0]}", raw))
    return out


def series_specs(symbol, tf):
    from math_backtest.research.strategy_spec import from_series_composition
    return [(f"series:{m}", from_series_composition({"pattern": m, "parameters": {"method": m, "timeframe": tf,
                                                                                   "window": 32}},
                                                     symbols=[symbol], cost_model=COST_MODEL).document())
            for m in SERIES_METHODS]


def micro_agent_events(store, symbol, tf, step, lo, hi):
    """Grid micro agents on bar data: DeltaAgent (delta/volume) and VolumeAgent
    per bar, MicrostructureConsensus (max_age = one bar). An event is emitted
    at the bar close when the consensus is a candidate; token by direction."""
    from grid.micro_agents import DeltaAgent, VolumeAgent, MicrostructureConsensus
    da, va = DeltaAgent(), VolumeAgent()
    cons = MicrostructureConsensus(max_age_ms=step, min_agents=2)
    acc = {}
    for r in store.iter_public_trade_aggregates(symbol, "1m", start_ms=lo, end_ms=hi - 1):
        k = r["open_time"] // step * step
        a = acc.setdefault(k, [0.0, 0.0])
        a[0] += r["buy_volume"]
        a[1] += r["sell_volume"]
    events = []
    for k in sorted(acc):
        buy, sell = acc[k]
        t = k + step
        tokens = []
        ds = da.update(symbol, t, buy - sell, buy + sell)
        vs = va.update(symbol, t, buy + sell, buy - sell)
        cons.update(ds)
        c = cons.update(vs)
        for sig, name in ((ds, "DELTA"), (vs, "VOLUME")):
            if sig.state == "EXCITED" and sig.direction:
                tokens.append(f"{name}_{'UP' if sig.direction > 0 else 'DOWN'}")
        if c["candidate"] and c["direction"]:
            tokens.append("MICRO_UP" if c["direction"] > 0 else "MICRO_DOWN")
        if tokens:
            events.append({"t": t, "tokens": tokens})
    return events


def event_spec(name, tf, symbol, token, side, holding):
    from math_backtest.research.strategy_spec import normalize_spec
    raw = {"name": name, "source": {"kind": "combinatorial-v1", "ref": token},
           "data": {"timeframe": tf, "symbols": [symbol], "requires": {"funding": True}}, "features": [],
           "entry": {"mode": "event_tokens", "side": side, "tokens": [token]},
           "exit": {"max_holding_bars": holding}, "horizon_bars": holding, "cost_model": COST_MODEL,
           "search": [{"path": "exit.max_holding_bars", "values": [1, 4, 16]}]}
    return normalize_spec(raw).document()


def run_protocol_job(args):
    source, cache, symbol, start, end, tf, which, ablations = args
    from math_backtest.market_store import load_market_history, TIMEFRAME_MS
    from math_backtest.research import experiment_protocol as ep
    t0 = time.process_time()
    step = TIMEFRAME_MS[tf]
    doc = H.history_document(cache, source, symbol, start, end)
    # Speed only: every request of this job carries the same history document;
    # build its (read-only) store once instead of once per request.
    _stores = {}
    _load = load_market_history

    def cached_load(h, *a, **k):
        if a or k:
            return _load(h, *a, **k)
        if id(h) not in _stores:
            _stores[id(h)] = _load(h)
        return _stores[id(h)]
    ep.load_market_history = cached_load
    hi = doc["end_ms"] + 60_000
    end_ms = hi - step
    specs = []
    events = {}
    micro_counts = None
    if which == "series":
        specs = series_specs(symbol, tf)
    elif which == "orchestrator":
        specs = orchestrator_specs(symbol, tf)
    elif which == "micro":
        store = load_market_history(doc)
        ev = micro_agent_events(store, symbol, tf, step, doc["start_ms"], hi)
        rng = random.Random(11)
        n_bars = (hi - doc["start_ms"]) // step
        count = lambda tok: sum(1 for e in ev if tok in e["tokens"])
        # random control matched to the VolumeAgent event frequency (per direction)
        rnd = [{"t": doc["start_ms"] + (i + 1) * step, "tokens": [tok]}
               for tok, n in (("RANDOM_UP", count("VOLUME_UP")), ("RANDOM_DOWN", count("VOLUME_DOWN")))
               for i in rng.sample(range(n_bars), min(n, n_bars))]
        merged = {}
        for e in ev + rnd:
            merged.setdefault(e["t"], set()).update(e["tokens"])
        events = {symbol: [{"t": t, "tokens": sorted(v)} for t, v in sorted(merged.items())]}
        for tok, side in (("MICRO_UP", "long"), ("MICRO_DOWN", "short"), ("VOLUME_UP", "long"),
                          ("VOLUME_DOWN", "short"), ("DELTA_UP", "long"), ("DELTA_DOWN", "short"),
                          ("RANDOM_UP", "long"), ("RANDOM_DOWN", "short")):
            nm = f"micro.{tok.lower()}.{side}"
            specs.append((f"micro:{tok}:{side}" if not tok.startswith("RANDOM") else f"control:{tok}:{side}",
                          event_spec(nm, tf, symbol, tok, side, 1)))
        micro_counts = {tok: count(tok) for tok in ("MICRO_UP", "MICRO_DOWN", "VOLUME_UP", "VOLUME_DOWN",
                                                     "DELTA_UP", "DELTA_DOWN")}
    out = []
    for label, spec in specs:
        req = {"schema": ep.REQUEST_SCHEMA, "spec": spec, "histories": [doc], "start_ms": doc["start_ms"],
               "end_ms": end_ms, "events": events,
               "protocol": {"folds": 4, "holdout_fraction": HOLDOUT_FRACTION, "ablations": ablations,
                            "bootstrap": 300}}
        row = {"stage": "protocol", "family": which, "source": source, "symbol": symbol, "strategy": label,
               "timeframe": tf, **AUTH}
        try:
            # One call with reveal_holdout=True: development folds stop at the
            # holdout boundary exactly as in a sealed run (features are causal,
            # fold bounds and fits use only [start, holdout_start)), and the
            # protocol evaluates the frozen final model on the holdout once.
            # Nothing here is re-tuned after seeing it.
            r = ep.run_protocol(dict(req, reveal_holdout=True))
        except Exception as exc:  # recorded as a failed attempt, never dropped
            row.update(status="FAILED", error=f"{type(exc).__name__}: {exc}"[:300])
            out.append(row)
            continue
        holdout = r["holdout"]
        trades = r.get("trades_sample") or []
        row.update(status="OK", verdict=r["dev_verdict"], final_verdict=r["verdict"], reasons=r["reasons"], oos=r["oos"],
                   dsr=r["dsr"]["deflated_sharpe_ratio"], dsr_trials=r["dsr"]["trials"], spa_p=r["spa"]["spa_p_value"],
                   rc_p=r["spa"]["rc_p_value"], baselines=r["baselines"], ablations=r["ablations"],
                   regimes=r["regimes"], attempts=r["attempts"], execution_assumptions=r["execution_assumptions"],
                   final_params=(r.get("final_model") or {}).get("params"),
                   holdout={k: holdout.get(k) for k in ("metrics", "passed", "reasons", "start_ms")},
                   spec_sha256=r["spec_sha256"], window=r["window"],
                   exposure=_exposure(r, step), compute=r["compute"], trade_sample_stats=_sample_stats(r))
        out.append(row)
    for r in out:
        r["cpu_seconds_job"] = time.process_time() - t0
        if which == "micro":
            r["event_counts"] = micro_counts
    return out


def _sample_stats(r):
    """Per-trade after-cost return in bps of notional over the reported trade
    sample (the protocol returns the first 200 OOS trades)."""
    xs = [t for t in r.get("trades_sample") or [] if t.get("notional")]
    if not xs:
        return None
    bps = [t["net_pnl"] / t["notional"] * 1e4 for t in xs]
    gross = [t["gross_pnl"] / t["notional"] * 1e4 for t in xs]
    return {"n": len(xs), "avg_net_bps": st.fmean(bps), "avg_gross_bps": st.fmean(gross),
            "mean_notional": st.fmean(t["notional"] for t in xs),
            "by_side": {s: sum(1 for t in xs if t["side"] == s) for s in ("long", "short")}}


def _exposure(r, step):
    """Approximate time in market over the OOS bars: trade count x mean holding
    time of the reported trade sample (the protocol returns at most 200 trades)."""
    trades = r.get("oos", {}).get("trades") or 0
    bars = r.get("oos", {}).get("bars") or 0
    sample = [t for t in r.get("trades_sample") or [] if t.get("exit_t") is not None]
    if not bars or not sample:
        return 0.0 if bars else None
    hold = st.fmean(t["exit_t"] - t["entry_t"] for t in sample)
    return min(1.0, trades * hold / (bars * step))


# ------------------------------------------------------------------ main

def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--cache", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--sources", default="bybit,binance")
    p.add_argument("--stages", default="legacy,scalp,protocol")
    p.add_argument("--symbols", default=",".join(SYMBOLS))
    p.add_argument("--binance-start", default="2025-11-01")
    p.add_argument("--binance-end", default="2026-11-30")
    p.add_argument("--bybit-start", default="2025-11-01")
    p.add_argument("--bybit-end", default="2026-11-30")
    p.add_argument("--protocol-timeframes", default="15m,1h")
    p.add_argument("--scalp-timeframes", default="5m,15m")
    p.add_argument("--protocol-families", default="series,orchestrator,micro")
    p.add_argument("--procs", type=int, default=2)
    p.add_argument("--resume", default=None, help="result file of an interrupted run with the same windows")
    p.add_argument("--exit-policy", default="min-net", choices=("min-net", "legacy"),
                   help="scalp exits: TP >= 1%% net (default) or the old 1.5R rule, for comparison")
    a = p.parse_args(argv)
    global EXIT_POLICY
    EXIT_POLICY = a.exit_policy     # set before the worker pool forks
    symbols = a.symbols.split(",")
    windows_ = {}
    for src in a.sources.split(","):
        if src == "bybit":
            w = H.longest_bybit_window(a.cache, symbols, dt.date.fromisoformat(a.bybit_start),
                                       dt.date.fromisoformat(a.bybit_end))
            if w is None:
                print("no common Bybit window", file=sys.stderr)
                continue
            windows_[src] = w
        else:
            windows_[src] = (dt.date.fromisoformat(a.binance_start), dt.date.fromisoformat(a.binance_end))
    jobs = []
    for src, (s, e) in windows_.items():
        for sym in symbols:
            if "legacy" in a.stages:
                jobs.append((run_legacy, (src, a.cache, sym, s, e)))
            if "scalp" in a.stages:
                for tf in a.scalp_timeframes.split(","):
                    jobs.append((run_scalp, (src, a.cache, sym, s, e, tf)))
            if "protocol" in a.stages:
                for tf in a.protocol_timeframes.split(","):
                    for fam in a.protocol_families.split(","):
                        jobs.append((run_protocol_job, (src, a.cache, sym, s, e, tf, fam, False)))
    results = []
    if a.resume and os.path.exists(a.resume):
        # Reuse finished jobs of an interrupted run (same code, same windows).
        prev = json.load(open(a.resume))
        done = {}
        for r in prev["results"]:
            key = _job_key_of_row(r)
            if key is not None:
                done.setdefault(key, []).append(r)
        kept = []
        for fn, args in jobs:
            key = _job_key(fn, args)
            rows = done.get(key)
            if rows and (fn is not run_protocol_job or len(rows) >= _expected_rows(args)):
                results += rows
            else:
                kept.append((fn, args))
        print(f"resume: {len(jobs) - len(kept)} jobs reused, {len(kept)} to run", flush=True)
        jobs = kept
    started = time.time()
    with Pool(a.procs) as pool:
        for res in pool.imap_unordered(_call, jobs):
            results += res if isinstance(res, list) else [res]
            print(f"[{time.time() - started:7.0f}s] {len(results)} rows", flush=True)
            _dump(a.out, windows_, results)
    _dump(a.out, windows_, results)


def _job_key(fn, args):
    if fn is run_legacy:
        return ("legacy", args[0], args[2], "1m", None)
    if fn is run_scalp:
        return ("scalp", args[0], args[2], args[5], None)
    return ("protocol", args[0], args[2], args[5], args[6])


def _job_key_of_row(r):
    if r.get("status") == "FAILED" and r.get("stage") != "protocol":
        return None
    if r.get("stage") == "legacy":
        return ("legacy", r["source"], r["symbol"], "1m", None)
    if r.get("stage") == "scalp":
        return ("scalp", r["source"], r["symbol"], r["timeframe"], None)
    if r.get("stage") == "protocol":
        return ("protocol", r["source"], r["symbol"], r["timeframe"], r["family"])
    return None


def _expected_rows(args):
    fam = args[6]
    return {"series": len(SERIES_METHODS), "micro": 8}.get(fam, 27)


def _call(job):
    fn, args = job
    try:
        return fn(args)
    except Exception as exc:
        import traceback
        return {"stage": fn.__name__, "args": [str(x) for x in args], "status": "FAILED",
                "error": traceback.format_exc()[-1500:], **AUTH}


def _dump(path, windows_, results):
    doc = {"schema": "math.strategy-survey.v1", **AUTH,
           "cost_model": COST_MODEL, "holdout_fraction": HOLDOUT_FRACTION,
           "windows": {k: [str(v[0]), str(v[1])] for k, v in windows_.items()}, "results": results}
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f, default=str)
    os.replace(tmp, path)


if __name__ == "__main__":
    main()
