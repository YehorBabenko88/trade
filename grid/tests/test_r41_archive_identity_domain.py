import pytest
from grid.archive_stream_parser import iter_minute_aggregates
from grid.trade_archive_transform import normalize_archive_trade

def archive(tmp_path, rows):
    p=tmp_path/"trades.csv"
    p.write_text("timestamp,side,price,size,trade_id\n"+"\n".join(rows)+"\n")
    return str(p)

def test_missing_id(tmp_path):
    with pytest.raises(ValueError, match="missing source ID"):
        list(iter_minute_aggregates(archive(tmp_path,["1767225600,Buy,100,2,"]), "BTCUSDT", 1))

def test_conflicting_id(tmp_path):
    with pytest.raises(ValueError, match="conflicting archive trade ID"):
        list(iter_minute_aggregates(archive(tmp_path,["1767225600,Buy,100,2,a","1767225600,Buy,100,3,a"]), "BTCUSDT", 1))

def test_identical_replay(tmp_path):
    rows=list(iter_minute_aggregates(archive(tmp_path,["1767225600,Buy,100,2,a"]*2),"BTCUSDT",1))
    assert rows[0]["trade_count"]==1 and rows[0]["buy_volume"]==2

@pytest.mark.parametrize("price,size",[("100","-1"),("100","0"),("100","nan"),("inf","2"),("0","2")])
def test_domain(price,size):
    with pytest.raises(ValueError):
        normalize_archive_trade(dict(timestamp="1767225600",side="Buy",price=price,size=size,trade_id="a"))
