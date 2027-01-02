"""The account of 1,000 USDT: fixed orders, isolated margin, liquidation, ruin. Every expected value is counted by hand."""
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from strategy_audit import data, engine, every_trade as et, evaluate  # noqa: E402


def minutes(n=2000, price=100.0):
    o = np.full(n, price)
    return {"t": evaluate.ms("2025-12-31") + np.arange(n) * data.MIN, "o": o, "h": o + .1, "l": o - .1, "c": o.copy(), "funding": np.full(n, np.nan)}


def run(m, *trades):
    a, b, s, g, n = (np.array(v) for v in zip(*trades))
    return et.account(m, a, b, s, m["o"][a], g.astype(float), n.astype(float))


def test_size_is_fixed_and_profit_stays():
    r = run(minutes(), (1, 5, 1, .051, .05), (10, 20, -1, -.019, -.02), (30, 31, 1, .011, .01))
    assert (r["balance"], r["trades"], r["skipped"], r["liquidations"], r["ruined"]) == (1040, 3, 0, 0, None)         # +50 -20 +10 on 1,000 each
    assert r["drawdown"] == 20 and r["drawdown_pct"] == pytest.approx(100 * 20 / 1050, abs=.01)
    assert r["won"] == pytest.approx(2 / 3, abs=1e-4) and r["profit_factor"] == 3 and r["losing_streak"] == 1
    assert r["costs"] == pytest.approx(3)


def test_liquidation_takes_the_margin_and_no_more():
    m = minutes()
    m["l"][700] = 90.4                                       # 9.6 % down: beyond 9.5
    m["h"][900] = 109.4                                      # 9.4 % up: not enough for the short
    r = run(m, (1, 800, 1, .03, .028), (810, 1000, -1, .03, .028))
    assert r["liquidations"] == 1 and r["balance"] == pytest.approx(1000 - 100 - 1000 * et.OPENING + 28)
    later = run(m, (701, 800, 1, .03, .028))                # opened after the spike
    assert later["liquidations"] == 0
    assert run(m, (1, 700, 1, -.05, -.052))["liquidations"] == 0      # its stop, 5 % away, was met in that very minute
    assert run(m, (1, 700, 1, -.12, -.122))["liquidations"] == 1      # opened beyond: the exit lies past the liquidation


def test_blocks_see_what_every_minute_sees():
    rng = np.random.default_rng(0)
    m = minutes(20000)
    m["l"] = 100 - rng.exponential(1.2, 20000)
    m["h"] = 100 + rng.exponential(1.2, 20000)
    a = np.sort(rng.integers(0, 15000, 300))
    b, s = a + rng.integers(0, 4000, 300), rng.choice([-1, 1], 300)
    got = et.liquidated(m["h"], m["l"], *et._blocks(m["h"], m["l"]), a, b, s, np.full(300, 100.), np.zeros(300), et.REACH)
    for i, j, w, k in zip(a, b, s, got):
        hit = np.flatnonzero((m["l"][i:j] <= 90.5) if w > 0 else (m["h"][i:j] >= 109.5))
        assert k == (i + hit[0] if len(hit) else -1)


def test_ruin_ends_the_account():
    m = minutes()
    m["l"][5::10] = 80
    trades = [(k * 10, k * 10 + 9, 1, 0., 0.) for k in range(40)]
    r = run(m, *trades)
    assert r["liquidations"] == 9 and r["ruined"] is not None          # 1000 - 9 * 100.75 = 93: the tenth margin is not there
    assert r["trades"] == 9 and r["skipped"] == 31 and r["balance"] == pytest.approx(1000 - 9 * (100 + 1000 * et.OPENING))


def test_no_more_positions_than_the_balance_carries():
    m = minutes()
    r = run(m, *[(k, 500, 1, .01, .009) for k in range(12)], (600, 700, 1, .01, .009))
    assert r["skipped"] == 3 and r["trades"] == 10                     # nine margins and nine fees fit a thousand; later ones wait
    assert r["balance"] == pytest.approx(1090)


