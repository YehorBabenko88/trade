"""Pattern detectors on hand-built examples, positive and negative, and causality."""
import random
from datetime import datetime, timedelta, timezone

import pytest

from grid import pattern_library as pl
from grid.level_book import (BOUNCE, BREAKOUT, FALSE_BREAKOUT, RETEST, UNDECIDED, book_context,
                             classify_touch, level_touch_reaction, merge_zones, round_levels)
from grid.pattern_engine import PatternEngine

T0 = datetime(2024, 3, 1, tzinfo=timezone.utc)


def bar(o, h, l, c, buy=1.0, sell=1.0, **kw):
    return dict(open=o, high=h, low=l, close=c, buy_volume=buy, sell_volume=sell, delta=buy - sell, **kw)


def names(ps):
    return sorted((p.pattern, p.direction) for p in ps)


# --- candles -------------------------------------------------------------

def test_pin_bar_lower_wick_is_bullish_and_a_plain_bar_is_not():
    assert pl.pin_bar(bar(100, 100.5, 97, 100.3), 1.0).direction == 1
    assert pl.pin_bar(bar(100, 103, 99.8, 99.9), 1.0).direction == -1
    assert pl.pin_bar(bar(100, 101, 99, 100.8), 1.0) is None          # body dominates
    assert pl.pin_bar(bar(100, 100.05, 99.8, 100.04), 1.0) is None    # range < 0.5 ATR


def test_engulfing_needs_opposite_colour_and_a_covering_body():
    assert pl.engulfing(bar(100, 100.2, 99.4, 99.5), bar(99.4, 100.9, 99.3, 100.8), 1.0).direction == 1
    assert pl.engulfing(bar(99.5, 100.2, 99.4, 100), bar(100.1, 100.2, 99.0, 99.2), 1.0).direction == -1
    assert pl.engulfing(bar(99.5, 100.2, 99.4, 100), bar(99.4, 100.9, 99.3, 100.8), 1.0) is None   # same colour
    assert pl.engulfing(bar(100, 100.2, 99.0, 99.0), bar(99.4, 99.9, 99.3, 99.8), 1.0) is None     # too small


def test_inside_and_outside_bars():
    mother = bar(100, 102, 98, 101)
    assert pl.inside_bar(mother, bar(100, 101, 99, 100.5), 1.0).pattern == "inside_bar"
    assert pl.inside_bar(mother, bar(100, 102.5, 99, 100.5), 1.0) is None
    assert pl.outside_bar(bar(100, 101, 99.5, 100.5), bar(100, 101.5, 98.5, 101.2), 1.0).direction == 1
    assert pl.outside_bar(bar(100, 101, 99.5, 100.5), bar(100, 100.8, 98.5, 99), 1.0) is None


def test_three_bar_reversal_both_ways():
    up = pl.three_bar_reversal(bar(100, 100.5, 99, 99.2), bar(99.2, 99.4, 98, 98.5), bar(98.5, 101, 98.4, 100.8), 1.0)
    assert up.direction == 1 and up.price == 98
    dn = pl.three_bar_reversal(bar(100, 101, 99.5, 100.8), bar(100.8, 102, 100.6, 101.5), bar(101.5, 101.6, 99, 99.2), 1.0)
    assert dn.direction == -1
    assert pl.three_bar_reversal(bar(100, 100.5, 99, 99.2), bar(99.2, 99.4, 98, 98.5), bar(98.5, 100, 98.4, 99.9), 1.0) is None


def test_range_expansion_closes_at_the_end():
    assert pl.range_expansion(bar(100, 103, 99.9, 102.9), 1.0).direction == 1
    assert pl.range_expansion(bar(100, 103, 99.9, 101.5), 1.0) is None    # closes mid-range
    assert pl.range_expansion(bar(100, 101, 99.9, 100.9), 1.0) is None    # range < 2 ATR


# --- footprint -----------------------------------------------------------

def fp(rows):
    return [{"price": p, "buy_volume": b, "sell_volume": s} for p, b, s in rows]


