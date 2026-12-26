"""Order-book / level sources, book.* and lvl.* nodes, level exits and the
order-book strategies through the experiment protocol.

Everything here runs on SYNTHETIC books with known properties: these tests
check the code (causality, entries, exits, refusals), not the market.
"""
import json
import math
import unittest

from math_research_methods import default_registry
from math_research_methods import typesys as T
from math_research_methods.book_features import (BookTracker, book_features_asof, check_rows,
                                                 rows_from_archive_lines, rows_from_binance_book_depth)
from math_research_methods.engine import run_method
from math_research_methods.inputs import build_sources
from math_research_methods.levels_source import footprint_asof, footprint_rows_from_trades, levels_asof
from math_backtest.research import book_strategies as bs
from math_backtest.research import experiment_protocol as ep
from math_backtest.research import strategy_spec as ss

T0 = 1_767_225_600_000
M = 60_000
STEP5 = 300_000


def at(name, inputs, **params):
    spec = default_registry().get(name)
    p = spec.resolve(params)
    return run_method(spec, inputs, p, [len(inputs[0]) - 1])[-1]


def row(mid, **kw):
    r = {f: None for f in T.BOOK_FEATURE_FIELDS}
    r.update(mid=mid, spread_bps=1.0, reach_bps=600.0, resolved=1.0)
    for b in T.BOOK_BANDS_BPS:
        r[f"bid_{b}"] = r[f"ask_{b}"] = 1e5 * b
    r.update(kw)
    return r


def level_set(*prices):
    return {"levels": tuple(sorted((p, "stored:test") for p in prices)), "poc": None, "vah": None, "val": None}


# ----------------------------------------------------------------- sources

class BookTrackerTest(unittest.TestCase):
    def lines(self, msgs):
        return [json.dumps({"type": k, "ts": ts, "data": {"b": b, "a": a}}) for k, ts, b, a in msgs]

    def test_wall_age_left_and_fate_from_archive_messages(self):
        bids = [["99.9", "1"], ["99.8", "1"], ["99.7", "50"], ["99.6", "1"], ["99.5", "1"]]
        asks = [["100.1", "1"], ["100.2", "1"], ["100.3", "1"], ["100.4", "1"]]
        msgs = [("snapshot", T0 + 1_000, bids, asks),
                ("delta", T0 + M + 1_000, [["99.7", "40"]], []),        # wall partly eaten, still a wall
                ("delta", T0 + 2 * M + 1_000, [["99.7", "0"]], []),     # wall gone
                ("delta", T0 + 3 * M + 1_000, [["99.9", "2"]], [])]
        # the archive sends changes about every 100 ms: fill the minutes with empty deltas
        beats = [("delta", T0 + 1_000 + k * 2_000, [], []) for k in range(1, 100)]
        msgs = sorted(msgs + beats, key=lambda m: m[1])
        rows = rows_from_archive_lines(self.lines(msgs))
        # one row per minute: the state after the minute's last message
        self.assertEqual([r["t"] for r in rows], [T0 + 59_000, T0 + 119_000, T0 + 179_000, T0 + 199_000])
        first, second, third = rows[:3]
        self.assertEqual(first["resolved"], 1.0)
        self.assertAlmostEqual(first["mid"], 100.0)
        self.assertAlmostEqual(first["wall_bid_bps"], 30.0, places=6)
        self.assertAlmostEqual(first["wall_bid_usd"], 99.7 * 50)
        self.assertEqual(first["wall_bid_age_s"], 0.0)
        self.assertIsNone(first["wall_ask_bps"])                       # no ask wall (all levels equal)
        self.assertAlmostEqual(second["wall_bid_age_s"], 60.0)
        self.assertAlmostEqual(second["wall_bid_left"], 0.8)
        self.assertAlmostEqual(second["wall_bid_prev_left"], 0.8)
        self.assertEqual(third["wall_bid_prev_price"], 99.7)
        self.assertEqual(third["wall_bid_prev_left"], 0.0)            # gone
        self.assertIsNone(third["wall_bid_bps"])
        # The recorded book reaches 50 bp on the bid side and 40 bp on the ask side.
        self.assertAlmostEqual(first["reach_bps"], 40.0, places=6)
        self.assertIsNotNone(first["bid_20"])
        self.assertIsNone(first["bid_100"])                            # beyond the recorded depth: unknown

    def test_a_gap_stops_sampling_until_the_next_snapshot(self):
        bids = [["99.9", "1"], ["99.8", "1"], ["99.7", "1"]]
        asks = [["100.1", "1"], ["100.2", "1"], ["100.3", "1"]]
        msgs = [("snapshot", T0 + 1_000, bids, asks), ("delta", T0 + 2_000, [], []),
                ("delta", T0 + 3 * M, [["99.9", "5"]], []),             # after a 3-minute gap: not trusted
                ("delta", T0 + 4 * M, [], []),
                ("snapshot", T0 + 5 * M, bids, asks), ("delta", T0 + 5 * M + 1_000, [], [])]
        rows = rows_from_archive_lines(self.lines(msgs))
        self.assertEqual([r["t"] for r in rows], [T0 + 2_000, T0 + 5 * M + 1_000])

    def test_delta_before_snapshot_and_older_messages_change_nothing(self):
        tr = BookTracker()
        tr.delta(T0, [[100, 1]], [[101, 1]])
        self.assertEqual(tr.finish(), [])
        tr.snapshot(T0 + 10, [[100, 1], [99, 1], [98, 1]], [[101, 1], [102, 1], [103, 1]])
        tr.snapshot(T0 + 5, [[1, 1]], [[2, 1]])                        # older: ignored
        rows = tr.finish()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["mid"], 100.5)

    def test_binance_book_depth_is_band_only(self):
        text = ("timestamp,percentage,depth,notional\n"
                "2026-08-21 00:00:06,-1.00,2,200\n2026-08-21 00:00:06,-0.20,1,100\n"
                "2026-08-21 00:00:06,0.20,1,50\n2026-08-21 00:00:06,1.00,2,300\n"
                "2026-08-21 00:00:36,-0.20,1,120\n2026-08-21 00:00:36,0.20,1,60\n")
        rows = rows_from_binance_book_depth(text)
        self.assertEqual(len(rows), 1)                                  # the minute's last record
        r = rows[0]
        self.assertEqual(r["t"], 1787270436000)
        self.assertEqual((r["bid_20"], r["ask_20"], r["resolved"]), (120.0, 60.0, 0.0))
        self.assertIsNone(r["wall_bid_bps"])
        self.assertEqual(check_rows(rows)[0]["bid_20"], 120.0)
        self.assertIsNone(at("book.wall_age", [[r]], side="bid"))     # walls need a resolved book
        self.assertAlmostEqual(at("book.imbalance", [[r]], band=20), (120 - 60) / 180)


