from collections import defaultdict
from datetime import datetime, timezone
from .models import Trade, PriceCluster

def stream_clock(now_ms, trades, grace_ms):
    """The time for ``pop_closed``: a minute is over when its grace has passed AND the stream shows a later minute.

    On a busy PC trades wait in the queue. By the wall clock their minute is over and would be
    closed with the few trades read so far, marked GOOD, and the rest dropped as late.
    """
    return min(int(now_ms), max(t.ts_ms for t in trades)+grace_ms)


class FootprintBuilder:
    def __init__(self, tick_size: float, interval_s: int = 60, finalization_delay_ms: int = 0):
        self.tick_size = tick_size
        self.interval_ms = interval_s * 1000
        self.finalization_delay_ms = max(0, int(finalization_delay_ms))
        self.buckets = {}
        # Once a minute has been finalized, late trades must never recreate it.
        # This watermark is per builder (workers use one builder per symbol stream).
        self.finalized_through_ms = {}

    def _price_key(self, price: float) -> int:
        return round(price / self.tick_size)

    def add(self, t: Trade):
        start = (t.ts_ms // self.interval_ms) * self.interval_ms
        finalized = self.finalized_through_ms.get(t.symbol)
        if finalized is not None and start <= finalized:
            return False
        b = self.buckets.setdefault((t.symbol, start), {
            "open": t.price, "high": t.price, "low": t.price, "close": t.price,
            "buy": 0.0, "sell": 0.0, "trades": 0, "levels": defaultdict(PriceCluster),
            "seen_trade_ids":set(), "first_event_ms":t.ts_ms, "last_event_ms":t.ts_ms,
            "quality_status":"GOOD", "quality_reasons":[]
        })
        if t.trade_id and t.trade_id in b["seen_trade_ids"]:
            return False
        if t.trade_id:
            b["seen_trade_ids"].add(t.trade_id)
        if t.ts_ms < b["first_event_ms"]:
            b["open"] = t.price
        if t.ts_ms >= b["last_event_ms"]:
            b["close"] = t.price
        b["first_event_ms"] = min(b["first_event_ms"], t.ts_ms)
        b["last_event_ms"] = max(b["last_event_ms"], t.ts_ms)
        b["high"] = max(b["high"], t.price); b["low"] = min(b["low"], t.price)
        lvl = b["levels"][self._price_key(t.price)]
        # Bybit publicTrade S=Buy means buyer was taker/aggressor.
        if t.side.lower() == "buy":
            b["buy"] += t.qty; lvl.buy_qty += t.qty; lvl.buy_count += 1
        else:
            b["sell"] += t.qty; lvl.sell_qty += t.qty; lvl.sell_count += 1
        b["trades"] += 1
        return True

    def mark_degraded(self, symbol: str, ts_ms: int, reason: str):
        start=(ts_ms // self.interval_ms)*self.interval_ms
        b=self.buckets.get((symbol,start))
        if b is not None:
            b["quality_status"]="DEGRADED"
            if reason not in b["quality_reasons"]: b["quality_reasons"].append(reason)

    def mark_open_degraded(self, symbol: str, reason: str):
        for (sym,_),b in self.buckets.items():
            if sym==symbol:
                b["quality_status"]="DEGRADED"
                if reason not in b["quality_reasons"]: b["quality_reasons"].append(reason)

    def pop_closed(self, now_ms: int):
        out=[]
        for key in list(self.buckets):
            symbol,start=key
            if start + self.interval_ms + self.finalization_delay_ms > now_ms: continue
            b=self.buckets.pop(key)
            previous=self.finalized_through_ms.get(symbol)
            if previous is None or start > previous:
                self.finalized_through_ms[symbol]=start
            poc_key=max(b["levels"], key=lambda k:b["levels"][k].volume)
            out.append({
                "symbol":symbol,"start_ms":start,"source_event_start_ms":b["first_event_ms"],"source_event_end_ms":b["last_event_ms"],"open":b["open"],"high":b["high"],"low":b["low"],"close":b["close"],
                "buy_volume":b["buy"],"sell_volume":b["sell"],"delta":b["buy"]-b["sell"],"trade_count":b["trades"],
                "poc_price":poc_key*self.tick_size,
                "quality_status":b["quality_status"],"quality_reasons":b["quality_reasons"],
                "levels":[{"price":k*self.tick_size,"buy_volume":v.buy_qty,"sell_volume":v.sell_qty,
                           "delta":v.delta,"volume":v.volume,"buy_count":v.buy_count,"sell_count":v.sell_count}
                          for k,v in sorted(b["levels"].items())]
            })
        return out