def test_three_stacked_buy_imbalances_and_two_are_not_enough():
    # Buy at p vs sell at p - 1: 30/10, 40/10, 50/10 at 101..103.
    three = fp([(100, 5, 10), (101, 30, 10), (102, 40, 10), (103, 50, 10), (104, 5, 10)])
    ps = pl.stacked_imbalances(three)
    assert [(p.pattern, p.direction, p.features["levels"], p.features["low"]) for p in ps] == [
        ("stacked_imbalance", 1, 3, 101)]
    two = fp([(100, 5, 10), (101, 30, 10), (102, 40, 10), (103, 20, 10), (104, 5, 10)])
    assert pl.stacked_imbalances(two) == []


def test_stacked_sell_imbalances():
    # Sell at p vs buy at p + 1.
    rows = fp([(100, 10, 5), (101, 10, 40), (102, 10, 40), (103, 10, 40), (104, 10, 5)])
    ps = pl.stacked_imbalances(rows)
    assert [(p.direction, p.features["levels"], p.features["high"]) for p in ps] == [(-1, 3, 103)]


def test_absorption_at_the_low_without_continuation():
    b = bar(100, 100.5, 99, 100.4, buy=40, sell=60)
    foot = fp([(99, 2, 30), (99.25, 3, 20), (99.5, 5, 5), (100, 10, 3), (100.25, 10, 1), (100.5, 10, 1)])
    p = pl.absorption(b, foot, volume_z=3.0)
    assert p is not None and p.direction == 1 and p.price == 99
    assert pl.absorption(b, foot, volume_z=1.0) is None                          # ordinary volume
    assert pl.absorption(bar(100, 100.5, 99, 99.1), foot, volume_z=3.0) is None  # closed at the low


def test_unfinished_auction_and_exhaustion():
    foot = fp([(99, 0, 0.1), (99.5, 10, 10), (100, 10, 10), (100.5, 4, 3)])
    ps = {p.pattern: p for p in pl.auction_extremes(bar(100, 100.5, 99, 100), foot)}
    assert ps["unfinished_auction_high"].direction == 1
    assert ps["exhaustion_low"].direction == 1
    clean = fp([(99, 5, 0), (99.5, 10, 10), (100, 10, 10), (100.5, 5, 0)])
    assert pl.auction_extremes(bar(100, 100.5, 99, 100), clean) == []


def test_delta_divergence_new_high_on_falling_cvd():
    bars = [bar(100 + i * .1, 100.5 + i * .1, 99.5 + i * .1, 100 + i * .1, buy=10, sell=5) for i in range(10)]
    bars.append(bar(101, 103, 100.9, 101.5, buy=1, sell=30))
    d = pl.delta_divergence(bars)
    assert d is not None and d.direction == -1
    bars[-1] = bar(101, 103, 100.9, 101.5, buy=30, sell=1)
    assert pl.delta_divergence(bars) is None


def test_poc_at_extreme_and_migration():
    foot = fp([(99, 30, 30), (99.5, 2, 2), (100, 1, 1), (100.5, 1, 1)])
    assert pl.poc_at_extreme(bar(99.5, 100.5, 99, 100.3), foot).direction == 1
    mid = fp([(99, 1, 1), (99.5, 2, 2), (100, 30, 30), (100.5, 1, 1), (101, 1, 1)])
    assert pl.poc_at_extreme(bar(99.5, 101, 99, 100.3), mid) is None
    assert pl.poc_migration([1, 2, 3]).direction == 1
    assert pl.poc_migration([3, 2, 1]).direction == -1
    assert pl.poc_migration([1, 3, 2]) is None


def test_hvn_and_lvn_of_a_two_humped_profile():
    vols = [1, 2, 6, 20, 30, 20, 6, 1, 1, 1, 6, 20, 30, 20, 6, 2, 1]
    prof = fp([(100 + i, v / 2, v / 2) for i, v in enumerate(vols)])
    ps = pl.volume_nodes(prof)
    assert sorted(p.price for p in ps if p.pattern == "hvn") == [104, 112]
    assert [p.price for p in ps if p.pattern == "lvn"] == [108]
    flat = fp([(100 + i, 5, 5) for i in range(17)])
    assert pl.volume_nodes(flat) == []