class OrderbookMinuteTest(unittest.TestCase):
    def _row(self, minute, wall_qty=50.0, bid=100.0):
        from datetime import datetime, timezone
        bids = [[bid - 0.01 * k, wall_qty if k == 3 else 1.0] for k in range(20)]
        asks = [[bid + 0.01 + 0.01 * k, 1.0] for k in range(20)]
        return {"ts": datetime.fromtimestamp(minute * 60, timezone.utc), "snapshots": 600,
                "top_levels": json.dumps({"bids": bids, "asks": asks})}

    def test_rows_are_end_of_minute_books_and_a_gap_resets_wall_age(self):
        from math_research_methods.book_features import rows_from_orderbook_minute
        rows = rows_from_orderbook_minute([self._row(m) for m in (10, 11, 12, 15, 16)])
        self.assertEqual([r["t"] for r in rows], [m * 60_000 + 59_999 for m in (10, 11, 12, 15, 16)])
        self.assertTrue(all(r["resolved"] == 1.0 for r in rows))
        self.assertAlmostEqual(rows[0]["wall_bid_bps"], (100.005 - 99.97) / 100.005 * 1e4)
        self.assertEqual([r["wall_bid_age_s"] for r in rows], [0.0, 60.0, 120.0, 0.0, 60.0])
        self.assertIsNone(rows[0]["bid_100"])        # 20 levels do not reach 1 %: no band value
        check_rows(rows)
        # causal: the 1m bar opening at minute 11 closes at 12:00 and sees the
        # book at the end of minute 11 (age 60 s), never minute 12's (120 s)
        vals = book_features_asof([11 * 60_000, 12 * 60_000], 60_000, rows)
        self.assertEqual([v["wall_bid_age_s"] for v in vals], [60.0, 120.0])

    def test_unaligned_or_naive_timestamps_are_rejected(self):
        from datetime import datetime
        from math_research_methods.book_features import rows_from_orderbook_minute
        bad = self._row(10)
        bad["ts"] = 600_001
        with self.assertRaisesRegex(ValueError, "NOT_ALIGNED"):
            rows_from_orderbook_minute([bad])
        bad["ts"] = datetime(2026, 1, 1)
        with self.assertRaisesRegex(ValueError, "NAIVE"):
            rows_from_orderbook_minute([bad])


