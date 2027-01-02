"""The observer must find what is impossible and leave alone what is only unlucky."""
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from strategy_audit import observer as O

T0 = datetime(2024, 1, 1, tzinfo=timezone.utc)


def prices(closes, funding=None):
    c = np.array(closes, "f8")
    o = np.r_[c[0], c[:-1]]
    t = int(T0.timestamp() * 1000) + np.arange(len(c)) * O.MIN
    return O.Prices({"t": t, "o": o, "h": np.maximum(o, c) + 5, "l": np.minimum(o, c) - 5, "c": c, "funding": np.zeros(len(c)) if funding is None else np.array(funding, "f8")})


P = prices([10000, 10000, 10050, 10100, 10150, 10200, 10200, 10200])


def trade(a=1, b=4, side="LONG", px=10000., tp=None, sl=None, out=10150., reason="TIME", fees=.11, gross=None, usd=100., variant="X"):
    gross = usd * (1 if side == "LONG" else -1) * (out / px - 1) if gross is None else gross
    return (variant, 1, side, T0 + timedelta(minutes=a), px, usd, tp, sl, T0 + timedelta(minutes=b), out, reason, gross, fees, gross - fees)


def test_a_possible_trade_has_no_faults():
    assert O.faults(P, trade()) == [] and O.faults(P, trade(tp=10150., sl=9900., reason="TP")) == []


@pytest.mark.parametrize("fault,row,signal", [
    ("order", trade(a=4, b=1), None), ("future", trade(), int(T0.timestamp() * 1000) + 61_000), ("minute", trade(b=500), None), ("entry", trade(px=9900.), None),
    ("exit", trade(out=10400.), None), ("exit", trade(tp=10400., out=10400., reason="TP"), None), ("sides", trade(tp=9900.), None), ("sides", trade(sl=10100., out=10150., reason="SL"), None),
    ("passed", trade(a=1, b=6, tp=10050., out=10200.), None), ("result", trade(gross=5.), None), ("costs", trade(fees=0.), None), ("costs", trade(fees=2.), None)])
def test_each_fault_is_found(fault, row, signal):
    assert fault in O.faults(P, row, signal)


def test_a_stop_that_was_passed_and_not_taken_is_found():
    p = prices([10000, 10000, 9900, 9700, 9900, 9800, 9800, 9800])
    assert "passed" in O.faults(p, trade(a=1, b=6, sl=9800., out=9800., reason="SL"))
    assert O.faults(p, trade(a=1, b=2, sl=9900., out=9900., reason="SL")) == []


def test_a_price_worse_than_the_market_is_allowed_and_a_better_one_is_not():
    p = prices([10000, 9950, 9950, 9950, 9950])
    assert O.faults(p, trade(a=2, b=3, px=9990., out=9950.)) == []               # bought above the market: only expensive
    assert "entry" in O.faults(p, trade(a=2, b=3, px=9900., out=9950.))


def test_funding_is_counted_by_itself():
    p = prices([10000] * 8, [0, 0, 0, .01, 0, 0, 0, 0])
    assert "costs" in O.faults(p, trade(a=1, b=6, out=10000.), funded=True) and O.faults(p, trade(a=1, b=6, out=10000.), funded=False) == [] and O.faults(p, trade(a=1, b=6, out=10000., fees=1.11)) == []
    assert O.faults(p, trade(a=1, b=6, side="SHORT", out=10000., fees=-.89)) == []


def test_a_liquidation_needs_its_price_and_loses_the_margin():
    p = prices([10000, 10000, 9500, 9040, 9040, 9040])
    assert O.faults(p, trade(a=1, b=3, sl=9050., out=9000., reason="LIQ")) == []
    assert "exit" in O.faults(p, trade(a=1, b=2, sl=9050., out=9000., reason="LIQ"))


def test_minutes_are_compared_with_the_exchange():
    ours = {0: (1200., 2000., 1000., 1500., 10.), 1: (1200., 2000., 1000., 1500., 10.), 2: (1200., 2000., 1000., 1500., 10.)}
    assert O.same_minutes(ours, {0: ours[0], 1: (1200., 2010., 1000., 1500., 10.)}) == [1, 2]


def test_too_many_visits_wait_and_go_on(monkeypatch):
    import io
    import json
    answers = [{"retCode": 10006, "retMsg": "Too many visits"}, {"retCode": 0, "result": {"list": [["60000", "1", "2", "1", "2", "5", "9"]]}}]
    monkeypatch.setattr(O.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(answers.pop(0)).encode()))
    waits = []
    assert O.klines("X", 60_000, 120_000, waits.append) == {60_000: (1., 2., 1., 2., 5.)} and 10 in waits