def test_years_and_2026_add_up():
    r = run(minutes(3000), (1, 5, 1, .03, .03), (1500, 1510, 1, -.01, -.01))
    assert r["before_2026"] == 30 and r["in_2026"] == -10 and r["trades_2026"] == 1 and r["years"] == {2025: [1, 30.0], 2026: [1, -10.0]}


def test_empty():
    e = np.empty(0)
    assert et.account(minutes(), e, e, e, e, e, e) is None
    assert engine.COSTS.taker + 2e-4 == pytest.approx(et.OPENING)


def test_the_table_is_that_of_the_migration():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "grid"))
    migrations = pytest.importorskip("grid.migrations")
    assert dict((v, s) for v, _, s in migrations.MIGRATIONS)[91] == list(et.TABLE)


def test_trades_come_back_from_the_database(monkeypatch):
    import os
    if "AUDIT_TEST_DSN" not in os.environ:
        pytest.skip("no test database")
    monkeypatch.setenv("POSTGRES_DSN", os.environ["AUDIT_TEST_DSN"])
    m = minutes()
    a = np.array([3, 50, 90])
    tr = dict(entry=a, exit=a + 7, side=np.array([1, -1, 1]), reason=np.array([1, 2, 3]), gross=np.array([.02, -.01, .003]), net=np.array([.018, -.012, .001]))
    book = et.Book(("t", "1"), m)
    book.write("A", "1m", {"x/1": tr, "none": {k: v[:0] for k, v in tr.items()}})
    book.write("A", "1m", {"x/1": tr})                                 # again: replaced, not doubled
    rows = book.con.execute("SELECT extract(epoch FROM entry_ts)::bigint,direction,exit_reason,exit_price,net FROM strategy_every_trade_rows WHERE strategy_id='t' ORDER BY 1").fetchall()
    assert [(int(r[0]) * 1000, r[1], r[2]) for r in rows] == [(int(m["t"][k]), d, w) for k, d, w in zip(a, ("LONG", "SHORT", "LONG"), ("TP", "SL", "TIME"))]
    assert [float(r[3]) for r in rows] == pytest.approx([102, 101, 100.3], rel=1e-5) and [r[4] for r in rows] == pytest.approx([.018, -.012, .001])
    one = book.con.execute("SELECT trades,balance,liquidations,account->>'trades',net_bps FROM strategy_every_trade WHERE strategy_id='t'").fetchall()
    assert one == [(3, 1007.0, 0, "3", pytest.approx(1e4 * .007 / 3))]
    assert et.Book(("t", "1"), m).has("A")
    was = book.con.execute("SELECT account FROM strategy_every_trade WHERE strategy_id='t'").fetchone()[0]
    book.con.execute("UPDATE strategy_every_trade SET account=account-'t_week',balance=0 WHERE strategy_id='t'")
    book.con.commit()
    from strategy_audit import data
    monkeypatch.setattr(data, "load", lambda directory: m)
    et.recount("")
    assert book.con.execute("SELECT account,balance FROM strategy_every_trade WHERE strategy_id='t'").fetchone() == (was, 1007.0)
    book.con.execute("DELETE FROM strategy_every_trade WHERE strategy_id='t'")
    book.con.commit()


def test_the_week_counts_once_however_many_steps_a_position_has():
    n = 60 * 24 * 70
    m = {"t": np.arange(n, dtype="i8") * 60_000 + 1_700_000_000_000, **{k: np.full(n, 100.0) for k in "ohlc"}}
    a = np.arange(0, n - 2000, 10080) + 5
    g = np.where(np.arange(len(a)) % 3 == 0, -.01, .01)
    one = et.account(m, a, a + 100, np.ones(len(a)), np.full(len(a), 100.0), g, g)
    five = et.account(m, np.repeat(a, 5), np.repeat(a, 5) + 100, np.ones(5 * len(a)), np.full(5 * len(a), 100.0), np.repeat(g, 5), np.repeat(g, 5))
    assert five["t"] > 2 * one["t"] and five["t_week"] == one["t_week"]
