"""Simulated order matching on stored data (grid.paper_engine): pure rules."""
from decimal import Decimal as D

import pytest

from grid import paper_engine as e

POLICY = e.Policy(D("0.0002"), D("0.0006"), D("2"))


def order(oid, side, typ, qty, price=None, placed=1000, **kw):
    base = {"id": oid, "account": "default", "side": side, "type": typ, "qty": D(qty),
            "price": None if price is None else D(price), "tp": None, "sl": None, "reduce_only": False,
            "role": "entry", "parent_id": None, "placed_ms": placed, "queue_ahead": None,
            "touch_volume": D(0), "marketable": False, "status": "WORKING"}
    base.update(kw)
    return base


def trade(t, p, v="1", tid=None):
    return e.Trade(t, tid or f"t{t}", D(p), D(v))


def book(t, bids, asks):
    return e.parse_book(t, [[p, q] for p, q in bids], [[p, q] for p, q in asks])


def test_limit_buy_fills_only_when_a_trade_prints_strictly_through_the_price():
    o = order(1, "buy", "limit", "1", "100")
    r = e.match([o], [trade(1500, "100"), trade(1600, "100.5")], [], POLICY, {})
    assert r.fills == [] and o["status"] == "WORKING"   # touch without a known queue never fills
    r = e.match([o], [trade(1700, "99.9")], [], POLICY, {})
    [f] = r.fills
    assert (f["price"], f["liquidity"], f["basis"], f["exchange_ts_ms"]) == (D("100"), "maker", "through", 1700)
    assert f["fee"] == D("100") * D("0.0002")


def test_limit_touch_fills_after_queue_ahead_plus_own_quantity_traded_at_the_price():
    o = order(1, "sell", "limit", "2", "101", queue_ahead=D("3"))
    r = e.match([o], [trade(1100, "101", "4")], [], POLICY, {})
    assert r.fills == [] and r.touched == {1: D("4")}
    r = e.match([o], [trade(1200, "101", "1")], [], POLICY, {})
    [f] = r.fills
    assert (f["price"], f["basis"], f["liquidity"]) == (D("101"), "touch_volume", "maker")


def test_trades_at_or_before_placement_never_fill():
    o = order(1, "buy", "limit", "1", "100", placed=2000)
    assert e.match([o], [trade(1999, "90"), trade(2000, "90")], [], POLICY, {}).fills == []
    assert e.match([o], [trade(2001, "90")], [], POLICY, {}).fills[0]["exchange_ts_ms"] == 2001


def test_market_order_walks_the_stored_book_for_slippage():
    b = book(900, [("99", "5")], [("100", "1"), ("101", "1"), ("102", "10")])
    o = order(1, "buy", "market", "3")
    [f] = e.match([o], [trade(1001, "100")], [b], POLICY, {}).fills
    # VWAP of the asks for 3 = (100+101+102)/3 = 101 -> 1 above the best ask.
    assert (f["price"], f["basis"], f["liquidity"]) == (D("101"), "book_depth", "taker")
    assert f["fee"] == D("101") * 3 * D("0.0006")


def test_market_order_without_a_fresh_book_uses_the_fallback_bps():
    old = book(1001 - e.BOOK_MAX_AGE_MS - 1, [("99", "5")], [("100", "1")])
    o = order(1, "sell", "market", "1")
    [f] = e.match([o], [trade(1001, "100")], [old], POLICY, {"default": D("0")}).fills
    assert (f["price"], f["basis"]) == (D("100") * (1 - D("0.0002")), "fallback_bps")


def test_market_depth_exhausted_prices_the_rest_at_the_last_level():
    b = book(1000, [("99", "1")], [("100", "1")])
    [f] = e.match([order(1, "buy", "market", "2")], [trade(1001, "100")], [b], POLICY, {}).fills
    assert (f["price"], f["basis"]) == (D("100"), "book_depth_exhausted")


def test_marketable_limit_is_a_taker_at_the_trade_price():
    b = book(900, [("99", "1")], [("100", "1")])
    o = order(1, "buy", "limit", "1", "100.5", marketable=e.marketable(b, "buy", D("100.5")))
    assert o["marketable"] is True
    [f] = e.match([o], [trade(1001, "100.2")], [b], POLICY, {}).fills
    assert (f["price"], f["liquidity"], f["basis"]) == (D("100.2"), "taker", "marketable_limit")


def test_stop_fills_at_the_worse_of_trigger_and_trade_on_a_gap():
    pos = {"default": D("1")}
    sl = order(1, "sell", "stop", "1", "95", reduce_only=True, role="sl")
    [f] = e.match([sl], [trade(1100, "96"), trade(1200, "93")], [], POLICY, pos).fills
    assert (f["price"], f["basis"], f["exchange_ts_ms"]) == (D("92.9814"), "stop_gap", 1200)
    buy_stop = order(2, "buy", "stop", "1", "105")
    [g] = e.match([buy_stop], [trade(1100, "105")], [], POLICY, {}).fills
    assert (g["price"], g["basis"]) == (D("105.021"), "stop")


@pytest.mark.parametrize("side,position,trigger,reference", [
    ("sell", "1", "95", "93"), ("buy", "-1", "105", "107")])
def test_triggered_stop_pays_market_slippage(side, position, trigger, reference):
    sl = order(1, side, "stop", "1", trigger, reduce_only=True, role="sl")
    [fill] = e.match([sl], [trade(1200, reference)], [], POLICY, {"default": D(position)}).fills
    expected, _ = e.market_price(D(reference), side, D("1"), None, POLICY)
    assert fill["price"] == expected
    assert fill["fee"] == expected * POLICY.taker_fee_rate


