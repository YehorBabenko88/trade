"""Shared fixtures for math.backtest.v1 compute-job tests (not a test module).

``install_fake_math(dir)`` writes a tiny FAKE ``math_backtest`` package whose
``run-job`` command follows the r73 CLI contract (argv, files, exit codes,
result shape). It does no real computation; ``strategy.id`` selects the
behaviour: ``ok`` (exit 0, COMPLETED), ``refuse`` (exit 2, FAILED), ``crash``
(exit 3, no result), ``sleep`` (never finishes), ``slow`` (ok after
0.6 s), ``authority`` (claims
execution authority), ``badsha`` (wrong request_sha256).
"""
import json
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal

FAKE_MAIN = r'''
import argparse, hashlib, json, os, pathlib, sys, time

def canonical(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")

def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m math_backtest")
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run-job")
    r.add_argument("--request", required=True)
    r.add_argument("--history-dir", required=True)
    r.add_argument("--result", required=True)
    a = p.parse_args(argv)
    raw = pathlib.Path(a.request).read_bytes()
    req = json.loads(raw)
    mode = req["strategy"]["id"]
    marker = os.environ.get("FAKE_MATH_MARKER")
    if marker:
        with open(marker, "a", encoding="utf-8") as f:
            f.write(json.dumps({"pid": os.getpid(), "cwd": os.getcwd(), "argv": sys.argv[1:]}) + "\n")
    if mode == "crash":
        return 3
    if mode == "sleep":
        time.sleep(600)
    if mode == "slow":
        time.sleep(0.6)
    hist = {}
    candles = 0
    for s in req["symbols"]:
        data = (pathlib.Path(a.history_dir) / (s + ".json")).read_bytes()
        hist[s] = hashlib.sha256(data).hexdigest()
        candles += len(json.loads(data)["candles_1m"])
    status, error, code = "COMPLETED", None, 0
    if mode == "refuse":
        status, error, code = "FAILED", "UNKNOWN_STRATEGY", 2
    res = {"schema": "math.backtest.result.v1", "job_id": req["job_id"], "status": status,
           "error": error, "request_sha256": hashlib.sha256(raw).hexdigest(),
           "history_sha256": hist, "metrics": {"candles": candles} if status == "COMPLETED" else {},
           "trades": 0, "math_version": "fake-0", "execution_authority": mode == "authority",
           "trading_authorized": False}
    if mode == "badsha":
        res["request_sha256"] = "0" * 64
    pathlib.Path(a.result).write_bytes(canonical(res))
    return code

if __name__ == "__main__":
    raise SystemExit(main())
'''


def install_fake_math(root):
    pkg = pathlib.Path(root) / "math_backtest"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(FAKE_MAIN, encoding="utf-8")
    return pathlib.Path(root)


def fake_env(root, marker=None):
    import os
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root)
    if marker:
        env["FAKE_MATH_MARKER"] = str(marker)
    return env


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
T0 = 1_767_225_600_000  # 2026-01-01T00:00:00Z


def ts(ms):
    return EPOCH + timedelta(milliseconds=ms)


def sample_rows(symbol="BTCUSDT", minutes=3, start=T0):
    ohlcv, trades, derivs = [], [], []
    for i in range(minutes):
        t = start + i * 60_000
        ohlcv.append({"ts": ts(t), "open": Decimal("100.5") + i, "high": Decimal("101.25") + i,
                      "low": Decimal("99.75") + i, "close": Decimal("100.75") + i,
                      "volume": Decimal("12.5"), "turnover": None if i == 1 else Decimal("1259.375")})
        trades.append({"ts": ts(t), "buy_volume": Decimal("7.5"), "sell_volume": Decimal("5"),
                       "trade_count": 10 + i})
    derivs.append({"ts": ts(start + 30_000), "open_interest": Decimal("1000"), "funding_rate": Decimal("0.0001"),
                   "mark_price": Decimal("100.6"), "index_price": None,
                   "extra": json.dumps({"premium_index": 0.0002, "long_short_buy_ratio": 0.6,
                                        "long_short_sell_ratio": 0.4, "ignored": 1})})
    return ohlcv, trades, derivs


def request_body(strategy="ok", symbols=("BTCUSDT",), minutes=3):
    return {"schema": "math.backtest.job.v1",
            "strategy": {"id": strategy, "version": "1", "parameters": {}},
            "symbols": list(symbols), "start_ms": T0, "end_ms": T0 + (minutes - 1) * 60_000,
            "timeframe": "1m"}


PYTHON = sys.executable
