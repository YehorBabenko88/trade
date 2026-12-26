"""Local, declarative research rules over an ordered stream of closed minute bars."""
from bisect import bisect_left, insort
from collections import Counter, deque
import csv
import json
import math
import operator
from pathlib import Path
import re

from .research.exit_policy import DEFAULT_EXIT_POLICY, ExitCosts, min_take_profit_price, funding_fraction
from .research import smc_replay
from .volatility_harvest import MAKER_FEE, TAKER_FEE

MINUTE, WEEK, MONDAY = 60_000, 604_800_000, 345_600_000
DAY = 86_400_000
TF_MS = dict(zip(('1m','3m','5m','15m','30m','1h','4h','1d'),
                 (MINUTE*n for n in (1,3,5,15,30,60,240,1440))))
HIGH_RANGE_PCT = 8.0
MA_FIELDS = frozenset(('sma_fast','sma_slow','sma_cross_up','sma_cross_down'))
LEVEL_FIELDS = frozenset(('level_distance_pct','level_approach','level_cross_up','level_cross_down'))
SLIPPAGE = 0.0003
FUNDING_BPS = 1.0
COSTS = ExitCosts(TAKER_FEE, MAKER_FEE, funding_bps_per_8h=FUNDING_BPS)
FIELDS = frozenset(('open','high','low','close','volume','delta_1m','delta_5m','delta_5m_prev','trade_count',
                    'poc','book_imbalance','book_spread','weekly_distance_pct','weekly_approach','day_range_pct')) | MA_FIELDS | LEVEL_FIELDS
OPS = {'>': operator.gt, '>=': operator.ge, '<': operator.lt, '<=': operator.le, '==': operator.eq, '!=': operator.ne}
DEFAULT = dict(kind='strategy', side='toward', take_profit_pct=1.3, stop_loss_pct=3,
               max_holding_minutes=1440, notional=100,
               when={'all': [['weekly_distance_pct','<=',1], ['weekly_approach','==',1], ['delta_5m','>','delta_5m_prev']]})


def number(value, lo, hi, name):
    if type(value) not in (int, float) or not math.isfinite(value) or not lo <= value <= hi:
        raise ValueError(f'{name}: допустимо от {lo} до {hi}')
    return value


def validate_rule(rule, fields, depth=0):
    if depth > 4:
        raise ValueError('Условия вложены слишком глубоко')
    if type(rule) is dict and len(rule) == 1:
        key, nested = next(iter(rule.items()))
        if key in ('all','any') and type(nested) is list and 1 <= len(nested) <= 8:
            for child in nested:
                validate_rule(child, fields, depth+1)
            return
    if type(rule) is not list or len(rule) != 3:
        raise ValueError('Ожидается условие [ряд, сравнение, ряд или число], all или any')
    left, op, right = rule
    if type(left) is not str or left not in FIELDS or type(op) is not str or op not in OPS:
        raise ValueError('Неизвестный ряд или операция сравнения')
    fields.add(left)
    if type(right) is str and right in FIELDS:
        fields.add(right)
    else:
        number(right, -1e15, 1e15, 'порог')


def parse(text):
    if type(text) is not str or not text.strip() or len(text) > 16000:
        raise ValueError('Введите инструкцию длиной до 16 000 символов')
    if text.lstrip().startswith('{'):
        return json.loads(text)
    # The short Russian notation is intentionally explicit. Every line must be consumed.
    rule = dict(DEFAULT)
    seen = set()
    commands = {'подход к недельному уровню': 'distance', 'тейк-профит': 'take_profit_pct',
                'стоп-лосс': 'stop_loss_pct'}
    for line in text.casefold().splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.fullmatch(r'(подход к недельному уровню|тейк-профит|стоп-лосс)\s+(\d+(?:[.,]\d+)?)\s*%', line)
        if match:
            key = commands[match[1]]
            value = float(match[2].replace(',','.'))
        elif line == 'дельта 5м растёт':
            key, value = 'delta', True
        elif line == 'одна позиция':
            key, value = 'single', True
        else:
            raise ValueError(f'Команда не распознана: {line[:85]}. Используйте шаблон или JSON.')
        if key in seen:
            raise ValueError(f'Команда задана дважды: {line}')
        seen.add(key)
        if key in ('take_profit_pct','stop_loss_pct'):
            rule[key] = value
        if key == 'distance':
            rule['when'] = {'all':[['weekly_distance_pct','<=',value],['weekly_approach','==',1]]}
    if not {'distance','take_profit_pct','stop_loss_pct'} <= seen:
        raise ValueError('Укажите подход к недельному уровню, тейк-профит и стоп-лосс')
    if 'delta' in seen:
        rule['when']['all'].append(['delta_5m','>','delta_5m_prev'])
    return rule


