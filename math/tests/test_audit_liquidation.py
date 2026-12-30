"""Positions closed by the exchange when their margin is gone, against a minute-by-minute walk."""
import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import engine, run_liquidation as rl, run_situations as rs  # noqa: E402
from test_audit_situations import DAY, market, signals_of  # noqa: E402


@pytest.mark.parametrize("rests", (False, True))
def test_a_position_ends_at_its_target_or_loses_exactly_its_margin(rests):
    m = market(vol=.002)
    q, k = signals_of(m, rests=rests), rl.Market(m)
    rows, why, price = k.exits(q)
    seen = set()
    for c in range(0, len(rl.CONFIGS), 5):
        goal, lev, hold = rl.CONFIGS[c]
        gross, net, paid = k.result(q, rows[:, c], why[:, c], price[:, c])
        for r in range(0, 400, 13):
            i, s, px = q["fill"][r], q["side"][r], q["px"][r]
            tp = px * (1 + s * goal) if goal != "NEXT" else q["goal"][r] if q["goal"][r] == q["goal"][r] else px * (1 + s * .04)
            dead, j = round(px * (1 - s * (1 / lev - .005)), 1), i
            while True:
                if ((m["l"][j] if s > 0 else m["h"][j]) - dead) * s <= 0:
                    want = engine.SL, -1 / lev
                elif ((m["h"][j] if s > 0 else m["l"][j]) - tp) * s > 0 and not (rests and j == i):
                    want = engine.TP, (tp / px - 1) * s
                elif hold and j - i + 1 >= hold and j < len(m["t"]) - 1:
                    want = engine.TIME, (m["c"][j] / px - 1) * s
                elif j == len(m["t"]) - 1:
                    want = engine.GAP, (m["c"][j] / px - 1) * s
                else:
                    j += 1
                    continue
                break
            seen.add(want[0])
            assert (rows[r, c], why[r, c]) == (j, want[0])
            assert gross[r] == pytest.approx(want[1], abs=1e-9)
            assert gross[r] >= -1 / lev - 1e-9
    assert seen == {engine.SL, engine.TP, engine.TIME, engine.GAP}


def test_record_pool_and_second_reading(monkeypatch):
    m = market(120 * DAY, vol=.0015)
    k = rl.Market(m)
    monkeypatch.setattr(rs.evaluate, "HOLDOUT", "2020-12-15")
    monkeypatch.setattr(rs.evaluate, "periods", lambda end: [(int(m["t"][60 * DAY]), int(m["t"][80 * DAY]))])
    q = signals_of(m, 900)
    record, save, rows = rs.one(k, "X", q, rs.usual(k), 100)
    assert len(rows) == len(rl.CONFIGS) and record["default"]["config"] == "tp1.15/10x/open"
    for x in save.values():
        assert rl.verify(m, q, x, 200)[1].all()
    spoiled = save["BASE"].copy()
    spoiled[:, 4] *= 1.0001
    assert not rl.verify(m, q, spoiled, 200)[1].all(1).any()
    table, daily = rl.sums(k, q)
    c = rl.DEFAULT
    assert table[c, :, 0].sum() == 900 and table[c, :, 5].sum() == pytest.approx(save["BASE"][:, 6].sum()) == pytest.approx(daily[c].sum())
    row = rl.pooled(k, [(table, daily)] * 2)[c]
    assert row["before"]["trades"] + row["in_2026"]["trades"] == 1800
