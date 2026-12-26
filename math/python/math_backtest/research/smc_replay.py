"""Streaming, causal Smart Money setup detection for the historical rule executor."""
from collections import Counter, deque
from dataclasses import dataclass

MINUTE = 60_000
FRAMES = {tf: MINUTE*n for tf,n in (
    ('1m',1),('3m',3),('5m',5),('15m',15),('30m',30),('1h',60),('2h',120),
    ('4h',240),('6h',360),('12h',720),('1d',1440),('1w',10080))}
MONDAY = MINUTE*5760
MODES = ('ob_retest','sweep_fvg','full')
DEFAULT = dict(entry='5m',confirm='1h',context='4h',setup='sweep_fvg',risk='liquidity',
               delta=False,pivot=2,expiry=24,displacement_atr=.8,min_rr=1.3)


def normalize(config):
    import math
    if type(config) is not dict or set(config)-set(DEFAULT):
        raise ValueError('Неизвестный параметр Smart Money')
    p = {**DEFAULT,**config}
    for key in ('entry','confirm','context'):
        if type(p[key]) is not str or p[key] not in FRAMES:
            raise ValueError('Smart Money: неизвестный таймфрейм')
    if not FRAMES[p['entry']] < FRAMES[p['confirm']] < FRAMES[p['context']]:
        raise ValueError('Требуется порядок: вход < подтверждение < контекст')
    if p['setup'] not in MODES or p['risk'] not in ('fixed','liquidity') or type(p['delta']) is not bool:
        raise ValueError('Неверный сетап, модель выхода или фильтр дельты')
    for key,lo,hi in (('pivot',1,5),('expiry',3,100)):
        if type(p[key]) is not int or not lo<=p[key]<=hi:
            raise ValueError(f'{key}: {lo}–{hi} целых баров')
    for key,lo,hi in (('displacement_atr',.2,5),('min_rr',.5,8)):
        if type(p[key]) not in (int,float) or not math.isfinite(p[key]) or not lo<=p[key]<=hi:
            raise ValueError(f'{key}: {lo}–{hi}')
    return p


@dataclass(frozen=True, slots=True)
class Bar:
    open_ms: int
    close_ms: int
    o: float
    h: float
    l: float
    c: float
    delta: float | None = None


class Rollup:
    def __init__(self, tf):
        self.width = FRAMES[tf]
        self.anchor = MONDAY if tf=='1w' else 0
        self.start = None

    def push(self, ts, data, gap):
        start = ts-(ts-self.anchor)%self.width
        o,h,l,c = data[:4]
        if start!=self.start or gap:
            self.start,self.count,self.o,self.h,self.l,self.delta,self.complete_delta = start,0,o,h,l,0.0,True
        self.count += 1
        self.h,self.l = max(self.h,h),min(self.l,l)
        d = data[5]
        if d is None:
            self.complete_delta = False
        elif self.complete_delta:
            self.delta += d
        if ts+MINUTE == start+self.width and self.count == self.width//MINUTE:
            return Bar(start,ts+MINUTE,self.o,self.h,self.l,c,self.delta if self.complete_delta else None)
        return None


@dataclass(slots=True)
class Swing:
    price: float
    origin: int
    broken: bool = False
    swept: bool = False


@dataclass(frozen=True, slots=True)
class Zone:
    side: int
    low: float
    high: float
    known: int
    origin: int

    def broken(self, bar):
        return bar.c<self.low if self.side>0 else bar.c>self.high

    def touched(self, bar):
        return bar.l<=self.high and bar.h>=self.low


class Structure:
    def __init__(self, params):
        self.pivot = params['pivot']
        self.displacement = params['displacement_atr']
        self.prior = deque(maxlen=max(2*self.pivot+1,14))
        self.ranges = deque(maxlen=20)
        self.high = self.low = None
        self.bias = 0
        self.zones = deque(maxlen=12)
        self.counts = Counter()

    def push(self, bar):
        previous = self.prior[-1] if self.prior else bar
        atr = sum(self.ranges)/len(self.ranges) if len(self.ranges)>=10 else None
        self.ranges.append(max(bar.h-bar.l,abs(bar.h-previous.c),abs(bar.l-previous.c)))
        shift = sweep = opposite = None
        fvg = None
        if len(self.prior)>=2:
            earlier = self.prior[-2]
            if bar.l>earlier.h:
                fvg = Zone(1,earlier.h,bar.l,bar.close_ms,bar.open_ms)
            elif bar.h<earlier.l:
                fvg = Zone(-1,bar.h,earlier.l,bar.close_ms,bar.open_ms)
        for side,swing in ((1,self.high),(-1,self.low)):
            if swing is None or swing.broken:
                continue
            if side*(bar.c-swing.price)>0:
                swing.broken = True
                kind = 'CHoCH' if self.bias==-side else 'BOS'
                self.bias = side
                self.counts[kind] += 1
                if atr is not None and side*(bar.c-bar.o)>=self.displacement*atr and side*(bar.c-swing.price)>=.05*atr:
                    shift = side,kind,swing.price
                    opposite = next((b for b in reversed(self.prior) if b.open_ms>=swing.origin and side*(b.c-b.o)<0),None)
            elif not swing.swept and side*((bar.h if side>0 else bar.l)-swing.price)>0:
                swing.swept = True
                if atr is None or abs((bar.h if side>0 else bar.l)-swing.price)>=.02*atr:
                    # Reject a two-sided sweep of the same bar as ambiguous.
                    sweep = (-side,bar.h if side>0 else bar.l) if sweep is None else (0,0)
        ob = None
        self.zones = deque((z for z in self.zones if not z.broken(bar)),maxlen=12)
        if shift and opposite:
            ob = Zone(shift[0],opposite.l,opposite.h,bar.close_ms,opposite.open_ms)
            self.zones.append(ob); self.counts['order_block'] += 1
        if fvg:
            self.counts['FVG'] += 1
        if sweep and sweep[0]:
            self.counts['sweep'] += 1
        self.prior.append(bar)
        if len(self.prior)>=2*self.pivot+1:
            window = list(self.prior)[-(2*self.pivot+1):]
            pivot = window[self.pivot]
            neighbors = window[:self.pivot]+window[self.pivot+1:]
            if all(pivot.h>b.h for b in neighbors):
                self.high = Swing(pivot.h,pivot.open_ms); self.counts['swing_high'] += 1
            if all(pivot.l<b.l for b in neighbors):
                self.low = Swing(pivot.l,pivot.open_ms); self.counts['swing_low'] += 1
        return atr,shift,sweep if sweep and sweep[0] else None,ob,fvg