def test_a_half_taken_earlier_needs_a_price_that_was_there():
    p = prices([10000, 10000, 10100, 10000, 10000, 10000])
    r = lambda gross: trade(a=1, b=4, out=10000., gross=gross)          # noqa: E731
    assert "result" in O.faults(p, r(.5)) and O.faults(p, r(.5), half=True) == [] and "result" in O.faults(p, r(1.5), half=True)


def test_a_trade_at_the_border_of_two_minutes_may_be_in_either():
    a, b = (1200., 2000., 1000., 1500., 18.096), (1200., 2000., 1000., 1500., 37.646)
    moved = {0: (*a[:4], 17.954), O.MIN: (*b[:4], 37.788)}
    assert O.same_minutes(moved, {0: a, O.MIN: b}) == []
    assert O.same_minutes({0: (*a[:4], 17.954), O.MIN: b}, {0: a, O.MIN: b}) == [0]


def test_a_pair_may_move_its_exits_only_after_its_first_leg():
    row = trade(a=1, b=6, tp=10050., out=10200.)                                 # ran over its target in minute 2
    at = lambda k: int(T0.timestamp() * 1000) + k * O.MIN                        # noqa: E731
    assert "passed" in O.faults(P, row) and O.faults(P, row, free_ms=at(2)) == []
    assert "passed" in O.faults(P, row, free_ms=at(5))


def leg(side, out, gross=None, a=1, b=4):
    at = lambda k: int(T0.timestamp() * 1000) + k * O.MIN                        # noqa: E731
    gross = side * (out / 10000 - 1) if gross is None else gross
    return {"side": side, "enter_ms": at(a), "price": 10000., "leave_ms": at(b), "exit": out, "why": "TIME", "gross": gross, "net": gross - .0011, "tp": None, "sl": None}


def test_the_legs_of_a_pair_must_be_possible_and_give_the_row():
    legs = [leg(1, 10150.), leg(-1, 10100., b=3)]
    row = trade(out=10150., gross=100 * sum(g["gross"] for g in legs), fees=.22)
    told = {"legs": legs, "signal_ms": None}
    assert O.judge_row(P, ("auto_search", "1.0"), row, told) == []
    assert "result" in O.judge_row(P, ("auto_search", "1.0"), trade(out=10150.), told)
    assert "exit" in O.judge_row(P, ("auto_search", "1.0"), row, {"legs": [leg(1, 10900., gross=legs[0]["gross"]), legs[1]]})
    assert "costs" in O.judge_row(P, ("auto_search", "1.0"), (*row[:12], 0., row[11]), told)


def test_a_quarrel_of_the_exchange_with_itself_is_not_our_fault():
    ours = {0: (5., 10., 4., 6., 2.), O.MIN: (6., 9., 5., 7., 1.)}
    asked = []

    def file(symbol, day, whole={0: (10., 4., 2.), O.MIN: (9., 5., 1.)}):
        asked.append(day)
        return whole
    known = {}
    assert O.told_apart(ours, "BTCUSDT", "2021-02-06", [0, O.MIN], known, file) == [] and known == {"2021-02-06": 2}
    assert O.told_apart(ours, "BTCUSDT", "2021-02-06", [0, O.MIN], known, file) == [] and len(asked) == 1      # remembered
    missed = lambda symbol, day: {0: (10., 4., 2.5), O.MIN: (9., 5., 1.)}       # noqa: E731
    assert O.told_apart(ours, "BTCUSDT", "2021-02-07", [0, O.MIN], known, missed) == [0] and "2021-02-07" not in known

    def silent(symbol, day):
        raise OSError
    assert O.told_apart(ours, "BTCUSDT", "2021-02-08", [0], known, silent) == [0]


def test_only_a_trade_cut_at_the_horizon_may_keep_the_fee_of_its_real_exit():
    n = 30 * 1440 + 3
    flat = O.Prices({"t": np.arange(n) * O.MIN + int(T0.timestamp() * 1000), **{k: np.full(n, 10000.) for k in "ohlc"}})
    row = lambda b: trade(a=1, b=b, out=10000., fees=.40)                        # noqa: E731
    told = {"source": "level_situations"}
    assert O.judge_row(flat, ("auto_search", "1.0"), row(1 + 30 * 1440), told) == []
    assert "costs" in O.judge_row(flat, ("auto_search", "1.0"), row(30 * 1440), told)
    assert "costs" in O.judge_row(flat, ("level_situations", "1.0"), row(1 + 30 * 1440), None)


