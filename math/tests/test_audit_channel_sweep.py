import numpy as np

from strategy_audit import data, run_channel_sweep


def test_unknown_tape_cannot_confirm_a_breakout_and_future_bars_cannot_change_it():
    bars = {"t": np.arange(16) * 15 * data.MIN, "h": np.full(16, 110.0),
            "l": np.full(16, 90.0), "c": np.full(16, 100.0),
            "buy": np.full(16, np.nan), "sell": np.full(16, np.nan)}
    bars["h"][13], bars["l"][13], bars["c"][13] = 116, 105, 115

    def conditions():
        return {name: j.tolist() for name, j, _, _ in run_channel_sweep.setups(bars, 12, 15, flow=True)}

    assert conditions()["channel_break"] == [13]
    assert conditions()["channel_break_delta"] == []
    bars["buy"][13], bars["sell"][13] = 6, 4
    assert conditions()["channel_break_delta"] == [13]
    bars["h"][14:], bars["c"][14:] = 900, 899
    assert conditions()["channel_break_delta"] == [13]
