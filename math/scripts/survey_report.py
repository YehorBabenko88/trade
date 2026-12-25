"""Markdown tables and a compact JSON from ``run_strategy_survey`` result files.

  python math/scripts/survey_report.py OUT.json RESULT.json [RESULT.json ...] > tables.md
"""
from __future__ import annotations

import json
import math
import statistics as st
import sys


def rows_of(paths):
    out, windows = [], {}
    for p in paths:
        # "label=path" renames the source, e.g. binance_overlap=run.json for a re-run on another window.
        label, _, path = p.rpartition("=") if "=" in p else ("", "", p)
        d = json.load(open(path))
        for src, w in (d.get("windows") or {}).items():
            windows[label or src] = w
        for r in d["results"]:
            if label:
                r = dict(r, source=label)
            out.append(r)
    return out, windows


def flat(results):
    """One normalized row per strategy x symbol x timeframe x source (OOS = walk-forward test folds)."""
    out = []
    for r in results:
        if r.get("status") == "FAILED" and r.get("stage") not in ("protocol",):
            out.append({"source": "?", "family": r.get("stage"), "strategy": r.get("stage"), "symbol": "?",
                        "tf": "?", "failed": r.get("error", "")[-200:]})
            continue
        st_ = r.get("stage")
        if st_ == "legacy":
            o = r["oos"]
            out.append({"source": r["source"], "family": "legacy_grid", "strategy": "legacy_grid(wf-select)",
                        "symbol": r["symbol"], "tf": "1m", "trades": o["trades"], "net": o["net_pnl_usd"],
                        "unit": "USD/$100 pos", "sharpe": o["sharpe_annual"], "mdd": o["max_drawdown_usd"],
                        "win": o["win_rate"], "avg_bps": o["avg_trade_bps"], "exposure": o["avg_open_positions"],
                        "turnover": o["turnover_usd"], "dsr": r["stats"]["dsr"], "spa_p": r["stats"]["spa_p"],
                        "trials": r["attempts"], "verdict": _native_verdict(o, r["stats"]),
                        "hold_net": r["holdout"]["net_pnl_usd"], "hold_trades": r["holdout"]["trades"],
                        "regimes": r["regimes_oos"], "bh": (r.get("buy_and_hold_dev") or {}).get("net_pnl_usd_per_100")})
        elif st_ == "scalp":
            c = r["configs"][0]
            o = c["dev"]
            rc = c["random_control_dev"]
            out.append({"source": r["source"], "family": "scalp", "strategy": r["strategy"], "symbol": r["symbol"],
                        "tf": r["timeframe"], "trades": o["trades"], "net": o["net_pnl_usd"], "unit": "USD/$100 pos",
                        "sharpe": o.get("sharpe_annual"), "mdd": o.get("max_drawdown_usd"), "win": o["win_rate"],
                        "avg_bps": o["avg_trade_bps"], "exposure": o["exposure"], "turnover": o["turnover_usd"],
                        "dsr": r["stats_default"]["dsr"], "spa_p": r["stats_default"]["spa_p"],
                        "trials": r["attempts"], "verdict": c["verdict"], "hold_net": c["holdout"]["net_pnl_usd"],
                        "hold_trades": c["holdout"]["trades"], "regimes": c["regimes_dev"],
                        "random_avg_bps": rc["avg_trade_bps"], "random_net": rc["net_pnl_usd"],
                        "signals_per_day": c["signals_per_day"], "signal_bar_fraction": c["signal_bar_fraction"],
                        "alt": [{"config": x["config"], "trades": x["dev"]["trades"], "net": x["dev"]["net_pnl_usd"],
                                 "avg_bps": x["dev"]["avg_trade_bps"]} for x in r["configs"][1:]]})
        elif st_ == "protocol":
            if r.get("status") != "OK":
                out.append({"source": r["source"], "family": r["family"], "strategy": r["strategy"],
                            "symbol": r["symbol"], "tf": r["timeframe"], "failed": r.get("error")})
                continue
            o = r["oos"]
            ho = (r.get("holdout") or {}).get("metrics") or {}
            bl = r.get("baselines") or {}
            fam = "control" if r["strategy"].startswith("control:") else r["family"]
            out.append({"source": r["source"], "family": fam, "strategy": r["strategy"], "symbol": r["symbol"],
                        "tf": r["timeframe"], "trades": o["trades"], "net": o["net_pnl"], "unit": "USD/10k capital",
                        "ret": o["total_return"], "sharpe": o["sharpe_annual"], "mdd": o["max_drawdown"],
                        "win": o["hit_rate"], "avg_bps": (r.get("trade_sample_stats") or {}).get("avg_net_bps"),
                        "avg_gross_bps": (r.get("trade_sample_stats") or {}).get("avg_gross_bps"),
                        "exposure": r.get("exposure"), "turnover": None, "dsr": r["dsr"], "spa_p": r["spa_p"],
                        "trials": r["dsr_trials"], "verdict": r["verdict"], "reasons": r["reasons"],
                        "hold_net": ho.get("net_pnl"), "hold_trades": ho.get("trades"), "hold_sharpe": ho.get("sharpe_annual"),
                        "regimes": {k: {"trades": v["trades"], "net_pnl_usd": v["net_pnl"]} for k, v in r["regimes"].items()},
                        "bh_sharpe": (bl.get("buy_and_hold_vol") or {}).get("sharpe_annual"),
                        "trend_sharpe": (bl.get("trend_ma_vol") or {}).get("sharpe_annual"),
                        "fees": o["fees"], "spread": o["spread_cost"], "slip": o["slippage_cost"], "funding": o["funding"],
                        "gross": o["gross_pnl"], "event_counts": r.get("event_counts"),
                        "funding_data": (r.get("execution_assumptions") or {}).get("funding_from_data"),
                        "funding_assumed": (r.get("execution_assumptions") or {}).get("funding_assumed")})
    return out