class CausalJoinTest(unittest.TestCase):
    def test_asof_uses_rows_strictly_before_the_close_and_honours_staleness(self):
        times = [T0, T0 + M, T0 + 2 * M, T0 + 3 * M, T0 + 10 * M]
        rows = [dict(row(100.0), t=T0 + M), dict(row(101.0), t=T0 + M + 59_999),
                dict(row(102.0), t=T0 + 3 * M + 1)]
        out = book_features_asof(times, M, rows)
        self.assertIsNone(out[0])                                       # stamped exactly at the close: next bar
        self.assertEqual(out[1]["mid"], 101.0)
        self.assertEqual(out[2]["mid"], 101.0)                          # 60 s old: still current
        self.assertEqual(out[3]["mid"], 102.0)
        self.assertIsNone(out[4])                                       # 7 minutes old: stale
        future = rows + [dict(row(999.0), t=T0 + 4 * M + 5)]
        self.assertEqual(book_features_asof(times[:4], M, future), out[:4])

    def test_levels_never_see_later_bars(self):
        n = 300
        t = [T0 + i * STEP5 for i in range(n)]
        c = [100 + 3 * math.sin(i / 9) + 0.01 * i for i in range(n)]
        o = [c[0]] + c[:-1]
        h = [max(a, b) + 0.2 + 1e-4 * i for i, (a, b) in enumerate(zip(o, c))]
        l = [min(a, b) - 0.2 - 1e-4 * i for i, (a, b) in enumerate(zip(o, c))]
        v = [1.0 + (i % 7) for i in range(n)]
        base = levels_asof(t, STEP5, o, h, l, c, v, pivot=3, refresh=6, profile_bars=60, max_levels=500)
        cut = 200
        c2 = c[:cut + 1] + [x * 1.3 for x in c[cut + 1:]]
        h2 = h[:cut + 1] + [x * 1.3 for x in h[cut + 1:]]
        l2 = l[:cut + 1] + [x * 0.7 for x in l[cut + 1:]]
        other = levels_asof(t, STEP5, o, h2, l2, c2, v, pivot=3, refresh=6, profile_bars=60, max_levels=500)
        self.assertEqual(base[:cut + 1], other[:cut + 1])
        # A pivot at bar j is known only from bar j + pivot on.
        j = next(j for j in range(10, n - 4) if h[j] == max(h[j - 3:j + 4]) and h[j - 3:j + 4].count(h[j]) == 1)
        has = lambda i: base[i] is not None and any(  # noqa: E731
            p == h[j] and k == "swing_high" for p, k in base[i]["levels"])
        self.assertFalse(has(j + 2))
        self.assertTrue(has(j + 3))

    def test_stored_levels_respect_availability_and_until(self):
        t = [T0 + i * STEP5 for i in range(30)]
        c = [100.0] * 30
        stored = [{"t": t[10] + STEP5, "price": 95.0, "kind": "x", "until": t[20] + STEP5}]
        out = levels_asof(t, STEP5, c, [x + 1 for x in c], [x - 1 for x in c], c, [1.0] * 30, stored=stored)
        has = lambda i: out[i] is not None and any(p == 95.0 for p, _ in out[i]["levels"])  # noqa: E731
        self.assertFalse(has(10))                                       # available exactly at the close: no
        self.assertTrue(has(11))
        self.assertTrue(has(20))
        self.assertFalse(has(21))

    def test_footprint_from_trades_sums_into_bars(self):
        trades = [(T0 + 1_000, 100.04, 1.0, "Buy"), (T0 + 61_000, 100.02, 2.0, "Sell"),
                  (T0 + 5 * M + 1, 101.0, 1.0, "Buy")]
        rows = footprint_rows_from_trades(trades, 0.1)
        fp = footprint_asof([T0, T0 + STEP5], STEP5, rows)
        self.assertEqual(len(fp[0]), 1)
        self.assertAlmostEqual(fp[0][0][1], 1.0)
        self.assertAlmostEqual(fp[0][0][2], 2.0)
        self.assertEqual(len(fp[1]), 1)

    def test_build_sources_offers_book_features_levels_and_footprint(self):
        hist = {"schema": "math.backtest.market-history.v1", "symbol": "BTCUSDT", "start_ms": T0,
                "end_ms": T0 + 99 * M,
                "candles_1m": [{"open_time": T0 + i * M, "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0,
                                "volume": 1.0} for i in range(100)]}
        feats = [dict(row(100.0), t=T0 + i * M + 30_000) for i in range(100)]
        built = build_sources(hist, "1m", T0 + 100 * M, book_features=feats,
                              footprint=[{"t": T0, "price": 100.0, "buy": 1.0, "sell": 2.0}])
        src = built["sources"]
        self.assertEqual(src[T.BOOK_FEATURES][1][0]["mid"], 100.0)
        self.assertIn(T.LEVEL_SET, src)
        self.assertEqual(src[T.FOOTPRINT_SERIES][1][0], ((100.0, 1.0, 2.0),))
        # a row after as_of is never used
        built = build_sources(hist, "1m", T0 + 50 * M, book_features=feats)
        self.assertEqual(len(built["times"]), 50)
        self.assertEqual(built["sources"][T.BOOK_FEATURES][1][-1]["mid"], 100.0)


