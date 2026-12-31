"""Models of the market for the page: the price as a flow of a liquid, the accounts of all players, Monte Carlo.

    python -m strategy_audit.market_models publish <directory>        (POSTGRES_DSN; ``market_models 1.0``)

Three records that are not strategies, each present as soon as its file is there:

* ``MM_PHYSICS``  what the liquid explains and foretells (``fluid.py``, audit-fluid.json);
* ``MM_PLAYERS``  who pays whom, on the real market and in the closed one (``players.py``, audit-players.json);
* ``MC_ALL``      luck, entry and account of every strategy (``monte_carlo.py``, monte-carlo.json).

And the trades of the forecasts of the flow, ``MM_<BURGERS|FLUID>_<1M|10M|60M>_<1|2|3>X`` (capitals: the page accepts no others): entered when the forecast is larger than so many times
the costs, closed when its time is over, no stop.
"""
from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import data, monte_carlo

STRATEGY = ("market_models", "1.0")
CHECKS = ("past_only", "real_quotes")
# A mean over closed trades says nothing about these: without a stop the losers stay open, and of the hypotheses only the good ones are in the journal.
NO_ACCOUNT = ("level_situations", "grid_baskets", "math_hypotheses")


def clean(x):
    """JSON of the database knows no NaN."""
    if isinstance(x, dict):
        return {k: clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    return None if isinstance(x, float) and not math.isfinite(x) else x


def newest(ledger):
    """The last version of every family whose closed trades can be added up."""
    out = {}
    for name in sorted(ledger, key=lambda n: (n.split()[0], tuple(map(int, n.split()[1].split("."))))):
        family = name.split()[0]
        if family not in NO_ACCOUNT:
            out[family] = ledger[name]
    return out


def physics(x):
    return {"strategy": "MM_PHYSICS", "verdict": "контроль", "rows": x["rows"], **x["physics"], "forecasts": x["forecasts"]}


def players(x):
    g = x["games"]
    return {"strategy": "MM_PLAYERS", "verdict": "контроль", "ledger": newest(x["ledger"]), "takers": x["takers"], "crowd": x["crowd"], "real_price": x["real_price"], "games": g}


def wishes(directory):
    """For the board (``needs``): forecasts that beat the costs so far, but too seldom for a verdict."""
    file = Path(directory) / "audit-fluid.json"
    if not file.exists():
        return
    near = [r for r in json.loads(file.read_text(encoding="utf-8"))["strategies"] if r["walk_forward"]["trades"] >= 30 and (r["walk_forward"].get("net_ci") or [None])[0] is not None
            and r["walk_forward"]["net_ci"][0] > 0 and (r["holdout"].get("net_bps") or 0) > 0]
    for r in near:
        w, h = r["walk_forward"], r["holdout"]
        yield f"fluid:{r['strategy'].upper()}", "WAIT", "цена как жидкость", f"Прогноз {r['strategy'].upper()} пока окупает расходы, но сделок слишком мало для вывода. Нужно не меньше 100 сделок до 2026 года или столько же новых; чаще всего помогает время.", f"сделок: {w['trades']} и {h['trades']} в 2026 году", 10


def publish(directory, symbol="BTCUSDT"):
    from .moving_report import signal
    from .publish_research import NOTIONAL, Store, number
    home = Path(directory)
    loads = lambda name: json.loads((home / name).read_text(encoding="utf-8"))   # noqa: E731
    records, configs, told = [], {}, {}
    if (home / "audit-players.json").exists():
        records.append(players(loads("audit-players.json")))
    if monte_carlo.file_of(home).exists():
        records.append(monte_carlo.summary(home))
    fluid = (home / "audit-fluid.json").exists() and (home / "fluid-trades.npz").exists()
    if fluid:
        found = loads("audit-fluid.json")
        for r in found["strategies"]:
            r["strategy"] = r["strategy"].upper()
        records += [physics(found), *found["strategies"]]
        for r in found["strategies"]:
            configs[r["strategy"]] = [{"config": k, **{c: r[part].get(c) for c in ("trades", "win_rate", "gross_bps", "net_bps")}} for k, part in (("before", "walk_forward"), ("sealed", "holdout"))]
    if not records:
        raise SystemExit("nothing was computed yet")
    at = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc)              # noqa: E731

    def rows():
        if not fluid:
            return
        with np.load(home / "fluid-trades.npz") as z:
            for name in z.files:
                for enter, leave, side, price, out, gross, net, guess in z[name].tolist():
                    key = signal(name.upper(), "", int(enter))
                    told[key] = {"signal_ms": int(enter), "side": int(side), "forecast_bp": number(guess * 1e4, 4), "values": {}, "checks": list(CHECKS)}
                    yield (name.upper(), key, "10s", "FLOW", price, at(enter), "LONG" if side > 0 else "SHORT", at(enter), price, NOTIONAL, None, None, at(leave), out, "TIME", NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
    with Store(STRATEGY, symbol, data.load(directory), replace=True) as store:
        store.write(rows())
        store.explain(told.items())
        store.settings(clean(records), clean(configs))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) != 3 or sys.argv[1] != "publish":
        raise SystemExit(__doc__)
    from .books import low_priority
    low_priority()
    publish(sys.argv[2])