def _native_verdict(o, s):
    if o["trades"] < 30:
        return "INSUFFICIENT_DATA"
    bad = o["net_pnl_usd"] <= 0 or o["sharpe_annual"] <= 0 or s["dsr"] < 0.95 or s["spa_p"] > 0.05
    return "REJECTED" if bad else "OOS_RESEARCH_CANDIDATE"


def f(x, nd=2):
    if x is None:
        return "–"
    if isinstance(x, float):
        if math.isnan(x):
            return "nan"
        return f"{x:,.{nd}f}".replace(",", " ")
    return str(x)


def aggregate(rows):
    """Per (source, strategy, tf) over symbols."""
    g = {}
    for r in rows:
        if r.get("failed"):
            continue
        g.setdefault((r["source"], r["family"], r["strategy"], r["tf"]), []).append(r)
    out = []
    for (src, fam, strat, tf), xs in g.items():
        sh = [x["sharpe"] for x in xs if x.get("sharpe") is not None]
        bps = [x["avg_bps"] for x in xs if x.get("avg_bps") is not None]
        out.append({"source": src, "family": fam, "strategy": strat, "tf": tf, "symbols": len(xs),
                    "trades": sum(x["trades"] for x in xs), "net": math.fsum(x["net"] for x in xs),
                    "unit": xs[0]["unit"], "mean_sharpe": st.fmean(sh) if sh else None,
                    "median_avg_bps": st.median(bps) if bps else None,
                    "pos_symbols": sum(1 for x in xs if x["net"] > 0),
                    "candidates": sum(1 for x in xs if x["verdict"] == "OOS_RESEARCH_CANDIDATE"),
                    "hold_net": math.fsum(x["hold_net"] or 0.0 for x in xs),
                    "hold_pos": sum(1 for x in xs if (x["hold_net"] or 0) > 0),
                    "mean_dsr": st.fmean([x["dsr"] for x in xs]), "min_spa_p": min(x["spa_p"] for x in xs),
                    "win": st.fmean([x["win"] for x in xs if x.get("win") is not None] or [0.0]),
                    "mdd_max": max((x["mdd"] or 0.0) for x in xs),
                    "exposure": st.fmean([x["exposure"] for x in xs if x.get("exposure") is not None] or [0.0])})
    return sorted(out, key=lambda r: (r["source"], -(r["mean_sharpe"] if r["mean_sharpe"] is not None else -99)))


MIN_TRADES = 30


