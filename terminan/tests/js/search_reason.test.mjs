import {test} from 'node:test';
import assert from 'node:assert/strict';
import * as R from '../../terminan/static/strategy_reason.js';
import * as S from '../../terminan/static/search_reason.js';
import {novelty, runOf, searched} from '../../terminan/static/results.js';

test('names of pairs and of finds', () => {
  assert.equal(R.title('HP_MARKET_LIQ_TRAIL_WF'), 'лонг и шорт: обе стороны сразу по рынку · без стопа, до ликвидации · после прибыли одной стороны за другой идёт стоп · параметры по прошлому');
  assert.equal(R.title('AS_002_07'), 'автопоиск: находка 7 проверки 2'); assert.equal(runOf('auto_search', 'AS_002_07'), 'AS_002_07');
  for (const other of ['HP_MARKET_SL_OTHER_WF', 'AS_1', 'UT_POC_1H_ALL_BASE', 'WL_ALL']) assert.equal(S.parse(other), null, other);
  assert.equal(R.levelName(R.parse('HP_STOP_SL_BOTH_BASE')), 'цена входа');
});
test('settings, entries and exits in words', () => {
  assert.equal(S.setting('STOP0.2/tp1/sl0.5/TRAIL'), 'стоп-заявки по обе стороны от цены на 0,2 %, прибыль 1 %, стоп 0,5 %, после прибыли одной стороны за другой идёт стоп');
  assert.equal(S.setting('MARKET/tp0.3/10x/BOTH'), 'обе стороны сразу по рынку, прибыль 0,3 %, плечо 10x без стопа, без хеджа, каждая сторона до своего выхода');
  assert.equal(S.entry('CLOCK'), 'каждые 4 часа, без сигнала'); assert.equal(S.entry('KNOWN_FIB_618'), 'классический метод: Фибоначчи 0,618'); assert.equal(S.entry('MATH_HY_001_07'), 'гипотеза движка: 1.7');
  assert.equal(S.entry('POOL_MATH_012'), 'редкие формулы движка вместе, раунд 12'); assert.match(S.entry('POOL_NN'), /^редкие стратегии вместе: [а-яё]/i);
  assert.equal(S.exit(['FIX', .01, .005, 240]), 'прибыль 1 %, стоп 0,5 %, не дольше 4 ч'); assert.equal(S.exit(['FIX', 0, 0, 10080]), 'не дольше 7 дн'); assert.equal(S.exit(['OWN']), 'как у самой стратегии');
  assert.equal(S.exit(['LIQ', .02, 25, 43200]), 'прибыль 2 %, без стопа, плечо 25x до ликвидации'); assert.match(S.exit(['PAIR', .01, 0, 10, 'EVEN']), /^лонг и шорт вместе, прибыль 1 %, плечо 10x без стопа/); assert.match(S.exit(['TRAIL', .007, 10080]), /на 0,7 %/);
});
test('why a trade was entered', () => {
  const pair = R.reason('HP_MARKET_SL_BOTH_BASE', {signal_ms: 1.7e12, side: -1, setting: 'MARKET/tp1/sl0.5/BOTH', leg: 1, why: 1, values: {}, checks: ['fill_price']});
  assert.match(pair.setup, /лонг и шорт одновременно, это шорт/); assert.match(pair.rule, /сигнала нет.*взяла прибыль/); assert.deepEqual(pair.checkNames, ['цена входа есть в минуте']);
  const d = R.reason('AS_001_01', {signal_ms: 1.7e12, side: 1, method: 'CLOCK', exit: ['OWN'], because: [['delta_15m', 5, .3, null], ['ROUGH.price_delta@60*', 1, -.8, 'сигнатуры путей: цена опережает дельту']], values: {}, checks: ['past_only', 'closed_before_taught']});
  assert.deepEqual(d.conditions.map(c => c.text), ['Дельта 15 мин, по сделке: очень высоко', 'сигнатуры путей: цена опережает дельту: очень низко']); assert.match(d.rule, /как у самой стратегии/);
});
test('records in words', () => {
  const p = R.parse('AS_001_01'), r = {verdict: 'преимущество не доказано', method: 'CLOCK', exit: ['OWN'], conditions: [['hour', 3, [8, 13, 21, null], null]], confirmed: false, walk_forward: {trades: 200, net_bps: 5}, holdout: {trades: 3, net_bps: -4}, fresh: {trades: 0}};
  assert.match(S.summary(p, r, R.FEATURES).join(' '), /Вход: каждые 4 часа.*день США.*\+0,050 %.*Порог не пройден.*−0,040 %.*Новых сделок.*нет/);
  const pair = S.summary(R.parse('HP_MARKET_SL_BOTH_WF'), {verdict: 'убыточна', default: {trades: 9, net_bps: -20, win_rate: .5, setting: 'MARKET/tp1/sl0.5/BOTH'}, walk_forward: {trades: 5, net_bps: -10, win_rate: .4}, holdout: {trades: 0}});
  assert.match(pair.join(' '), /убыточна.*−0,200 % на пару.*−0,100 % на пару.*2026 год: пар нет/);
  for (const [q, rows] of [[p, [{config: 'check', trades: 1, net_bps: 1, win_rate: 1}]], [R.parse('HP_MARKET_SL_BOTH_WF'), [{config: 'MARKET/tp1/sl0.5/BOTH', trades: 1, net_bps: 1}]]]) { const [head, [row]] = S.settingRows(q, rows); assert.equal(head.length, row.length); }
});
test('the paragraph of the search says when luck does as well, and promises nothing', () => {
  const r = {tried: 1_000_001, methods: 200, conditions: 900, exits: 73, best: 3.2, luck: 4.1, tested: 0, confirmed: 0, left: 0};
  assert.match(searched(r), /не сильнее того, что даёт случайность \(3,2 против 4,1\).*не дошло ни одно/);
  assert.match(searched({...r, best: 5, tested: 3, confirmed: 1, left: 4}), /сильнее того, что даёт случайность \(5,0 против 4,1\).*проверены 3, подтвердилось 1\. Сейчас идёт новый перебор, осталось входов: 4/);
  assert.equal(novelty({methods: 3, conditions: 0, exits: 2}), 'входов: 3, выходов: 2'); assert.equal(novelty({}), 'ничего');
});
