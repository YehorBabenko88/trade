from datetime import datetime,timezone
import math

class ZeroVolumeTrade(ValueError):
    """Bybit's 2020 archives round a few tiny trades down to size 0.0."""

def normalize_archive_trade(row):
    """Normalize common Bybit public-trade archive columns without inventing missing fields."""
    lower={str(k).lower():v for k,v in row.items()}
    ts=lower.get("timestamp") or lower.get("time") or lower.get("trade_time")
    if ts is None:raise ValueError("archive trade missing timestamp")
    x=float(ts)
    if x>1e14:x/=1e6
    elif x>1e11:x/=1e3
    side=str(lower.get("side") or lower.get("taker_side") or "").capitalize()
    if side not in ("Buy","Sell"):raise ValueError("archive trade missing taker side")
    price=float(lower.get("price"));size=float(lower.get("size") or lower.get("qty") or lower.get("quantity"))
    if size == 0 and math.isfinite(price) and price > 0:
        raise ZeroVolumeTrade("archive trade without volume")
    if not math.isfinite(price) or price <= 0 or not math.isfinite(size) or size <= 0:
        raise ValueError("invalid archive trade price or volume")
    trade_id=str(lower.get("trade_id") or lower.get("trdmatchid") or lower.get("execid") or lower.get("id") or "").strip()
    if not trade_id:
        raise ValueError("archive trade missing source ID")
    return {"ts":datetime.fromtimestamp(x,timezone.utc),"price":price,"size":size,
            "side":side,"trade_id":trade_id}

def trade_normalizer(header):
    """``normalize_archive_trade`` for rows given as lists under ``header``.

    The column lookup of ``normalize_archive_trade`` (lower-cased names, the
    last duplicate wins, the next name when a value is empty) is resolved once;
    the result is the same dict, and the same errors, for every row as long as
    the row has one value per column."""
    column={}
    for i,k in enumerate(header):column[k]=i      # the row dict of csv.DictReader: the last duplicate wins
    index={str(k).lower():i for k,i in column.items()}

    def first(*names):
        # ``a or b or c`` of dict.get(): the first non-empty value, else the last one.
        return tuple(index.get(n) for n in names)
    ts_at,side_at,size_at,id_at=(first("timestamp","time","trade_time"),first("side","taker_side"),
                                 first("size","qty","quantity"),first("trade_id","trdmatchid","execid","id"))
    price_at=index.get("price")

    def pick(row,at):
        v=None
        for i in at:
            v=None if i is None else row[i]
            if v:return v
        return v

    def normalize(row):
        ts=pick(row,ts_at)
        if ts is None:raise ValueError("archive trade missing timestamp")
        x=float(ts)
        if x>1e14:x/=1e6
        elif x>1e11:x/=1e3
        side=str(pick(row,side_at) or "").capitalize()
        if side not in ("Buy","Sell"):raise ValueError("archive trade missing taker side")
        price=float(None if price_at is None else row[price_at]);size=float(pick(row,size_at))
        if size == 0 and math.isfinite(price) and price > 0:
            raise ZeroVolumeTrade("archive trade without volume")
        if not math.isfinite(price) or price <= 0 or not math.isfinite(size) or size <= 0:
            raise ValueError("invalid archive trade price or volume")
        trade_id=str(pick(row,id_at) or "").strip()
        if not trade_id:
            raise ValueError("archive trade missing source ID")
        return {"ts":datetime.fromtimestamp(x,timezone.utc),"price":price,"size":size,
                "side":side,"trade_id":trade_id}
    return normalize

def aggregate_minute(symbol,trades,tick_size):
    if not math.isfinite(float(tick_size)) or float(tick_size) <= 0:
        raise ValueError("invalid tick size")
    buckets={}
    for t in trades:
        ts=t["ts"].replace(second=0,microsecond=0)
        b=buckets.setdefault(ts,{"prices":{},"open":t["price"],"high":t["price"],"low":t["price"],
          "close":t["price"],"buy_volume":0.0,"sell_volume":0.0,"trade_count":0})
        p=float(t["price"]);q=float(t["size"]);side=t["side"]
        if not math.isfinite(p) or p <= 0 or not math.isfinite(q) or q <= 0 or side not in ("Buy","Sell"):
            raise ValueError("invalid archive trade domain")
        b["high"]=max(b["high"],p);b["low"]=min(b["low"],p);b["close"]=p;b["trade_count"]+=1
        if side=="Buy":b["buy_volume"]+=q
        else:b["sell_volume"]+=q
        tick=round(p/float(tick_size))*float(tick_size)
        z=b["prices"].setdefault(tick,{"buy":0.0,"sell":0.0,"buy_count":0,"sell_count":0})
        if side=="Buy":z["buy"]+=q;z["buy_count"]+=1
        else:z["sell"]+=q;z["sell_count"]+=1
    out=[]
    for ts,b in sorted(buckets.items()):
        poc=max(b["prices"],key=lambda p:b["prices"][p]["buy"]+b["prices"][p]["sell"])
        out.append({"symbol":symbol,"ts":ts,**{k:v for k,v in b.items() if k!="prices"},
          "delta":b["buy_volume"]-b["sell_volume"],"poc_price":poc,"levels":b["prices"]})
    return out