def md_aggregate(aggs, source):
    xs = [a for a in aggs if a["source"] == source and a["trades"] >= MIN_TRADES]
    lines = ["| # | Стратегия | ТФ | Символы (+) | Сделок | PnL после издержек | Ед. | Ср. Sharpe | Медиана ср. сделки, б.п. | Win | Max DD (худш.) | Экспозиция | Ср. DSR | min SPA p | Кандидатов | Holdout PnL (+) |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, a in enumerate(xs, 1):
        lines.append(f"| {i} | {a['strategy']} | {a['tf']} | {a['symbols']} ({a['pos_symbols']}) | {a['trades']} | "
                     f"{f(a['net'], 0)} | {a['unit']} | {f(a['mean_sharpe'])} | {f(a['median_avg_bps'], 1)} | "
                     f"{f(a['win'] * 100, 0)}% | {f(a['mdd_max'], 3 if a['unit'].startswith('USD/10k') else 0)} | "
                     f"{f(a['exposure'], 2)} | {f(a['mean_dsr'], 3)} | {f(a['min_spa_p'], 3)} | {a['candidates']} | "
                     f"{f(a['hold_net'], 0)} ({a['hold_pos']}) |")
    return "\n".join(lines)


def regimes(rows, source):
    g = {}
    for r in rows:
        if r.get("failed") or r["source"] != source:
            continue
        fam = r["family"]
        for lab, v in (r.get("regimes") or {}).items():
            x = g.setdefault((fam, lab), [0, 0.0, r["unit"]])
            x[0] += v["trades"]
            x[1] += v["net_pnl_usd"]
    return g


def _round(x):
    """Four significant digits keep the committed summary small and readable."""
    if isinstance(x, float):
        return float(f"{x:.4g}")
    if isinstance(x, list):
        return [_round(v) for v in x]
    if isinstance(x, dict):
        return {k: _round(v) for k, v in x.items()}
    return x


def main():
    out_path, paths = sys.argv[1], sys.argv[2:]
    results, windows = rows_of(paths)
    rows = flat(results)
    aggs = aggregate(rows)
    keep = ("source", "family", "strategy", "symbol", "tf", "trades", "net", "unit", "sharpe", "mdd", "win",
            "avg_bps", "avg_gross_bps", "exposure", "dsr", "spa_p", "trials", "verdict", "hold_net", "hold_trades")
    summary = {"schema": "math.strategy-survey.summary.v1", "trading_authorized": False,
               "execution_authority": False, "windows": windows,
               "aggregates": _round(aggs), "row_columns": list(keep),
               "rows": _round([[r.get(k) for k in keep] for r in rows])}
    with open(out_path, "w") as fh:
        json.dump(summary, fh, separators=(",", ":"), default=str)
        fh.write("\n")
    for src in sorted({a["source"] for a in aggs}):
        print(f"\n### {src}\n")
        print(md_aggregate(aggs, src))
        few = [a for a in aggs if a["source"] == src and a["trades"] < MIN_TRADES]
        print(f"\nМеньше {MIN_TRADES} OOS-сделок на всех символах вместе (не ранжируются): " +
              ", ".join(f"{a['strategy']} {a['tf']} ({a['trades']}, {f(a['net'], 0)})" for a in few))
        print(f"\n#### Режимы ({src})\n")
        print("| Семейство | Режим | Сделок | PnL | PnL на сделку |")
        print("|---|---|---|---|---|")
        for (fam, lab), (n, pnl, unit) in sorted(regimes(rows, src).items()):
            print(f"| {fam} | {lab} | {n} | {f(pnl, 0)} {unit} | {f(pnl / n if n else None, 3)} |")
    att = {}
    for r in results:
        src = r.get("source", "?")
        a = att.setdefault(src, {"configurations": 0, "fold_search_runs": 0, "specs": 0, "random_controls": 0})
        if r.get("stage") == "legacy":
            a["configurations"] += r["attempts"]
            a["fold_search_runs"] += r["attempts"] * (len(r["folds"]) + 1)
        elif r.get("stage") == "scalp":
            a["configurations"] += r["attempts"]
            a["random_controls"] += r["attempts"]
        elif r.get("stage") == "protocol" and r.get("status") == "OK":
            a["specs"] += 1
            a["configurations"] += r["attempts"]["configurations"]
            a["fold_search_runs"] += r["attempts"]["this_run"]
            if r["strategy"].startswith("control:"):
                a["random_controls"] += 1
    print("\n### Попытки\n")
    for src, a in sorted(att.items()):
        print(f"- {src}: {a}")
    fails = [r for r in rows if r.get("failed")]
    if fails:
        print("\n### Сбои\n")
        for r in fails:
            print(f"- {r['source']} {r['strategy']} {r['symbol']} {r['tf']}: {r['failed']}")


if __name__ == "__main__":
    main()
