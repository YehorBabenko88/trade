"""Positions of other traders from what the exchanges publish."""
from strategy_audit import traders as T


def fill(t, side, sz, start, px, oid=None, crossed=True, fee=0.0, coin="BTC"):
    return {"coin": coin, "time": t, "tid": t, "oid": oid or t, "side": side, "sz": str(sz), "startPosition": str(start), "px": str(px), "fee": str(fee), "crossed": crossed}


def test_a_position_goes_from_flat_to_flat_and_keeps_its_adds():
    rows = [fill(1, "A", 1, 1, 90), fill(2, "B", 1, 0, 100, crossed=False), fill(3, "B", 1, 1, 90, fee=.19), fill(4, "B", 5, 0, 7, coin="ETH"), fill(5, "A", 1, 2, 100), fill(6, "A", 1, 1, 110)]
    (p,) = T.positions(rows)                                   # the first fill closes something opened earlier: unknown
    side, enter, leave, entry, out, usd, adds, maker, net, _ = p
    assert (side, enter, leave, entry, out, usd, adds, maker) == (1, 2, 6, 95, 105, 190, 1, .5)
    assert abs(net - ((105 / 95 - 1) - .001) * 1e4) < .01


def test_a_reversal_closes_one_position_and_opens_the_next():
    a, b = T.positions([fill(1, "B", 1, 0, 100), fill(2, "A", 3, 1, 110), fill(3, "B", 2, -2, 99)])
    assert (a[0], a[1], a[2], a[4]) == (1, 1, 2, 110) and (b[0], b[1], b[2], b[3], b[5]) == (-1, 2, 3, 110, 220)
    assert abs(b[8] - 1000) < 1e-6


def test_a_lead_position_is_read_without_its_leverage():
    p = T.lead_position({"posSide": "short", "subPos": "-5", "openAvgPx": "100", "closeAvgPx": "99", "lever": "2E+1", "openTime": "5", "closeTime": "9", "margin": "10", "pnlRatio": "0.18"})
    assert p[:6] == [-1, 5, 9, 100, 99, 200] and p[8] == 90 and p[9] == 20
    assert T.lead_position({"posSide": "net", "subPos": "-5", "openAvgPx": "1", "closeAvgPx": "1", "lever": "1", "openTime": "5", "closeTime": "9", "margin": "1", "pnlRatio": "0"})[0] == -1
    assert T.lead_position({"posSide": "net", "subPos": "5", "openAvgPx": "1", "closeAvgPx": "1", "lever": "1", "openTime": "5", "closeTime": "", "margin": "1", "pnlRatio": "0"}) is None


def test_accounts_are_drawn_from_winners_and_others_the_same_way_each_time():
    row = lambda k, value=20_000, vlm=2e6: {"ethAddress": f"0x{k}", "accountValue": str(value), "windowPerformances": [["allTime", {"pnl": str(k), "vlm": str(vlm)}]]}          # noqa: E731
    rows = [row(k) for k in range(5000)] + [row(9001, value=5), row(9002, vlm=1e12)]
    who = T.accounts(rows)
    assert who == T.accounts(rows[::-1]) and len(who) == 600 and "0x9001" not in who and "0x9002" not in who
    assert all((v["pnl"] >= 4500) == (v["group"] == "top") for v in who.values())


def test_positions_read_twice_are_kept_once():
    p = [1, 5, 9, 1., 1., 1., 0, None, 0., 1.]
    assert T.merge([p], [p, [1, 6, 9, 1., 1., 1., 0, None, 0., 1.]]) == [p, [1, 6, 9, 1., 1., 1., 0, None, 0., 1.]]