# ----------------------------------------------------------------- signals

def bars(*ohlc):
    return [tuple(map(float, b)) for b in ohlc]


FLAT = [(100, 101, 99, 100)] * 3          # ATR(2) = 2


class SignalTest(unittest.TestCase):
    def test_density_bounce_needs_wall_level_confluence_retest_and_hold(self):
        ohlc = bars(*FLAT, (100, 100.5, 98.1, 99.5))                    # retested 98 zone, closed above
        lv = [level_set(98.0)] * 4
        wall = row(99.5, wall_bid_bps=(99.5 - 98.2) / 99.5 * 1e4, wall_bid_left=0.9, wall_bid_usd=1e6)
        book = [wall] * 4
        self.assertEqual(at("book.sig_density_bounce", [book, lv, ohlc], side="long", atr=2), 1.0)
        # the wall is mostly gone
        weak = dict(wall, wall_bid_left=0.3)
        self.assertEqual(at("book.sig_density_bounce", [[weak] * 4, lv, ohlc], side="long", atr=2), 0.0)
        # no level near the wall
        self.assertEqual(at("book.sig_density_bounce", [book, [level_set(90.0)] * 4, ohlc], side="long", atr=2), 0.0)
        # closed below the zone: no bounce
        broke = bars(*FLAT, (100, 100.5, 97.0, 97.5))
        self.assertEqual(at("book.sig_density_bounce", [book, lv, broke], side="long", atr=2), 0.0)
        # band-only book: not computable (None, never a fake 0)
        band = dict(row(99.5), resolved=0.0)
        self.assertIsNone(at("book.sig_density_bounce", [[band] * 4, lv, ohlc], side="long", atr=2))

    def test_breakout_after_the_wall_is_eaten(self):
        ohlc = bars(*FLAT, (100.5, 102.5, 100.4, 102.2))
        lv = [level_set(101.0)] * 4
        tape = [(5.0, 1.0, 10)] * 4
        eaten = row(102.2, wall_ask_prev_price=101.05, wall_ask_prev_left=0.1)
        book = [row(100.0)] * 3 + [eaten]
        self.assertEqual(at("book.sig_breakout_eaten", [book, tape, lv, ohlc], side="long", atr=2), 1.0)
        # wall still there (not eaten)
        kept = dict(eaten, wall_ask_prev_left=0.9)
        self.assertEqual(at("book.sig_breakout_eaten", [[row(100.0)] * 3 + [kept], tape, lv, ohlc],
                            side="long", atr=2), 0.0)
        # sellers dominate: not an aggressive breakout
        self.assertEqual(at("book.sig_breakout_eaten", [book, [(1.0, 5.0, 10)] * 4, lv, ohlc], side="long",
                            atr=2), 0.0)
        # band mode: near-mid ask liquidity fell by half
        b0, b1 = row(100.0), row(102.2)
        b1["ask_20"] = b0["ask_20"] * 0.4
        self.assertEqual(at("book.sig_breakout_eaten", [[b0] * 3 + [b1], tape, lv, ohlc], side="long",
                            liquidity="band", atr=2), 1.0)

    def test_false_breakout_after_the_wall_is_pulled_not_eaten(self):
        # short: closed above 101 two bars ago, back below now; the bid wall that carried it was pulled
        ohlc = bars((100, 100.6, 99.6, 100.2), (100.2, 100.7, 99.8, 100.4), (100.4, 101.8, 100.3, 101.5),
                    (101.5, 101.9, 101.0, 101.3), (101.3, 101.4, 100.1, 100.5))
        lv = [level_set(101.0)] * 5
        tape = [(2.0, 2.0, 10)] * 5
        pulled = row(100.5, wall_bid_prev_price=100.2, wall_bid_prev_left=0.0)   # low 100.1 < 100.2: reached
        book = [row(100.0)] * 4 + [pulled]
        args = dict(side="short", k=3, atr=2)
        self.assertEqual(at("book.sig_false_breakout", [book, tape, lv, ohlc], **args), 0.0)   # eaten, not pulled
        pulled = dict(pulled, wall_bid_prev_price=99.9)                                       # never reached
        book = [row(100.0)] * 4 + [pulled]
        self.assertEqual(at("book.sig_false_breakout", [book, tape, lv, ohlc], **args), 1.0)
        # no breakout before: nothing to fade
        calm = bars(*([(100, 100.6, 99.6, 100.2)] * 4), (100.2, 100.5, 100.0, 100.3))
        self.assertEqual(at("book.sig_false_breakout", [book, tape, lv, calm], **args), 0.0)

    def test_absorption_large_sell_delta_into_bids_price_unchanged(self):
        ohlc = bars(*FLAT, (100, 100.4, 99.4, 100.1))
        tape = [(1.0, 1.0, 10)] * 3 + [(1.0, 9.0, 10)]
        wall = row(100.1, wall_bid_bps=(100.1 - 99.5) / 100.1 * 1e4, wall_bid_left=0.95)
        book = [wall] * 4
        args = dict(side="long", window=4, delta_x=2.0, atr=2)
        self.assertEqual(at("book.sig_absorption", [book, tape, ohlc], **args), 1.0)
        moved = bars(*FLAT, (100, 100.4, 98.0, 98.5))                    # price fell: not absorbed
        self.assertEqual(at("book.sig_absorption", [book, tape, moved], **args), 0.0)
        thin = dict(wall, wall_bid_left=0.5)                              # the wall gave way
        self.assertEqual(at("book.sig_absorption", [[thin] * 4, tape, ohlc], **args), 0.0)

    def test_level_features(self):
        ohlc = bars(*FLAT, (100, 101, 98.5, 100.5))
        lv = [level_set(98.0, 103.0, 110.0)] * 4
        a = (2 + 2.5) / 2                                               # ATR(2): true ranges 2 and 2.5
        self.assertAlmostEqual(at("lvl.distance_atr", [lv, ohlc], side="below", atr=2), (100.5 - 98) / a)
        self.assertAlmostEqual(at("lvl.next_level_bps", [lv, ohlc], side="long", min_bps=0.0),
                               (103 / 100.5 - 1) * 1e4)
        # the first level that nets the floor: 103 is only 249 bp away, 110 qualifies
        self.assertAlmostEqual(at("lvl.next_level_bps", [lv, ohlc], side="long", min_bps=300.0),
                               (110 / 100.5 - 1) * 1e4)
        self.assertEqual(at("lvl.touch_reaction", [lv, ohlc], side="support", tol_atr=0.3, atr=2), 1.0)
        self.assertAlmostEqual(at("lvl.stop_behind_bps", [lv, ohlc], side="long", buffer_atr=0.5, atr=2),
                               (100.5 - (98 - 0.5 * a)) / 100.5 * 1e4)