@dataclass(frozen=True, slots=True)
class Signal:
    side: int
    reason: str
    stop: float
    targets: tuple[float,...]
    zone: Zone | None = None


class Replay:
    def __init__(self, params):
        self.p = params
        self.frames = tuple(params[key] for key in ('context','confirm','entry'))
        self.rollups = {tf:Rollup(tf) for tf in self.frames}
        self.counts = Counter()
        self.events = {tf:Counter() for tf in self.frames}
        self._reset()

    def _reset(self):
        self.states = {tf:Structure(self.p) for tf in self.frames}
        self.sweep = {}
        self.impulse = None
        self.setup = None

    def push(self, ts, data, gap):
        if gap:
            for tf in self.frames:self.events[tf].update(self.states[tf].counts)
            self._reset()
            self.counts['data_gap_resets'] += 1
        result = None
        for tf in self.frames:
            b = self.rollups[tf].push(ts,data,gap)
            if b is None:
                continue
            event = self.states[tf].push(b)
            if tf==self.p['entry']:
                self.counts['entry_bars'] += 1
                result = self.entry(b,*event)
        return result

    def entry(self, bar, atr, shift, sweep, ob, fvg):
        higher,confirm,entry = (self.states[tf] for tf in self.frames)
        step = FRAMES[self.p['entry']]
        bias = higher.bias if higher.bias==confirm.bias else 0
        self.counts['aligned_bars'] += bool(bias)
        if sweep:
            self.sweep[sweep[0]] = bar.close_ms,sweep[1]
        if self.setup:
            zone,stop,kind,swept = self.setup
            if bar.close_ms-zone.known>step*self.p['expiry'] or zone.broken(bar) or zone.side!=bias or entry.bias!=zone.side:
                self.setup = None
                self.counts['expired_or_invalidated'] += 1
            elif bar.open_ms>=zone.known and zone.touched(bar):
                self.setup = None
                self.counts['first_retests'] += 1
                half = (zone.low+zone.high)/2
                side = zone.side
                if side*(bar.c-half)<=0 or side*(bar.c-bar.o)<=0:
                    self.counts['rejected_retest'] += 1
                elif self.p['delta'] and (bar.delta is None or side*bar.delta<=0):
                    self.counts['delta_missing' if bar.delta is None else 'delta_rejected'] += 1
                else:
                    self.counts['signals'] += 1
                    # Targets are still unbroken swings of the two completed higher frames.
                    swings = [s.high if side>0 else s.low for s in (higher,confirm)]
                    targets = tuple(sorted({s.price for s in swings if s and not s.broken},reverse=side<0))
                    description = f"SMC {'/'.join(self.frames)} · {kind} · {self.p['setup']} · зона {zone.low:.6g}–{zone.high:.6g} · первый ретест"
                    if swept: description += ' · sweep'
                    if self.p['delta']: description += f' · Δ {bar.delta:.5g}'
                    return Signal(side,description,stop,targets,zone)
        if shift:
            side,kind,_ = shift
            self.impulse = None
            recent = self.sweep.get(side)
            swept = recent is not None and 0<bar.close_ms-recent[0]<=step*self.p['expiry']
            if ob and side==bias and (self.p['setup']=='ob_retest' or swept):
                boundary = ob.low if side>0 else ob.high
                if swept:
                    boundary = min(boundary,recent[1]) if side>0 else max(boundary,recent[1])
                stop = boundary-side*.15*atr
                if self.p['setup']=='ob_retest':
                    self.setup = ob,stop,kind,swept
                    self.counts['armed'] += 1
                else:
                    self.impulse = ob,stop,kind
        if self.impulse and fvg:
            block,stop,kind = self.impulse
            if block.side==fvg.side==bias and 0<=fvg.known-block.known<=2*step:
                self.impulse = None
                if self.p['setup']=='full':
                    # The execution FVG must be inside or intersect a still-valid confirmation OB.
                    parent = next((z for z in reversed(confirm.zones) if z.side==bias and z.low<fvg.high and z.high>fvg.low),None)
                    if parent is None:
                        self.counts['no_higher_zone'] += 1
                        return None
                    fvg = Zone(bias,max(parent.low,fvg.low),min(parent.high,fvg.high),fvg.known,fvg.origin)
                self.setup = fvg,stop,kind,True
                self.counts['armed'] += 1
        return None

    def diagnostics(self):
        return dict(self.counts, events={tf:dict(self.events[tf]+s.counts) for tf,s in self.states.items()})