# --- statistics ----------------------------------------------------------

def test_rolling_stats_score_against_earlier_values_only():
    r = pl.RollingStats(window=20, min_n=5)
    for x in [10, 11, 9, 10, 11, 9, 10]:
        r.update(x)
    out = r.update(30)
    assert out["mean"] == pytest.approx(10.0) and out["z"] > 10
    assert r.update(10)["mean"] > 10          # 30 entered the window only afterwards


def test_bar_statistics_and_vwap_bands():
    bars = [bar(100, 101, 99, 100, buy=5, sell=5, trade_count=10) for _ in range(20)]
    bars[-1] = bar(100, 101, 99, 100, buy=50, sell=5, trade_count=10)
    st = pl.bar_statistics(bars)
    assert st["volume"]["median"] == 10 and st["trade_size"]["value"] == 5.5
    v = pl.SessionVWAP()
    v.update(bar(100, 100, 100, 100, buy=1, sell=0), "d1")
    s = v.update(bar(102, 102, 102, 102, buy=1, sell=0), "d1")
    assert s["vwap"] == pytest.approx(101) and s["sigma"] == pytest.approx(1) and s["close_sigma"] == pytest.approx(1)
    assert v.update(bar(50, 50, 50, 50, buy=1, sell=0), "d2")["vwap"] == 50     # new session


# --- order book ----------------------------------------------------------

def book(ts_ms, bids, asks):
    return {"ts_ms": ts_ms, "bids": bids, "asks": asks}


def ladder(best_bid, n=15, qty=1.0, wall=None, step=1.0):
    """bids below best_bid, asks above best_bid+step; wall=(side, price, qty)."""
    bids = [(best_bid - i * step, qty) for i in range(n)]
    asks = [(best_bid + step + i * step, qty) for i in range(n)]
    if wall:
        side, price, q = wall
        rows = bids if side == "bid" else asks
        rows[:] = [(p, q if p == price else x) for p, x in rows]
    return bids, asks


def test_find_walls_uses_the_median_of_neighbours():
    bids, asks = ladder(100, wall=("bid", 95, 10))
    ws = pl.find_walls(book(0, bids, asks))
    assert [(w["side"], w["price"]) for w in ws] == [("bid", 95)]
    bids, asks = ladder(100, wall=("bid", 95, 3))
    assert pl.find_walls(book(0, bids, asks)) == []
    assert pl.book_imbalance(book(0, *ladder(100))) == 0


def _wall_run(end_qty_seq, tape_minutes):
    snaps = []
    for i, q in enumerate(end_qty_seq):
        bids, asks = ladder(100, wall=("bid", 95, q) if q else None)
        snaps.append(book(i * 1000, bids, asks))
    return pl.book_patterns(snaps, pl.FootprintTape(tape_minutes), include_active=False)


def test_pulled_wall_disappears_without_trades():
    ps = _wall_run([10] * 5 + [0], {0: fp([(95, 0, 0.5)])})
    assert ("pulled_wall", -1) in names(ps) and ("eaten_wall", -1) not in names(ps)


def test_eaten_wall_disappears_with_volume_at_its_price():
    ps = _wall_run([10] * 5 + [0], {0: fp([(95, 0, 9)])})
    assert ("eaten_wall", -1) in names(ps) and ("pulled_wall", -1) not in names(ps)


def test_iceberg_refills_and_trades_more_than_it_shows():
    ps = _wall_run([10, 10, 6, 10, 5, 10, 10, 0], {0: fp([(95, 0, 25)])})
    assert ("iceberg", 1) in names(ps)
    plain = _wall_run([10, 10, 10, 10, 0], {0: fp([(95, 0, 25)])})
    assert ("iceberg", 1) not in names(plain)


def test_liquidity_withdrawal_and_its_absence():
    full = [book(i * 1000, *ladder(100, n=15, qty=5)) for i in range(4)]
    thin = book(4000, *ladder(100, n=15, qty=1))
    ws = pl.liquidity_withdrawal(full + [thin], band_bps=200)
    assert {w["side"] for w in ws} == {"bid", "ask"}
    assert pl.liquidity_withdrawal(full, band_bps=200) == []


