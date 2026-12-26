"""Grid paper accounting vs. the verified Lean model (lean/TradeLean/Accounting.lean).

The vectors in ``lean/vectors/{accounting,oco}.json`` are computed by the Lean
definitions about which conservation, full-close, reduce-only and OCO theorems are
proved. CI regenerates them and fails on a diff, so this test (which needs no Lean)
compares Grid with what was proved.

Units: Lean quantities and prices are integers equal to the Python ``Decimal`` values;
Lean money is in ``1/money_scale`` of price x qty, so Python money = Lean money / scale.
Fills are driven through the real ``paper_engine.match`` (one market order per stored
trade, no book, zero slippage) and accounted by the real ``paper_engine.round_trips`` /
``statistics``; unrealized PnL uses the formula of ``paper_trading.statistics``.

Realized PnL: Lean uses FIFO lots (exact in integers), Grid uses average cost. They
must agree on every completed round trip and on realized + unrealized. Grid keeps
the cost basis as an exact rational (``paper_engine.round_trips``), so realized PnL
is exact; only a displayed average price (e.g. 32/3) is rounded to 28 digits, and
where a vector goes through such a value the comparison is to 1e-20.
"""
import json
from decimal import Decimal as D, Inexact, localcontext
from pathlib import Path

import pytest

from grid import paper_engine as e

ROOT = Path(__file__).resolve().parents[2] / "lean" / "vectors"
ACC = json.loads((ROOT / "accounting.json").read_text(encoding="utf-8"))
OCO = json.loads((ROOT / "oco.json").read_text(encoding="utf-8"))
SCALE = D(ACC["money_scale"])
TOLERANCE = D("1e-20")


def money(value):
    return D(value) / SCALE


def market(oid, f, placed):
    return {"id": oid, "account": "A", "side": f["side"], "type": "market", "qty": D(f["qty"]),
            "price": None, "tp": None, "sl": None, "reduce_only": f["reduce_only"],
            "role": "close" if f["reduce_only"] else "entry", "parent_id": None, "placed_ms": placed,
            "queue_ahead": None, "touch_volume": D(0), "marketable": False, "status": "WORKING"}


def run_grid(case):
    """Each Lean fill -> one market order filled by one stored trade in paper_engine.match."""
    positions, fills, outcomes = {}, [], []
    for i, f in enumerate(case["fills"]):
        t = 1000 * (i + 1)
        policy = e.Policy(D(0), D(f["fee_bps"]) / D(10000), D(0))
        o = market(i + 1, f, t - 1)
        r = e.match([o], [e.Trade(t, f"t{i}", D(f["price"]), D(1))], [], policy, positions)
        if r.fills:
            (fill,) = r.fills
            outcomes.append({"status": "FILLED", "qty": fill["qty"], "fee": fill["fee"]})
            fills.append({"symbol": "X", "side": fill["side"], "qty": fill["qty"], "price": fill["price"],
                          "fee": fill["fee"], "exchange_ts_ms": t, "order_id": i + 1, "role": fill["role"]})
        else:
            assert r.cancels == [(i + 1, "REDUCE_ONLY_NO_POSITION")]
            outcomes.append({"status": "CANCELLED"})
    return positions.get("A", D(0)), fills, outcomes


def grid_accounting(case, fills):
    """Totals of Grid's accounting, and whether any Decimal operation rounded."""
    with localcontext() as ctx:
        ctx.clear_flags()
        trips, open_positions = e.round_trips(fills)
        realized = sum((D(t["gross_pnl"]) for t in trips), D(0))
        fees = sum((D(t["fees"]) for t in trips), D(0))
        unrealized = D(0)
        open_qty = D(0)
        if "X" in open_positions:
            pos = open_positions["X"]
            realized += D(pos["realized_gross"])
            fees += D(pos["fees"])
            open_qty = D(pos["qty"])
            # paper_trading.statistics: unrealized_pnl = (mark - avg_price) * qty
            unrealized = (D(case["mark"]) - D(pos["avg_price"])) * open_qty
        stats = e.statistics(fills, money(case["initial"]))
        inexact = bool(ctx.flags[Inexact])
    return {"realized": realized, "fees": fees, "unrealized": unrealized, "open_qty": open_qty,
            "trips": trips, "equity": D(stats["equity"]), "inexact": inexact}


def close(a, b, exact):
    return a == b if exact else abs(a - b) <= TOLERANCE


def test_vector_files():
    assert ACC["schema"] == "trade-lean.accounting.v1" and OCO["schema"] == "trade-lean.oco.v1"
    assert len(ACC["cases"]) >= 60 and len(OCO["cases"]) >= 40
    statuses = {o["status"] for c in ACC["cases"] for o in c["expected"]["outcomes"]}
    assert statuses == {"FILLED", "CANCELLED"}


