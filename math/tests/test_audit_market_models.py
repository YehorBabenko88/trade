import json
import math

import numpy as np

from test_audit_monte_carlo import mc  # noqa: F401  (sets the path)
from strategy_audit import data, market_models as mm


def test_ledger_keeps_the_newest_version_and_leaves_out_what_cannot_be_added_up():
    got = mm.newest({"a 1.0": 1, "a 10.0": 10, "a 2.0": 2, "level_situations 1.0": 5, "math_hypotheses 1.0": 6})
    assert got == {"a": 10}


def test_the_records_and_trades_that_are_stored(tmp_path, monkeypatch):
    seen = {}

    class Store:
        def __init__(self, strategy, symbol, m, replace=False):
            seen["key"] = (*strategy, symbol, replace)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def write(self, rows):
            seen["rows"] = list(rows)

        def explain(self, rows):
            seen["told"] = dict(rows)

        def settings(self, records, configs):
            seen["records"], seen["configs"] = records, configs
    from strategy_audit import publish_research
    monkeypatch.setattr(publish_research, "Store", Store)
    monkeypatch.setattr(data, "load", lambda d: None)
    one = {"trades": 1, "net_bps": math.nan, "win_rate": 1.0, "gross_bps": 3.0}
    (tmp_path / "audit-fluid.json").write_text(json.dumps({"rows": 1, "physics": {"bend": math.nan}, "forecasts": {}, "strategies": [{"strategy": "MM_FLUID_10m_1X", "walk_forward": one, "holdout": {"trades": 0}, "verdict": "мало данных"}]}), encoding="utf-8")
    np.savez(tmp_path / "fluid-trades.npz", MM_FLUID_10m_1X=np.array([[1.7e12, 1.7e12 + 6e5, -1, 100.0, 99.0, .01, .0088, -.002]]))
    mm.publish(tmp_path)
    assert seen["key"] == ("market_models", "1.0", "BTCUSDT", True)
    row, = seen["rows"]
    assert row[0] == "MM_FLUID_10M_1X" and row[6] == "SHORT" and np.isclose(row[15], 1.0) and np.isclose(row[17], .88)
    assert seen["told"][row[1]]["forecast_bp"] == -20
    json.dumps([seen["records"], seen["configs"]], allow_nan=False)                      # the database takes no NaN
    assert [r["strategy"] for r in seen["records"]] == ["MM_PHYSICS", "MM_FLUID_10M_1X"]
    assert [c["config"] for c in seen["configs"]["MM_FLUID_10M_1X"]] == ["before", "sealed"]