def normalize(text):
    rule = parse(text)
    if type(rule) is not dict:
        raise ValueError('Ожидается объект JSON')
    fields = set()
    kind = rule.get('kind')
    if kind == 'smc':
        execution = ('take_profit_pct','stop_loss_pct','notional','max_holding_minutes')
        if set(rule)-{'kind','smc',*execution} or 'smc' not in rule:
            raise ValueError('Smart Money: укажите smc и параметры сделки')
        rule = {**{k:DEFAULT[k] for k in execution},**rule,'smc':smc_replay.normalize(rule['smc'])}
        number(rule['take_profit_pct'],.0001,99,'TP %')
        number(rule['stop_loss_pct'],.0001,99,'SL %')
        number(rule['notional'],1,1e7,'Номинал USDT')
        if type(rule['max_holding_minutes']) is not int:
            raise ValueError('Лимит удержания задаётся целыми минутами')
        number(rule['max_holding_minutes'],1,10080,'Минут удержания')
        if rule['smc']['delta']:
            fields.add('delta_1m')
    elif kind == 'strategy':
        if set(rule) - (set(DEFAULT) | {'technical','level'}) or 'when' not in rule:
            raise ValueError('Неизвестное поле стратегии или отсутствует when')
        rule = {**DEFAULT, **rule}
        if rule['side'] not in ('long','short','toward','away','sma_cross'):
            raise ValueError('side: long, short, toward, away или sma_cross')
        number(rule['take_profit_pct'], .0001, 99, 'TP %')
        number(rule['stop_loss_pct'], .0001, 99, 'SL %')
        number(rule['notional'], 1, 1e7, 'Номинал USDT')
        if type(rule['max_holding_minutes']) is not int:
            raise ValueError('Лимит удержания задаётся целыми минутами')
        number(rule['max_holding_minutes'], 1, 10080, 'Минут удержания')
        validate_rule(rule['when'], fields)
        if rule['side'] in ('toward','away'):
            fields.add('level_distance_pct' if 'level' in rule else 'weekly_distance_pct')
        if rule['side']=='sma_cross':
            fields.update(('sma_cross_up','sma_cross_down'))
        if 'level' in rule:
            level = rule['level']
            if type(level) is not dict or set(level) != {'price','available_ms'} or type(level['available_ms']) is not int:
                raise ValueError('Уровень требует price и available_ms')
            number(level['price'],1e-12,1e15,'Цена уровня')
            number(level['available_ms'],0,253402300799999,'Время подтверждения уровня')
            fields.add('level_distance_pct')
        if fields & LEVEL_FIELDS and 'level' not in rule:
            raise ValueError('Укажите цену и время подтверждения выбранного уровня')
        if 'technical' in rule:
            tech = rule['technical']
            if (type(tech) is not dict or set(tech) != {'timeframe','fast','slow'} or tech['timeframe'] not in TF_MS
                or type(tech['fast']) is not int or type(tech['slow']) is not int or not 2 <= tech['fast'] < tech['slow'] <= 500):
                raise ValueError('SMA требует timeframe и периоды 2 ≤ fast < slow ≤ 500')
        if fields & MA_FIELDS and 'technical' not in rule:
            raise ValueError('Укажите таймфрейм и периоды SMA')
    elif kind == 'series':
        if set(rule) != {'kind','field','operation'} or type(rule['field']) is not str or rule['field'] not in FIELDS - MA_FIELDS - LEVEL_FIELDS:
            raise ValueError('Исследование требует kind, field и operation')
        if rule['operation'] not in ('summary','change','log_return'):
            raise ValueError('operation: summary, change или log_return')
        fields.add(rule['field'])
    else:
        raise ValueError('kind: strategy, smc или series')
    return rule, sorted(fields)


def matches(rule, context):
    if type(rule) is dict:
        key, rules = next(iter(rule.items()))
        return (all if key == 'all' else any)(matches(r,context) for r in rules)
    left, op, right = rule
    a, b = context.get(left), context.get(right) if type(right) is str else right
    return a is not None and b is not None and OPS[op](a,b)


