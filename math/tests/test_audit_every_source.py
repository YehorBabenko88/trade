import numpy as np
import pytest

from strategy_audit import every_source as es


@pytest.mark.parametrize("name, config, frame", [("PT_12H_FRACTAL", "pullback/atr/flip", "12h"), ("SWEEP_RECLAIM", "15m/48/0.25", "15m"), ("LEVEL_RETEST", "swing_1h/none/0.25", "1h"),
                                                 ("CROWD_CONTRA", "4h/z1.5-both/3d/sl1/tpmin", "4h"), ("FP_RANGE_ABSORB_ALL", "1r/hold", "range"), ("UR_POC_1D_X", "age1d/atr1.5", "1d"),
                                                 ("SOMETHING", "e5", "usual")])
def test_the_timeframe_is_read_from_the_setting_or_the_name(name, config, frame):
    assert es.frame_of(name, config, "usual") == frame


def test_trades_on_seconds_become_rows_of_the_minutes_and_keep_their_moments():
    m = {"t": np.array([0, 60_000, 120_000, 240_000], "i8")}                     # the minute 180 is missing
    T = {n: k for k, n in enumerate(("entry_s", "exit_s", "side", "reason", "px", "gross"))}
    t = np.array([[5, 130, 1, 0, 100, .01], [61, 70, -1, 2, 101, -.01], [185, 250, 1, 1, 99, .0]], float)
    q = es.of_seconds(m, t, np.array([.1, .2, .3]), np.array([0, 1, 2]), T, ("TP", "SL", "TRAIL"))
    assert q["entry"].tolist() == [0, 1] and q["exit"].tolist() == [2, 1]
    assert q["reason"].tolist() == [1, 2] and q["net"].tolist() == [.1, .2]
    assert q["entry_ms"].tolist() == [5000, 61000] and q["price"].tolist() == [100, 101]


def test_a_figure_nobody_computed_is_missing_and_not_an_error():
    x = es.Loose(a=1)
    assert x["a"] == 1 and x["net_bps"] is None and x.get("net_bps") is None


def test_every_source_has_one_reader():
    assert not set(es.READERS) & set(es.RECORDED) and es.FIXED <= set(es.RECORDED)