# ----------------------------------------------------------------- protocol

COST = {"taker_fee_rate": 0.0006, "maker_fee_rate": 0.0002, "fallback_half_spread_bps": 1.0,
        "fallback_slippage_bps": 2.0, "funding": "none"}


def planted_market(cycles=60, wall=True, cycle=40):
    """5m bars: price falls from ~103 to a support at 100 (a bid density rests
    at 100.05 when ``wall``), retests it, then climbs to 103.2 and back. Stored
    levels 100 and 103 are known from the start. Returns (history, book rows,
    stored levels)."""
    S, R = 100.0, 103.0
    closes = []
    for _ in range(cycles):
        down = [R - (R - S - 0.3) * k / 19 for k in range(20)]          # 103 -> 100.3
        up = [S + 0.3 + (R + 0.2 - S - 0.3) * k / 19 for k in range(20)]  # 100.3 -> 103.2
        closes += down + up
    candles, prev = [], closes[0]
    book = []
    for b, c in enumerate(closes):
        o = prev
        lo = min(o, c) - 0.05
        if b % cycle == 19:
            lo = S + 0.02                                               # the retest of the density
        hi = max(o, c) + 0.05
        for m in range(5):
            t = T0 + (b * 5 + m) * M
            x0 = o + (c - o) * m / 5
            x1 = o + (c - o) * (m + 1) / 5
            candles.append({"open_time": t, "open": x0, "high": max(x0, x1) if m != 4 else hi,
                            "low": lo if m == 2 else min(x0, x1), "close": x1, "volume": 1.0})
            if wall:
                bps = (x1 - 100.05) / x1 * 1e4
                book.append(dict(row(x1, wall_bid_bps=bps if bps > 0 else None, wall_bid_left=1.0,
                                     wall_bid_usd=2e6, wall_bid_age_s=600.0), t=t + 45_000))
            else:
                book.append(dict(row(x1), t=t + 45_000))
        prev = c
    for cdl in candles:
        cdl["high"] = max(cdl["high"], cdl["open"], cdl["close"])
        cdl["low"] = min(cdl["low"], cdl["open"], cdl["close"])
    hist = {"schema": "math.backtest.market-history.v1", "symbol": "BTCUSDT", "start_ms": T0,
            "end_ms": T0 + (len(closes) * 5 - 1) * M, "candles_1m": candles}
    levels = [{"t": T0, "price": S, "kind": "support"}, {"t": T0, "price": R, "kind": "resistance"}]
    return hist, book, levels, len(closes)