def test_triggered_stop_walks_depth_for_actual_reduce_only_quantity():
    sl = order(1, "sell", "stop", "10", "95", reduce_only=True, role="sl")
    b = book(1100, [("93", "1"), ("92", "1"), ("90", "10")], [("94", "10")])
    [fill] = e.match([sl], [trade(1200, "93")], [b], POLICY, {"default": D("2")}).fills
    assert fill["qty"] == D("2") and fill["price"] == D("92.5")


def test_entry_creates_oco_children_and_one_fill_cancels_the_other():
    pos = {}
    entry = order(7, "buy", "limit", "2", "100", tp=D("110"), sl=D("95"))
    r = e.match([entry], [trade(1100, "99")], [], POLICY, pos)
    assert pos["default"] == D("2")
    tp, sl = r.children
    assert (tp["role"], tp["type"], tp["side"], tp["price"], tp["qty"], tp["reduce_only"], tp["parent_ref"]) == \
        ("tp", "limit", "sell", D("110"), D("2"), True, 7)
    assert (sl["role"], sl["type"], sl["price"], sl["placed_ms"]) == ("sl", "stop", D("95"), 1100)
    # The children are live in the same pass but only for later trades.
    r2 = e.match([dict(tp, id=8), dict(sl, id=9, parent_id=7)], [trade(1200, "111")], [], POLICY, pos)
    [f] = r2.fills
    assert f["role"] == "tp" and f["price"] == D("110") and pos["default"] == 0
    assert r2.cancels == [(9, "OCO")]


def test_children_never_fill_on_the_parents_own_trade():
    pos = {}
    entry = order(1, "buy", "market", "1", tp=D("102"), sl=D("99"))
    r = e.match([entry], [trade(1100, "100", tid="a"), trade(1100, "90", tid="b"), trade(1101, "98")], [], POLICY, pos)
    roles = [f["role"] for f in r.fills]
    assert roles == ["entry", "sl"]
    assert r.fills[1]["exchange_ts_ms"] == 1101 and r.fills[1]["price"] == D("97.9804")
    assert ("c1", "OCO") in r.cancels   # the TP sibling


def test_reduce_only_without_position_is_cancelled_and_flat_cancels_exits():
    lonely = order(1, "sell", "limit", "1", "100", reduce_only=True, role="tp")
    r = e.match([lonely], [trade(1100, "101")], [], POLICY, {"default": D("0")})
    assert r.fills == [] and r.cancels == [(1, "REDUCE_ONLY_NO_POSITION")]
    pos = {"default": D("1")}
    close = order(2, "sell", "market", "1", reduce_only=True, role="close")
    stop = order(3, "sell", "stop", "1", "90", reduce_only=True, role="sl")
    r = e.match([close, stop], [trade(1100, "100")], [], POLICY, pos)
    assert [f["role"] for f in r.fills] == ["close"] and r.cancels == [(3, "POSITION_FLAT")]


def test_statistics_round_trips_equity_and_breakdowns():
    fills = [
        {"id": 1, "symbol": "BTCUSDT", "side": "buy", "qty": "1", "price": "100", "fee": "0.1", "exchange_ts_ms": 3_600_000 * 9, "role": "entry"},
        {"id": 2, "symbol": "BTCUSDT", "side": "sell", "qty": "1", "price": "110", "fee": "0.1", "exchange_ts_ms": 3_600_000 * 10, "role": "tp"},
        {"id": 3, "symbol": "ETHUSDT", "side": "sell", "qty": "2", "price": "50", "fee": "0", "exchange_ts_ms": 3_600_000 * 17, "role": "entry"},
        {"id": 4, "symbol": "ETHUSDT", "side": "buy", "qty": "2", "price": "52", "fee": "0", "exchange_ts_ms": 3_600_000 * 18, "role": "sl"},
        {"id": 5, "symbol": "BTCUSDT", "side": "buy", "qty": "1", "price": "120", "fee": "0", "exchange_ts_ms": 3_600_000 * 19, "role": "entry"},
    ]
    s = e.statistics(fills, "1000")
    assert s["summary"]["trades"] == 2 and s["summary"]["wins"] == 1
    assert s["summary"]["win_rate"] == 0.5
    assert s["summary"]["net_pnl"] == "5.8"            # +9.8 - 4
    assert s["summary"]["profit_factor"] == pytest.approx(9.8 / 4)
    assert s["summary"]["max_drawdown"] == "4"
    assert [p["equity"] for p in s["equity_curve"]] == ["1000", "1009.8", "1005.8"]
    long_trip, short_trip = s["trades"]
    assert (long_trip["side"], long_trip["entry_price"], long_trip["exit_price"], long_trip["session"]) == \
        ("long", "100", "110", "europe")
    assert (short_trip["side"], short_trip["net_pnl"], short_trip["session"], short_trip["exit_role"]) == \
        ("short", "-4", "us", "sl")
    assert s["per_symbol"]["BTCUSDT"]["net_pnl"] == "9.8"
    assert s["per_session"]["us"]["trades"] == 1
    assert s["open_positions"]["BTCUSDT"]["qty"] == "1"


def test_statistics_handles_a_flip_through_zero():
    fills = [
        {"id": 1, "symbol": "X", "side": "buy", "qty": "1", "price": "10", "fee": "0", "exchange_ts_ms": 1},
        {"id": 2, "symbol": "X", "side": "sell", "qty": "3", "price": "12", "fee": "0.3", "exchange_ts_ms": 2},
    ]
    s = e.statistics(fills, "100")
    [trip] = s["trades"]
    assert trip["gross_pnl"] == "2" and trip["fees"] == "0.1"
    assert s["open_positions"]["X"]["qty"] == "-2" and s["open_positions"]["X"]["side"] == "short"
