from datetime import datetime,timedelta,timezone
from grid.historical_levels import HistoricalLevelTracker,FIRST_CROSS,FALSE_BREAK,ACCEPTED_BREAK,RETEST_HOLD
from grid.book_velocity import BookVelocity

def test_first_cross_freezes_prebreak_features_then_false_break():
    t=HistoricalLevelTracker(accept_bars=2,false_break_bars=3)
    a=datetime(2026,1,1,tzinfo=timezone.utc)
    x=t.register("BTC","D","HIGH",a,100,"RESISTANCE")
    t.observe("BTC",a+timedelta(minutes=1),98,99.9,97,99.8,{"delta_ratio":.1})
    ev=t.observe("BTC",a+timedelta(minutes=2),99.8,102,99.7,101,{"delta_ratio":.5})
    cross=[e for e in ev if e[0]==FIRST_CROSS][0]
    assert cross[2]["pre_features"]["delta_ratio"]==.1
    ev=t.observe("BTC",a+timedelta(minutes=3),101,101.2,98.5,99,{"delta_ratio":-.4})
    assert any(e[0]==FALSE_BREAK for e in ev)

def test_accepted_break_and_retest_hold():
    t=HistoricalLevelTracker(accept_bars=2)
    a=datetime(2026,1,1,tzinfo=timezone.utc)
    t.register("BTC","W","HIGH",a,100,"RESISTANCE")
    t.observe("BTC",a+timedelta(minutes=1),99,101,98,99.5,{})
    t.observe("BTC",a+timedelta(minutes=2),99.5,102,99,101,{})
    t.observe("BTC",a+timedelta(minutes=3),101,103,100.5,102,{})
    ev=t.observe("BTC",a+timedelta(minutes=4),102,103,100.5,102,{})
    assert any(e[0]==ACCEPTED_BREAK for e in ev)
    ev=t.observe("BTC",a+timedelta(minutes=5),102,102.5,99.99,101,{})
    assert any(e[0]==RETEST_HOLD for e in ev)

def test_book_velocity_measures_changes_not_fake_consumption():
    v=BookVelocity()
    assert v.update("BTC",1000,{99:10},{101:10})["book_update_rate"] is None
    x=v.update("BTC",2000,{99:12},{101:5,102:4})
    assert x["book_update_rate"]==3
    assert x["book_add_rate"]==6
    assert x["book_cancel_rate"]==5
    assert x["book_consume_rate"] is None


def feed(tracker, rows, start=datetime(2026, 1, 1, tzinfo=timezone.utc)):
    out = []
    for i, (o, h, l, c) in enumerate(rows):
        out += [(i, e[0], e[2].get("direction")) for e in tracker.observe("BTC", start + timedelta(minutes=i), o, h, l, c, {})]
    return out


def tracked(price=100, kind="HIGH", side="RESISTANCE"):
    t = HistoricalLevelTracker()
    t.register("BTC", "1H", kind, datetime(2026, 1, 1, tzinfo=timezone.utc), price, side)
    return t


def test_bounce_is_recorded_once_per_visit():
    t = tracked()
    visit = [(99, 99, 99, 99), (99, 100, 99, 99.9), (99.9, 99.95, 99.8, 99.85), (99.85, 99.85, 99, 99)]
    assert feed(t, visit + visit[1:]) == [(1, "APPROACH", None), (3, "REJECTION", "DOWN"),
                                          (4, "APPROACH", None), (6, "REJECTION", "DOWN")]


def test_bounce_from_support_goes_up_and_a_near_miss_is_no_bounce():
    t = tracked(kind="LOW", side="SUPPORT")
    assert feed(t, [(101, 101, 101, 101), (101, 101, 100, 100.1), (100.1, 101, 100.1, 101)])[-1] == (2, "REJECTION", "UP")
    t = tracked()
    assert feed(t, [(99, 99, 99, 99), (99, 99.9, 99, 99.85), (99.85, 99.85, 99, 99)]) == [(1, "APPROACH", None)]


def test_level_that_held_a_false_break_is_watched_again():
    t = tracked()
    events = feed(t, [(99, 99, 99, 99), (99, 101, 99, 101), (101, 101, 99, 99),
                      (99, 101, 99, 101), (101, 102, 101, 102), (102, 102, 101, 102), (102, 102, 100, 101)])
    assert [e[1:] for e in events if e[1] != "APPROACH"] == [
        ("FIRST_CROSS", "UP"), ("FALSE_BREAK", "UP"), ("FIRST_CROSS", "UP"), ("ACCEPTED_BREAK", "UP"),
        ("RETEST_HOLD", "UP")]
    assert not t.levels["BTC"]  # finished levels are not scanned every minute


def test_cross_that_pauses_inside_the_buffer_is_seen():
    events = feed(tracked(), [(99, 99, 99, 99), (99, 100.01, 99, 100.01), (100.01, 101, 100, 101)])
    assert (2, "FIRST_CROSS", "UP") in events