def test_an_entry_dearer_than_the_market_is_allowed_up_to_a_bound():
    m = {"t": np.arange(6) * O.MIN + int(T0.timestamp() * 1000), "o": np.array([10000., 10000., 10000., 9700., 9700., 9700.]), "h": np.array([10000., 10000., 10000., 9700., 9700., 9700.]),
         "l": np.array([10000., 10000., 9700., 9700., 9700., 9700.]), "c": np.array([10000., 10000., 9700., 9700., 9700., 9700.])}
    wild = O.Prices(m)                                                           # minute 2 fell by three per cent
    bought = lambda px: "entry" in O.faults(wild, (*trade(a=2, b=4)[:4], px, *trade(a=2, b=4)[5:]))             # noqa: E731
    assert not bought(10100.) and bought(10300.) and bought(9500.)


def test_a_trade_after_the_copy_of_the_minutes_waits():
    last = datetime.fromtimestamp(P.t[-1] / 1000, timezone.utc)
    assert P.knows(last) and not P.knows(last + timedelta(minutes=1))


def test_a_chosen_trade_is_judged_by_the_rules_of_its_own_journal():
    row = trade(a=1, b=6, tp=10050., out=10200.)
    assert "passed" in O.judge_row(P, ("winners_losers", "1.0"), row, {"source": "level_situations"})
    assert O.judge_row(P, ("winners_losers", "1.0"), row, {"source": "grid_baskets"}) == []
    told = {"source": "level_situations", "source_variant": "SIT_X"}                # its entry, but the stop moved: judged as a moved one
    assert O.judge_row(P, ("moving_exits", "1.0"), row, told) == []
    assert O.judge_row(P, ("learned_filter", "1.0"), ("SIT1_LEARNED_MOVING", *row[1:]), told) == []
    assert "passed" in O.judge_row(P, ("learned_filter", "1.0"), ("SIT1_LEARNED", *row[1:]), told)


class Parts:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, *_):
        return self

    def fetchall(self):
        return self.rows


def test_a_record_is_compared_with_the_part_it_speaks_of():
    told = lambda n, x: {"trades": n, "net_bps": x}                              # noqa: E731
    look = lambda rows, a, b: O.of_parts(Parts(rows), ("winners_losers", "1.0"), "X", "A", a, b)        # noqa: E731
    assert look([("whole_history", 308, -.44, 90), ("between", 18, 5, 90), ("holdout", 127, -6., 90)], told(308, -.44), told(127, -6.)) == []
    assert look([("whole_history", 308, -2.44, 90)], told(308, -.44), {"trades": 0}) and look([("whole_history", 300, -.44, 90)], told(308, -.44), None)
    assert look([("whole_history", 796, -3.76, 90), ("holdout", 204, 1., 90)], told(1542, -.93), told(400, 0.)) == []                 # a thousand of them: chance
    assert look([("whole_history", 796, -30., 90), ("holdout", 204, 1., 90)], told(1542, -.93), told(400, 0.))
    assert look([], told(5, 1.), None) is None


def test_a_chosen_trade_is_read_from_its_origin():
    class Con:
        def __init__(self, row, told):
            self.answers = [row, told]

        def execute(self, *_):
            self.now = self.answers.pop(0)
            return self

        def fetchone(self):
            return self.now

        def fetchall(self):
            return self.now

    p = prices([10000, 10000, 10100, 10000, 10000, 10000])
    mean, real = trade(a=1, b=4, out=10050., gross=.5), trade(a=1, b=4, out=10000., gross=.5)             # half at 10100, half at 10000
    told = {"source": "flow_scalp", "source_version": "1.0", "source_id": "7", "source_variant": "X"}
    assert "exit" in O.judge_row(p, ("learned_filter", "1.0"), mean, told)
    assert O.by_origin(Con(real, [(7, {"setting": "a/half"})]), p, "B", mean, told) == []
    assert "result" in O.by_origin(Con(real, [(7, {"setting": "a/whole"})]), p, "B", mean, told)
    assert O.by_origin(Con(trade(a=1, b=3, out=10000., gross=.5), []), p, "B", mean, told) is None        # another trade excuses nothing
    assert O.by_origin(Con(None, []), p, "B", mean, told) is None and O.by_origin(None, p, "B", mean, {}) is None
