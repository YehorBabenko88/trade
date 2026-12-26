"""The header-resolved archive parser gives exactly the trades of the per-row dict parser."""
import gzip
import random

import pytest

from grid.archive_stream_parser import iter_archive_rows, iter_archive_trades, iter_minute_aggregates
from grid.trade_archive_transform import ZeroVolumeTrade, normalize_archive_trade

BYBIT = "timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional,RPI"


def reference(path):
    """What ``iter_minute_aggregates`` normalized before: one lower-cased dict per DictReader row."""
    out = []
    for raw in iter_archive_rows(str(path)):
        try:
            out.append(normalize_archive_trade(raw))
        except ZeroVolumeTrade:
            continue
    return out


def outcome(fn, path):
    try:
        return "ok", fn(path)
    except Exception as exc:                    # the same error, raised at the same row
        return type(exc), str(exc)


def write(tmp_path, text, name="day.csv.gz"):
    path = tmp_path / name
    with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
        f.write(text)
    return path


def test_a_busy_bybit_day_gives_the_same_trades_and_minutes(tmp_path):
    rnd = random.Random(5)
    rows, t = [BYBIT], 1767225600.0
    for i in range(20_000):
        t += rnd.choice((0, .0005, .013, 1.7))
        size = rnd.choice(("0.001", "0.25", "1.5", "0.0" if i % 997 == 0 else "3"))
        rows.append(f"{t:.4f},BTCUSDT,{rnd.choice(('Buy', 'Sell'))},{size},{60000 + rnd.randint(-500, 500) / 10},"
                    f"PlusTick,m-{i},1,1,1,0")
        if i % 500 == 0:
            rows.append(rows[-1])                       # the archive repeats a trade now and then
    path = write(tmp_path, "\ufeff" + "\n".join(rows) + "\n")
    assert list(iter_archive_trades(str(path))) == reference(path)
    fast = list(iter_minute_aggregates(str(path), "BTCUSDT", .1))
    assert len(fast) > 100 and repr(fast) == repr(list(_slow_minutes(path)))


def _slow_minutes(path):
    import grid.archive_stream_parser as p
    original = p.iter_archive_trades
    p.iter_archive_trades = reference
    try:
        yield from p.iter_minute_aggregates(str(path), "BTCUSDT", .1)
    finally:
        p.iter_archive_trades = original


@pytest.mark.parametrize("text", [
    # names in other cases, duplicates (the last one wins), the next name when a value is empty
    "Time,TIMESTAMP,Side,Price,Qty,Size,Trade_ID,trade_id\n,1767225600,buy,100,2,,x,y\n1767225601,,Sell,101,1,0,,z\n",
    "price,Price,timestamp,side,size,id\n1,100,1767225600000,Buy,1,a\n",
    "price,Price,price,timestamp,side,size,id\n1,2,3,1767225600,Buy,1,a\n",
    # blank lines, a short row (DictReader pads with None) and a long one (extra values)
    BYBIT + "\n\n1767225600.5,BTCUSDT,Buy,1,100,PlusTick,a,1,1,1,0\n\n1767225601,BTCUSDT,Sell,1,100\n",
    BYBIT + "\n1767225600.5,BTCUSDT,Buy,1,100,PlusTick,a,1,1,1,0,extra,more\n",
    # errors: no timestamp column, no side, bad price, no id, zero volume
    "side,price,size,id\nBuy,1,1,a\n",
    "timestamp,price,size,id\n1767225600,1,1,a\n",
    "timestamp,side,price,size,id\n1767225600,Buy,-1,1,a\n",
    "timestamp,side,price,size,id\n1767225600,Buy,1,1, \n",
    "timestamp,side,price,size,id\n1767225600,Buy,1,0,a\n1767225600,Sell,1,0.0,b\n",
    "", "\n", "\nBuy,1\n",
])
def test_unusual_files_give_the_same_trades_or_the_same_error(tmp_path, text):
    path = write(tmp_path, text)
    assert outcome(lambda p: list(iter_archive_trades(str(p))), path) == outcome(reference, path)