# --- causality -----------------------------------------------------------

def _random_minutes(seed, n, start=T0):
    rnd = random.Random(seed)
    p, out = 100.0, []
    for i in range(n):
        o = p
        p = max(1.0, p + rnd.gauss(0, 0.3))
        h, l = max(o, p) + abs(rnd.gauss(0, .2)), min(o, p) - abs(rnd.gauss(0, .2))
        levels = []
        for k in range(int(l * 4), int(h * 4) + 1):
            levels.append({"price": k / 4, "buy_volume": rnd.random() * 5, "sell_volume": rnd.random() * 5})
        b = sum(x["buy_volume"] for x in levels); s = sum(x["sell_volume"] for x in levels)
        out.append({"symbol": "X", "ts": start + timedelta(minutes=i), "open": o, "high": h, "low": l, "close": p,
                    "buy_volume": b, "sell_volume": s, "delta": b - s, "trade_count": 10, "levels": levels})
    return out


def _events(rows):
    e = PatternEngine()
    out = []
    for r in rows:
        out += [(x["tf"], x["ts"], x["known_at"], x["pattern"]) for x in e.on_minute(r)]
    return out


def test_engine_past_does_not_change_when_the_future_does():
    base = _random_minutes(1, 3 * 1440)
    cut = 2 * 1440 + 37
    other = base[:cut] + _random_minutes(2, 3 * 1440 - cut, start=base[cut]["ts"])
    known = base[cut]["ts"]                     # the minute ``cut`` has not closed yet
    a = [x for x in _events(base) if x[2] <= known]
    b = [x for x in _events(other) if x[2] <= known]
    assert a == b and len(a) > 100
    # Every timeframe produced something and nothing is known before its bar ends.
    assert {x[0] for x in a} >= {"1m", "5m", "15m", "1h", "4h", "1d"}
    assert all(x[2] > x[1] for x in _events(base))
    assert any(x[3].pattern == "stacked_imbalance" for x in a)