class Context:
    def __init__(self):
        self.week = None
        self.levels = []
        self.week_count = 0
        self.minute_deltas = deque(maxlen=5)
        self.delta5 = self.delta_prev = None

    def update(self, ts, data, prev):
        o,h,l,c,v,delta,count,poc,imbalance,spread = data
        # The feature for the boundary minute uses only the completed ISO week.
        week = (ts - MONDAY) // WEEK
        if week != self.week:
            if self.week_count == WEEK // MINUTE and week == self.week + 1:
                for level in (self.week_low, self.week_high):
                    i = bisect_left(self.levels,level)
                    if i == len(self.levels) or self.levels[i] != level:
                        insort(self.levels,level)
            self.week, self.week_count = week, 0
            self.week_high, self.week_low = h,l
        self.week_count += 1
        self.week_high, self.week_low = max(self.week_high,h), min(self.week_low,l)
        if prev is None or ts != prev + MINUTE:
            self.minute_deltas.clear()
            self.delta5 = self.delta_prev = None
        self.minute_deltas.append(delta)
        if (ts+MINUTE) % (5*MINUTE) == 0:
            self.delta_prev, self.delta5 = self.delta5, (
                sum(self.minute_deltas) if len(self.minute_deltas) == 5 and None not in self.minute_deltas else None)
        at = bisect_left(self.levels,c)
        nearby = self.levels[max(0,at-1):at+1]
        level = min(nearby,key=lambda p:abs(p-c)) if nearby else None
        distance = None if level is None else 100 * abs(c-level) / level
        ctx = dict(open=o,high=h,low=l,close=c,volume=v,delta_1m=delta,delta_5m=self.delta5,delta_5m_prev=self.delta_prev,
                   trade_count=count,poc=poc,book_imbalance=imbalance,book_spread=spread,weekly_distance_pct=distance)
        return level, ctx


class MovingAverages:
    def __init__(self, spec):
        self.width = TF_MS[spec['timeframe']]
        self.periods = spec['fast'], spec['slow']
        self.windows = [deque(),deque()]
        self.sums = [0.0,0.0]
        self.bucket = self.sign = None
        self.count = 0

    def update(self, ts, close, gap):
        bucket = ts // self.width
        if gap:
            for window in self.windows:
                window.clear()
            self.sums[:] = 0.0,0.0
            self.sign = self.bucket = None
        if bucket != self.bucket:
            self.bucket, self.count = bucket,0
        self.count += 1
        if (ts+MINUTE)%self.width or self.count != self.width//MINUTE:
            return None
        for i,(window,period) in enumerate(zip(self.windows,self.periods)):
            window.append(close); self.sums[i] += close
            if len(window)>period:
                self.sums[i] -= window.popleft()
        if len(self.windows[1]) < self.periods[1]:
            return None
        fast,slow = (total/period for total,period in zip(self.sums,self.periods))
        diff = fast-slow
        sign = 0 if math.isclose(fast,slow,rel_tol=1e-12) else (1 if diff>0 else -1)
        previous,self.sign = self.sign,sign
        return dict(sma_fast=fast,sma_slow=slow,sma_cross_up=int(previous in (-1,0) and sign==1),
                    sma_cross_down=int(previous in (0,1) and sign==-1))


class DailyRange:
    def __init__(self):
        self.day = self.pct = None
        self.count = 0

    def update(self, ts, o, h, l):
        day = ts//DAY
        if day != self.day:
            self.pct = 100*(self.high-self.low)/self.open if self.count==1440 and day==self.day+1 else None
            self.day,self.open,self.high,self.low,self.count = day,o,h,l,0
        self.count += 1
        self.high,self.low = max(h,self.high),min(l,self.low)
        return self.pct


