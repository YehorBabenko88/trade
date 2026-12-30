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
