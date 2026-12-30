"""One row of book features per minute of an archive day (math_research_methods.book_minutes)."""
import json
import zipfile

import pytest

from math_research_methods import book_features, book_minutes as bm
from .test_book_stream import DAY, synthetic_day

MIN = 60_000


def line(ts, bids, asks, kind="delta", u=1):
    return json.dumps({"topic": "orderbook.500.BTCUSDT", "type": kind, "ts": ts,
                       "data": {"s": "BTCUSDT", "b": bids, "a": asks, "u": u, "seq": 1}}).encode() + b"\n"


def as_dicts(rows):
    return [dict(zip(bm.COLUMNS, r)) for r in rows]


BIDS = [[f"{100_000 - i}", "0.1"] for i in range(1, 21)]
ASKS = [[f"{100_000 + i}", "0.1"] for i in range(1, 21)]


def test_minute_state_is_the_one_of_book_features():
    lines = synthetic_day(6_000)
    rows = as_dicts(bm.minute_rows(lines, DAY))
    want = {r["t"]: r for r in book_features.rows_from_archive_lines(lines)}
    assert len(rows) > 5
    for row in rows:
        for name in ("t", *bm.T.BOOK_FEATURE_FIELDS):
            assert row[name] == want[row["t"]].get(name), (row["t"], name)


def test_near_depth_and_spread_are_taken_every_ten_seconds():
    lines = [line(DAY + 1, BIDS, ASKS, "snapshot")]
    lines += [line(DAY + s * 1000, [["99999", "1" if s >= 30 else "0.1"]], []) for s in range(1, 62)]
    row = as_dicts(bm.minute_rows(lines, DAY))[0]
    assert row["samples"] >= 6
    base = sum((100_000 - i) * .1 for i in range(1, 21))
    assert row["near_bid_min"] == pytest.approx(base)
    assert base < row["near_bid_avg"] < base + 99_999 * .9
    assert row["spread_avg"] == pytest.approx(.2) and row["spread_max"] == pytest.approx(.2)


@pytest.mark.parametrize("reached,name", [(True, "eaten_bid"), (False, "pulled_bid")])
def test_a_lost_wall_is_eaten_or_pulled(reached, name):
    wall = [["99990", "50"]]
    lines = [line(DAY + 1, BIDS + wall, ASKS, "snapshot")]
    lines += [line(DAY + s * 1000, [], []) for s in range(1, 25)]
    # The wall goes; the best bid either falls to below it or stays where it was.
    gone = [["99990", "0"]] + ([[f"{100_000 - i}", "0"] for i in range(1, 10)] if reached else [])
    lines.append(line(DAY + 25_000, gone, []))
    lines += [line(DAY + s * 1000, [], []) for s in range(26, 62)]
    row = as_dicts(bm.minute_rows(lines, DAY))[0]
    lost = {k: row[k] for k in ("eaten_bid", "pulled_bid", "eaten_ask", "pulled_ask")}
    assert lost.pop(name) == pytest.approx(99_990 * 50)
    assert set(lost.values()) == {0.0}


def test_nothing_is_sampled_from_a_gap_until_the_next_snapshot():
    gap = 5 * MIN
    lines = [line(DAY + 1, BIDS, ASKS, "snapshot")] + [line(DAY + s * 1000, [], []) for s in range(1, 30)]
    first = bm.minute_rows(lines, DAY)
    assert len(first) == 1
    lines += [line(DAY + gap + s * 1000, [["99999", "9"]], []) for s in range(100)]
    assert bm.minute_rows(lines, DAY) == first
    lines.append(line(DAY + gap + 3 * MIN, BIDS, ASKS, "snapshot"))
    assert [r[0] for r in bm.minute_rows(lines, DAY)] == [first[0][0], DAY + gap + 3 * MIN]


def test_later_messages_do_not_change_earlier_minutes():
    lines = synthetic_day(6_000)
    whole, part = bm.minute_rows(lines, DAY), bm.minute_rows(lines[:3_000], DAY)
    assert len(part) > 3
    assert whole[:len(part) - 1] == part[:-1]


def test_a_day_is_read_from_its_zip(tmp_path):
    lines = synthetic_day(1_500)
    path = tmp_path / "d.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("d.data", b"".join(lines))
    assert bm.archive_minutes(path, DAY) == bm.minute_rows(lines, DAY)
    with pytest.raises(ValueError):
        bm.minute_rows([], DAY)


def test_a_pause_without_a_missed_update_keeps_the_book():
    lines = [line(DAY + 1, BIDS, ASKS, "snapshot", u=10)] + [line(DAY + s * 1000, [], [], u=10 + s) for s in range(1, 30)]
    later = lambda first: [line(DAY + 5 * MIN + s * 1000, [["99999", "9"]], [], u=first + s) for s in range(100)]          # noqa: E731
    assert [r[0] for r in bm.minute_rows(lines + later(40), DAY)] == [bm.minute_rows(lines, DAY)[0][0], DAY + 5 * MIN + 59_000, DAY + 5 * MIN + 99_000]
    assert len(bm.minute_rows(lines + later(41), DAY)) == 1