def test_book_patterns_past_does_not_change_when_the_future_does():
    rnd = random.Random(3)
    snaps = []
    for i in range(300):
        q = 10 if (i // 20) % 2 == 0 else 0
        bids, asks = ladder(100, wall=("bid", 95, q) if q else None, qty=1 + rnd.random())
        snaps.append(book(i * 1000, bids, asks))
    tape = pl.FootprintTape({0: fp([(95, 1, 1)]), 60_000: fp([(95, 3, 3)])})
    cut = 150
    alt = snaps[:cut] + [book(s["ts_ms"], *ladder(100, qty=9)) for s in snaps[cut:]]
    t = snaps[cut - 1]["ts_ms"]

    def past(xs):
        return [(p.pattern, p.direction, p.features.get("ts_ms"))
                for p in pl.book_patterns(xs, tape, include_active=False)
                if p.pattern != "book_imbalance" and p.features.get("ts_ms", 0) <= t]
    assert past(snaps) == past(alt) and past(snaps)


# --- levels and the book -------------------------------------------------

def mb(i, o, h, l, c, delta=0.0):
    return {"ts": T0 + timedelta(minutes=i), "open": o, "high": h, "low": l, "close": c,
            "buy_volume": max(delta, 0) + 1, "sell_volume": max(-delta, 0) + 1, "delta": delta}


def test_classify_touch_outcomes():
    lvl = 100.0
    kw = dict(buffer=0.02, bounce_distance=0.5)
    bounce = [mb(i, 100.1, 100.3, 100.0, 100.2 + i * .2) for i in range(5)]
    assert classify_touch(lvl, 1, bounce, **kw)[0] == BOUNCE
    brk = [mb(0, 100, 100.1, 99.7, 99.8), mb(1, 99.8, 99.9, 99.5, 99.6)] + \
        [mb(i, 99.6, 99.7, 99.4, 99.5) for i in range(2, 6)]
    assert classify_touch(lvl, 1, brk, **kw)[:3:2] == (BREAKOUT, -1)
    false = [mb(0, 100, 100.1, 99.7, 99.8), mb(1, 99.8, 100.4, 99.8, 100.3)]
    assert classify_touch(lvl, 1, false, **kw)[0] == FALSE_BREAKOUT
    retest = brk[:2] + [mb(2, 99.6, 99.6, 99.2, 99.3), mb(3, 99.3, 100.0, 99.3, 99.9)]
    assert classify_touch(lvl, 1, retest, **kw)[:3:2] == (RETEST, -1)
    assert classify_touch(lvl, 1, [mb(0, 100, 100.1, 99.99, 100.05)], **kw)[0] == UNDECIDED


def test_level_touch_reaction_reads_only_the_book_before_the_touch():
    touch = T0 + timedelta(minutes=10)
    bars = [mb(i, 101, 101.2, 100.8, 101 - (i - 5) * 0.1 if i > 5 else 101) for i in range(11)]
    bars += [mb(11 + i, 100.2, 100.5 + i * .3, 100.1, 100.5 + i * .3, delta=5) for i in range(10)]
    t_ms = int(touch.timestamp() * 1000)
    snaps = [book(t_ms - 5000 + i * 1000, *ladder(100.5, wall=("bid", 100.0, 20), step=0.5)) for i in range(6)]
    later = [book(t_ms + 1000, *ladder(100.5, step=0.5))]          # after the touch: ignored
    r = level_touch_reaction(100.0, 1, touch, bars, snaps + later)
    assert r["outcome"] == BOUNCE and r["direction"] == 1
    assert r["book"]["snapshots"] == 6
    assert [(w["side"], w["price"], w["end"]) for w in r["book"]["walls"]] == [("bid", 100.0, "active")]
    assert r["delta_after"] == 25
    assert level_touch_reaction(100.0, 1, touch, bars, later)["book"] is None


def test_book_context_depth_near_the_level():
    s = [book(0, [(100, 2), (99.9, 3)], [(100.1, 1)]), book(1000, [(100, 5), (99.9, 3)], [(100.1, 1)])]
    c = book_context(s, 100.0, band_bps=15)
    assert c["bid_depth"] == 8 and c["bid_depth_change"] == 3 and c["ask_depth"] == 1


def test_merge_zones_counts_timeframes_and_sources():
    levels = [{"price": 100.0, "source": "htf", "tf": "1H"}, {"price": 100.05, "source": "swing", "tf": "15m"},
              {"price": 100.02, "source": "poc", "tf": "1d_profile"}, {"price": 105, "source": "htf", "tf": "4H"}]
    z = merge_zones(levels, tolerance_bps=10)
    assert z[0]["timeframes"] == ["15m", "1H", "1d_profile"] and z[0]["score"] == 3 + 1.0 + 0.5
    assert len(z) == 2
    assert {x["price"] for x in round_levels(63_420)} >= {63_000, 64_000, 63_500}


def test_archive_book_windows_samples_the_book_as_it_stood():
    from grid.level_book import archive_book_windows
    import json as _json
    lines = [_json.dumps({"type": "snapshot", "ts": 1000, "data": {"b": [["99", "1"], ["98", "2"]], "a": [["101", "1"]]}}),
             _json.dumps({"type": "delta", "ts": 1500, "data": {"b": [["99", "5"]], "a": []}}),
             _json.dumps({"type": "delta", "ts": 2100, "data": {"b": [["98", "0"]], "a": [["100", "3"]]}}),
             _json.dumps({"type": "delta", "ts": 9000, "data": {"b": [["97", "9"]], "a": []}})]
    out = archive_book_windows(lines, [(1000, 2500), (2000, 3000)])
    assert [s["ts_ms"] for s in out[0]] == [1000, 2100]          # one per second
    assert out[0][0]["bids"] == [(99.0, 1.0), (98.0, 2.0)]       # before the later delta
    assert out[1][0]["bids"] == [(99.0, 5.0)] and out[1][0]["asks"] == [(100.0, 3.0), (101.0, 1.0)]
    # A delta before the first snapshot is ignored; a message after the windows stops the replay.
    assert archive_book_windows([lines[1]] + lines, [(1000, 1000)])[0][0]["bids"] == [(99.0, 1.0), (98.0, 2.0)]
