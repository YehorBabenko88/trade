from dataclasses import dataclass,field
from collections import deque

APPROACH="APPROACH"
FIRST_CROSS="FIRST_CROSS"
FALSE_BREAK="FALSE_BREAK"
REJECTION="REJECTION"
ACCEPTED_BREAK="ACCEPTED_BREAK"
RETEST_HOLD="RETEST_HOLD"

@dataclass
class Level:
    timeframe:str
    kind:str
    source_ts:object
    price:float
    side:str
    crossed:bool=False
    cross_ts:object=None
    tests:int=0
    accepted:bool=False
    pre_features:dict=field(default_factory=dict)
    post_bars:int=0
    near:bool=False        # inside the approach zone since the last APPROACH
    touch_bars:int|None=None  # minutes since the first touch of this approach
    position:int=0         # side of the last close outside the buffer: 1 above, -1 below

class HistoricalLevelTracker:
    """Event labels around HTF levels, preserving features known before a cross.

    * ``APPROACH``: price came within ``approach_pct`` (once per visit).
    * ``REJECTION``: price touched the level and left the zone on the side it
      came from, without closing beyond the level (a bounce).
    * ``FIRST_CROSS``: a close beyond the level by more than the buffer.
    * ``FALSE_BREAK``: back on the old side within ``false_break_bars``. The
      level held, so it is armed again and its next visit counts.
    * ``ACCEPTED_BREAK``: ``accept_bars`` closes beyond it; then
      ``RETEST_HOLD`` when price comes back to it and holds.

    ``direction`` of REJECTION is the way price left; of the others, the way
    the level was crossed. Every label uses the current and earlier minutes only.
    """
    def __init__(self,approach_pct=.002,break_buffer_pct=.0002,accept_bars=2,false_break_bars=3):
        self.approach_pct=float(approach_pct); self.break_buffer_pct=float(break_buffer_pct)
        self.accept_bars=int(accept_bars); self.false_break_bars=int(false_break_bars)
        self.levels={}; self.prev_close={}; self.after={}; self.last_features={}

    def register(self,symbol,timeframe,kind,source_ts,price,side):
        key=(timeframe,kind,source_ts)
        self.levels.setdefault(symbol,{})[key]=Level(timeframe,kind,source_ts,float(price),side)
        return self.levels[symbol][key]

    def observe(self,symbol,ts,o,h,l,c,features):
        o,h,l,c=map(float,(o,h,l,c)); prev=self.prev_close.get(symbol); events=[]
        prior_features=dict(self.last_features.get(symbol,{}))
        levels=self.levels.get(symbol,{})
        for key,x in list(levels.items()):
            p=x.price; buf=max(abs(p)*self.break_buffer_pct,1e-18)
            dist=abs(c-p)/max(abs(p),1e-18)
            side=1 if c>p+buf else -1 if c<p-buf else 0
            touches=l-buf<=p<=h+buf
            if not x.crossed:
                if x.position==0:
                    # A new level: where price was before this minute. Without a
                    # previous minute (start, restore) the current side is taken.
                    before=c if prev is None else prev
                    x.position=(1 if before>p+buf else -1 if before<p-buf else
                                0 if prev is None else -1 if x.side=="RESISTANCE" else 1)
                if dist<=self.approach_pct:
                    x.pre_features=dict(prior_features)
                    if not x.near:
                        x.near=True
                        events.append((APPROACH,x,{"distance_pct":dist}))
                if side and x.position and side!=x.position:
                    if not x.pre_features: x.pre_features=dict(prior_features)
                    x.crossed=True; x.cross_ts=ts; x.tests+=1; x.post_bars=0; x.position=side
                    x.near=False; x.touch_bars=None
                    direction="UP" if side>0 else "DOWN"
                    self.after[(symbol,key)]={"direction":direction,"bars":0,"accept":0}
                    events.append((FIRST_CROSS,x,{"direction":direction,"pre_features":dict(x.pre_features),"event_features":dict(features)}))
                    continue
                if x.touch_bars is not None: x.touch_bars+=1
                elif touches: x.touch_bars=0
                if dist>self.approach_pct:
                    if x.touch_bars is not None:
                        events.append((REJECTION,x,{"direction":"UP" if side>0 else "DOWN","distance_pct":dist,
                                                    "bars_after_touch":x.touch_bars}))
                    x.near=False; x.touch_bars=None
                continue
            state=self.after.get((symbol,key))
            if not state: continue
            state["bars"]+=1; x.post_bars=state["bars"]
            broken=1 if state["direction"]=="UP" else -1
            state["accept"]=state["accept"]+1 if side==broken else 0
            if not x.accepted and state["accept"]>=self.accept_bars:
                x.accepted=True
                events.append((ACCEPTED_BREAK,x,{"direction":state["direction"],"bars_to_accept":state["bars"]}))
            finished=False
            if side==-broken and (not x.accepted or state["bars"]<=self.false_break_bars):
                if state["bars"]<=self.false_break_bars:
                    events.append((FALSE_BREAK,x,{"direction":state["direction"],"bars_after_cross":state["bars"]}))
                self.after.pop((symbol,key),None)
                if x.accepted: finished=True
                else:
                    # The level held: watch it again from the side price returned to.
                    x.crossed=False; x.position=side; x.pre_features={}
            elif x.accepted and touches and side==broken:
                # Retest after accepted break: candle touches level but closes on broken side.
                events.append((RETEST_HOLD,x,{"direction":state["direction"],"bars_after_cross":state["bars"]}))
                self.after.pop((symbol,key),None); finished=True
            if finished: levels.pop(key,None)
        self.prev_close[symbol]=c
        self.last_features[symbol]=dict(features)
        return events