def run(rows, rule, fields, record):
    smc = smc_replay.Replay(rule['smc']) if rule['kind']=='smc' else None
    features = Context() if not smc and any(f.startswith(('weekly','delta')) or f in ('trade_count','poc','book_imbalance','book_spread') for f in fields) else None
    averages = MovingAverages(rule['technical']) if 'technical' in rule else None
    fixed = rule.get('level')
    ranges = DailyRange()
    by_range = {k:dict(trades=0,wins=0,net_pnl=0.0) for k in ('wide','other','unknown')}
    first = last = prev = prev_close = None
    bars = missing = eligible = 0
    skips = Counter()
    exits = Counter()
    trade = pending = None
    pnl = fees = funding = peak = max_drawdown = wins = count = 0
    n = mean = m2 = 0
    minimum = maximum = old = None
    chart_tf = rule.get('technical',{}).get('timeframe','1m') if smc is None else smc.p['entry']

    def finish(ts, raw, reason):
        nonlocal trade, count, pnl, fees, funding, wins, peak, max_drawdown
        side, entry, start, tp, sl, signal, regime, plan, decision_ms = trade
        maker = reason == 'TP'
        price = raw if maker else raw * (1-side*SLIPPAGE)
        qty = rule['notional']/entry
        fee = qty*(entry*TAKER_FEE+price*(MAKER_FEE if maker else TAKER_FEE))
        carry = rule['notional']*funding_fraction(COSTS,ts-start)
        net = side*(price-entry)*qty-fee-carry
        count += 1; pnl += net; fees += fee; funding += carry; wins += net > 0
        peak = max(peak,pnl); max_drawdown = max(max_drawdown,peak-pnl); exits[reason] += 1
        stats = by_range[regime]
        stats['trades'] += 1; stats['wins'] += net>0; stats['net_pnl'] += net
        order = dict(entry_ms=start,exit_ms=ts,entry_price=entry,exit_price=price, take_profit=tp,stop_loss=sl,
                    net_pnl=net,net_pct=100*net/rule['notional'],fee=fee,funding=carry,qty=qty,notional=rule['notional'],
                    side='LONG' if side>0 else 'SHORT', exit_reason=reason,signal=signal,
                    chart_timeframe=chart_tf,regime=regime,decision_ms=decision_ms)
        if plan is not None and plan.zone is not None:
            zone = plan.zone
            order['smc_zone'] = dict(low=zone.low,high=zone.high,known_ms=zone.known,
                                     kind='OB' if smc.p['setup']=='ob_retest' else 'FVG ∩ OB' if smc.p['setup']=='full' else 'FVG')
        record(order)
        trade = None

    for ts, data in rows:
        first = ts if first is None else first
        last = ts; bars += 1
        o,h,l,c = data[:4]
        day_range = ranges.update(ts,o,h,l)
        regime = 'unknown' if day_range is None else 'wide' if day_range>=HIGH_RANGE_PCT else 'other'
        gap = prev is not None and ts != prev + MINUTE
        if gap:
            missing += max(0,(ts-prev)//MINUTE-1)
            pending = None; old = None
            if trade:
                finish(ts,o,'GAP')
        if pending and not trade:
            side, signal, signal_regime, plan, decision_ms = pending
            entry=o*(1+side*SLIPPAGE); tp=entry*(1+side*rule['take_profit_pct']/100); sl=entry*(1-side*rule['stop_loss_pct']/100)
            floor=min_take_profit_price('long' if side>0 else 'short',entry,COSTS,DEFAULT_EXIT_POLICY,rule['max_holding_minutes']*MINUTE)
            valid_risk = True
            if plan is not None and smc.p['risk']=='liquidity':
                sl = plan.stop
                risk = side*(entry-sl)
                valid_risk = 0<risk<=entry*rule['stop_loss_pct']/100
                if valid_risk:
                    tp = next((p for p in plan.targets if side*(p-floor)>=0 and side*(p-entry)>=smc.p['min_rr']*risk),None)
                    if tp is None: skips['NO_ELIGIBLE_LIQUIDITY_TARGET'] += 1
                else:
                    skips['STRUCTURAL_STOP_OUT_OF_RANGE'] += 1
            if valid_risk and tp is not None and side*(o-sl) <= 0:
                skips['OPEN_BEYOND_STOP'] += 1
            elif valid_risk and tp is not None and side*(tp-floor) >= 0:
                trade = (side,entry,ts,tp,sl,signal,signal_regime,plan,decision_ms)
            elif valid_risk and tp is not None:
                skips['TP_BELOW_MIN_NET'] += 1
        pending = None
        if trade:
            side, _, start, tp, sl, _, _, _, _ = trade
            if side*(o-sl) <= 0:
                finish(ts,o,'SL')
            elif side*(o-tp) >= 0:
                finish(ts,tp,'TP')
            elif side*((l if side>0 else h)-sl) <= 0:
                finish(ts+MINUTE,sl,'SL')
            elif side*((h if side>0 else l)-tp) >= 0:
                finish(ts+MINUTE,tp,'TP')
            elif ts+MINUTE-start >= rule['max_holding_minutes']*MINUTE:
                finish(ts+MINUTE,c,'TIMEOUT')
        if smc:
            signal = smc.push(ts,data,gap)
            if signal and not trade:
                pending = signal.side,signal.reason,regime,signal,ts+MINUTE
            elif signal:
                skips['POSITION_ALREADY_OPEN'] += 1
            prev,prev_close = ts,c
            continue
        level, ctx = features.update(ts,data,prev) if features else (
            None,dict(open=o,high=h,low=l,close=c,volume=data[4]))
        if averages:
            ma = averages.update(ts,c,gap)
            if ma is None:
                prev,prev_close = ts,c
                continue
            ctx.update(ma)
        if fixed and ts+MINUTE < fixed['available_ms']:
            prev,prev_close = ts,c
            continue
        ctx['day_range_pct'] = day_range
        ctx['weekly_approach'] = None if level is None or prev_close is None or gap else int(abs(c-level)<abs(prev_close-level))
        if fixed and ts+MINUTE >= fixed['available_ms']:
            level = fixed['price']
            ctx['level_distance_pct'] = 100*abs(c-level)/level
            if prev_close is not None and not gap and ts>=fixed['available_ms']:
                ctx.update(level_approach=int(abs(c-level)<abs(prev_close-level)),
                           level_cross_up=int(prev_close<=level<c),level_cross_down=int(prev_close>=level>c))
        prev, prev_close = ts,c
        if rule['kind'] == 'series':
            value = ctx[rule['field']]
            eligible += value is not None
            op = rule['operation']
            x = value if op == 'summary' else (value-old if value is not None and old is not None else None)
            if op == 'log_return':
                x = math.log(value)-math.log(old) if value is not None and old is not None and min(value,old)>0 else None
            old = value
            if x is not None:
                n += 1; err=x-mean; mean += err/n; m2 += err*(x-mean)
                minimum = x if minimum is None else min(minimum,x); maximum = x if maximum is None else max(maximum,x)
            continue
        eligible += all(ctx.get(f) is not None for f in fields)
        if not trade and matches(rule['when'],ctx):
            name = rule['side']
            side = 1 if name == 'long' else -1 if name == 'short' else 0
            if name=='sma_cross':
                side = ctx['sma_cross_up'] - ctx['sma_cross_down']
            if name in ('toward','away') and level is not None and level != c:
                side = (1 if level > c else -1) * (1 if name=='toward' else -1)
            if side:
                parts = [f'{f}={ctx[f]:.6g}' for f in fields if ctx.get(f) is not None]
                label = 'Выбранный уровень' if fixed else 'Недельный уровень'
                pending = side, ' · '.join(([f'{label} {level:.6g}'] if level is not None else [])+parts), regime,None,ts+MINUTE
    if trade:
        finish(last+MINUTE,prev_close,'END_OF_DATA')
    result = dict(first_ms=first,through_ms=last,bars=bars,missing_minutes=missing,source_ready_minutes=eligible,
                trades=count,wins=wins,net_pnl=pnl,fees=fees,funding=funding,max_drawdown=max_drawdown,
                by_range=by_range,high_range_pct=HIGH_RANGE_PCT,
                exit_reasons=dict(exits),skipped=dict(skips),trading_authorized=False,
                series=None if rule['kind']!='series' else dict(samples=n,mean=mean if n else None,
                    std=math.sqrt(max(0,m2/(n-1))) if n>1 else None,min=minimum,max=maximum))
    if smc:
        result['smc'] = smc.diagnostics()
        result['source_ready_minutes'] = None
    return result


def run_files(directory):
    root = Path(directory)
    rule, fields = normalize((root/'instructions.txt').read_text(encoding='utf-8'))
    with (root/'minutes.csv').open(newline='',encoding='utf-8') as data, (root/'rule_trades.jsonl').open('w',encoding='utf-8') as trades:
        rows = ((int(r[0]), [float(v) if v else None for v in r[1:]]) for r in csv.reader(data))
        result = run(rows,rule,fields,lambda trade: trades.write(json.dumps(trade,ensure_ascii=False)+'\n'))
    (root/'result.json').write_text(json.dumps(result,allow_nan=False),encoding='utf-8')