def book_request(raw, hist, nb, **kw):
    out = {"schema": ep.REQUEST_SCHEMA, "spec": raw, "histories": [hist], "start_ms": T0,
           "end_ms": T0 + (nb - 1) * STEP5,
           "protocol": {"folds": 3, "min_trades": 5, "min_holdout_trades": 1, "bootstrap": 50, "min_train_bars": 120,
                        "ablations": False}}
    out.update(kw)
    return out


class ProtocolBookTest(unittest.TestCase):
    def test_spec_without_book_data_is_refused_not_run(self):
        hist, book, levels, nb = planted_market(cycles=12)
        raw = bs.strategy("density_bounce_level", "long", cost_model=COST)
        with self.assertRaisesRegex(ep.ProtocolError, "NO_BOOK_HISTORY"):
            ep.run_protocol(book_request(raw, hist, nb))
        raw = bs.strategy("breakout_eaten", "long", cost_model=COST)
        with self.assertRaisesRegex(ep.ProtocolError, "NO_TRADE_HISTORY"):
            ep.run_protocol(book_request(raw, hist, nb, book_features={"BTCUSDT": book}))

    def test_level_exits_are_exclusive_with_fixed_exits_and_floor_comes_from_exit_policy(self):
        raw = bs.strategy("density_bounce_level", "long", cost_model=COST)
        raw["exit"]["take_profit_bps"] = 150
        with self.assertRaisesRegex(ss.SpecError, "BAD_EXIT"):
            ss.normalize_spec(raw)
        # the level search starts at the exit_policy minimum-net TP (one formula)
        from math_backtest.research.exit_policy import ExitCosts, min_take_profit_price
        cost = dict(ss.DEFAULT_COST_MODEL, **COST)
        pe = 1 + (cost["fallback_half_spread_bps"] + cost["fallback_slippage_bps"]) / 1e4
        costs = ExitCosts(cost["taker_fee_rate"], cost["maker_fee_rate"], 0, 0, 0.0)   # funding "none"
        want = (min_take_profit_price("long", pe, costs, holding_ms=144 * 300_000) - 1) * 1e4
        self.assertAlmostEqual(bs.min_net_tp_bps(cost, "5m", 144), want, places=9)
        self.assertGreater(want, 100)

    def test_old_specs_keep_their_hash(self):
        raw = {"name": "t", "data": {"timeframe": "5m"}, "features": [{"id": "f0", "method": "momentum", "window": 8}],
               "entry": {"mode": "linear_forecast", "forecast": {"feature": "f0", "min_edge_bps": 0}}}
        doc = ss.normalize_spec(raw).document()
        self.assertEqual(set(doc["data"]["requires"]), {"candles", "book", "trades", "funding"})
        self.assertEqual(set(doc["exit"]), {"take_profit_bps", "stop_loss_bps", "max_holding_bars",
                                            "exit_on_signal_flip"})

    def test_density_bounce_enters_on_retest_and_takes_profit_only_at_a_level_net_of_costs(self):
        hist, book, levels, nb = planted_market()
        raw = bs.strategy("density_bounce_level", "long", cost_model=COST, max_holding_bars=40)
        res = ep.run_protocol(book_request(raw, hist, nb, book_features={"BTCUSDT": book},
                                           levels={"BTCUSDT": levels}))
        self.assertFalse(res["trading_authorized"])
        self.assertEqual(res["data_coverage"]["BTCUSDT"]["book"], 1.0)
        trades = res["trades_sample"]
        self.assertGreaterEqual(len(trades), 5)
        for t in trades:
            self.assertEqual(t["side"], "long")
            # entered right after the retest of the density at 100.05
            self.assertLess(t["entry_price"], 100.6)
        tps = [t for t in trades if t["exit_reason"] == "TP"]
        self.assertTrue(tps)
        for t in tps:
            # the take-profit is a known level at least the net floor away, and
            # the trade nets >= 1 % of its notional after fees, spread and slippage
            self.assertGreaterEqual(t["exit_price"] / t["entry_price"] - 1, 0.0111 - 0.0005)
            self.assertGreaterEqual(t["net_pnl"] / t["notional"], 0.01 - 1e-9)
        self.assertGreater(res["oos"]["net_pnl"], 0)

    def test_without_the_density_the_same_path_gives_no_entries(self):
        hist, book, levels, nb = planted_market(wall=False)
        raw = bs.strategy("density_bounce_level", "long", cost_model=COST, max_holding_bars=40)
        res = ep.run_protocol(book_request(raw, hist, nb, book_features={"BTCUSDT": book},
                                           levels={"BTCUSDT": levels}))
        self.assertEqual(res["oos"]["trades"], 0)
        self.assertEqual(res["verdict"], "INSUFFICIENT_DATA")

    def test_entries_whose_next_level_is_below_the_net_floor_are_skipped(self):
        hist, book, levels, nb = planted_market()
        # let the level search return levels far closer than the 1 % net floor:
        # the protocol must skip those entries (exit_policy TP_BELOW_MIN_NET),
        # never trade them with a TP lifted off the level or at breakeven
        raw = bs.strategy("density_bounce_level", "long", cost_model=COST, max_holding_bars=40)
        raw["features"][1]["chain"][0]["params"]["min_bps"] = 1.0
        spec, doc, protocol, datas, meta = ep.load_request(
            book_request(raw, hist, nb, book_features={"BTCUSDT": book}, levels={"BTCUSDT": levels}))
        d = datas[0]
        _, trades, flags = ep.simulate(doc, {"thresholds": [0.5], "forecast": None}, d, 30, len(d) - 1, 10_000.0,
                                       ep.regime_thresholds(datas, d.t[-1]))
        self.assertGreater(flags["skipped_TP_BELOW_MIN_NET"], 0)
        for t in trades:
            self.assertNotIn("tp_lifted_to_min_net", t)
            if t["exit_reason"] == "TP":
                self.assertGreaterEqual(t["net_pnl"] / t["entry_notional"], 0.01 - 1e-9)

if __name__ == "__main__":
    unittest.main()


class FundingCostOnlyTest(unittest.TestCase):
    def test_funding_required_only_for_costs_is_not_a_missing_input(self):
        # converters require funding for the funding cost; without stored
        # derivatives the cost falls back to the flagged assumption
        hist, _, _, nb = planted_market(cycles=12)
        raw = {"name": "t", "data": {"timeframe": "5m", "requires": {"funding": True}},
               "features": [{"id": "f0", "method": "momentum", "window": 8}],
               "entry": {"mode": "linear_forecast", "forecast": {"feature": "f0", "min_edge_bps": 0}},
               "exit": {"max_holding_bars": 1}, "cost_model": COST}
        ep.load_request(book_request(raw, hist, nb))
        raw["features"] = [{"id": "f0", "chain": [{"method": "deriv.funding_zscore", "params": {}}]}]
        with self.assertRaisesRegex(ep.ProtocolError, "NO_DERIVATIVES_HISTORY"):
            ep.load_request(book_request(raw, hist, nb))