@pytest.mark.parametrize("case", ACC["cases"], ids=[c["name"] for c in ACC["cases"]])
def test_grid_accounting_equals_lean(case):
    exp = case["expected"]
    ledger = exp["ledger"]
    # The proved conservation identity, instantiated by Lean on this vector.
    assert ledger["equity_at_mark"] == ledger["conservation_rhs"]

    position, fills, outcomes = run_grid(case)
    # Reduce-only clamp / cancel and fees: exact.
    assert len(outcomes) == len(exp["outcomes"])
    for got, want in zip(outcomes, exp["outcomes"]):
        assert got["status"] == want["status"]
        if want["status"] == "FILLED":
            assert got["qty"] == D(want["qty"])
            assert got["fee"] == money(want["fee"])
    # Position: exact (engine positions dict).
    assert position == D(ledger["position"])

    g = grid_accounting(case, fills)
    exact = not g["inexact"]
    assert g["open_qty"] == D(ledger["position"])
    assert g["fees"] == money(ledger["fees"]) or (not exact and close(g["fees"], money(ledger["fees"]), False))
    # Realized + unrealized PnL at the mark: FIFO (Lean) and average cost (Grid) agree.
    assert close(g["realized"] + g["unrealized"], money(ledger["realized"] + ledger["unrealized"]), exact)
    if ledger["position"] == 0:
        # Flat: every round trip is complete, realized PnL and equity agree.
        assert close(g["realized"], money(ledger["realized"]), exact)
        assert close(g["equity"], money(ledger["cash"]), exact)


def test_most_vectors_are_compared_exactly():
    exact = sum(not grid_accounting(c, run_grid(c)[1])["inexact"] for c in ACC["cases"])
    assert exact >= len(ACC["cases"]) // 2


def test_average_cost_rounding_is_exact():
    # Formerly a strict xfail (3.99..9 from 28-digit Decimal division of a running
    # average); the exact cost basis now realizes exactly 4.
    case = next(c for c in ACC["cases"] if c["name"] == "average_cost_divides_by_three")
    _, fills, _ = run_grid(case)
    g = grid_accounting(case, fills)
    assert g["realized"] == money(case["expected"]["ledger"]["realized"])


def run_oco(case):
    # The Lean OCO model proves order mechanics only; it has no take-profit
    # admission rule, so the 1% net TP policy is switched off for this parity.
    policy = e.Policy(D(case["maker_bps"]) / D(10000), D(case["taker_bps"]) / D(10000), D(0),
                      min_net_tp_fraction=None)
    entry = {"id": 1, "account": "A", "side": case["entry_side"], "type": "market", "qty": D(case["qty"]),
             "price": None, "tp": D(case["tp"]), "sl": D(case["sl"]), "reduce_only": False, "role": "entry",
             "parent_id": None, "placed_ms": 0, "queue_ahead": None, "touch_volume": D(0),
             "marketable": False, "status": "WORKING"}
    trades = [e.Trade(1, "entry", D(case["entry"]), D(1))]
    trades += [e.Trade(2 + i, f"p{i}", D(p), D(1)) for i, p in enumerate(case["prices"])]
    positions = {}
    r = e.match([entry], trades, [], policy, positions)
    return r, positions


@pytest.mark.parametrize("case", OCO["cases"], ids=[c["name"] for c in OCO["cases"]])
def test_grid_oco_equals_lean(case):
    exp = case["expected"]
    r, positions = run_oco(case)
    children = {c["role"]: c for c in r.children}
    assert set(children) == {"tp", "sl"}
    assert children["tp"]["status"] == exp["tp_status"]
    assert children["sl"]["status"] == exp["sl_status"]
    # Never both (theorem ocoRun_at_most_one) - also checked on Grid's own output.
    assert not (children["tp"]["status"] == children["sl"]["status"] == "FILLED")
    exits = [f for f in r.fills if f["role"] in ("tp", "sl")]
    if exp["fill_leg"] is None:
        assert exits == []
    else:
        (fill,) = exits
        assert fill["role"] == exp["fill_leg"]
        assert fill["price"] == D(exp["fill_price"])
    ledger = exp["ledger"]
    assert positions["A"] == D(ledger["position"])
    fills = [{"symbol": "X", "side": f["side"], "qty": f["qty"], "price": f["price"], "fee": f["fee"],
              "exchange_ts_ms": f["exchange_ts_ms"], "order_id": f["order"], "role": f["role"]}
             for f in r.fills]
    assert sum((f["fee"] for f in fills), D(0)) == money(ledger["fees"])
    trips, _ = e.round_trips(fills)
    if ledger["position"] == 0:
        (trip,) = trips
        assert D(trip["gross_pnl"]) == money(ledger["realized"])
        assert D(trip["net_pnl"]) == money(ledger["realized"] - ledger["fees"])
    else:
        assert trips == []


def test_default_policy_refuses_a_take_profit_below_one_percent_net():
    # The same mechanics with the product default: a near TP is cancelled, not filled.
    case = next(c for c in OCO["cases"] if c["expected"]["fill_leg"] == "tp")
    entry = D(case["entry"])
    near = entry * (D(1) + D("0.002")) if case["entry_side"] == "buy" else entry * (D(1) - D("0.002"))
    assert not e.profitable_tp(case["entry_side"], entry, near, e.Policy())
    assert e.profitable_tp(case["entry_side"], entry, near, e.Policy(min_net_tp_fraction=None))
