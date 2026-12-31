import {test} from 'node:test';
import assert from 'node:assert/strict';
import * as R from '../../terminan/static/strategy_reason.js';
import * as W from '../../terminan/static/winners_reason.js';
import {contrast, repeated} from '../../terminan/static/results.js';

test('every kind of strategy has a name in words', () => {
  const names = {WL_SIT_TOUCH1_F: 'уровни без стопов: первое касание, вход на отскок', WL_KNOWN_FIB_618: 'классический метод: Фибоначчи 0,618', WL_SMC_SMC_OB: 'смарт-мани: ордер-блок', WL_FOOT_UNFIN: 'кластеры: незавершённый аукцион',
    WL_FLOW_TAIL: 'поток заявок: возврат после прострела', WL_GRID_GRID_L_WAIT: 'сетки: сетка лонг, без стопа, ждёт возврата', WL_SCALP_BO_BREAK: 'скальпинг: пробой уровня', WL_UR_POC_1D_BOUNCE: 'отскок от непробитого уровня: POC 1д',
    WL_UT_LVL_4H: 'к непробитому уровню: экстремум 4ч', WL_MATH_HY_001_07: 'гипотеза движка: 1.7', WL_LEV_LOW_TP20: 'вход у уровней: LOW_TP20'};
  for (const [run, words] of Object.entries(names)) { assert.equal(W.strategy(R.parse(run)), words); assert.match(R.title(run), /отбор по прошлым/); }
  for (const other of ['UT_POC_1H_ALL_BASE', 'LS_LVL_1D_SWEEP_F_BASE', 'PORTFOLIO_ONE', 'SIT1_LEARNED']) assert.equal(W.parse(other), null, other);
});
test('conditions in words', () => {
  const c = p => W.condition(p, R.FEATURES);
  assert.equal(c({feature: 'delta_15m', piece: 5, lo: .2, hi: null}), 'Дельта 15 мин, по сделке: от +20,0 %'); assert.equal(c({feature: 'speed_x', piece: 1, lo: null, hi: .5}), 'Скорость ленты 15 мин к обычной: меньше ×0,50');
  assert.equal(c({feature: 'LVL_1D_front', piece: 3, lo: .5, hi: 1}), 'До нетронутого экстремума 1д впереди, в ходах за сутки: 0,50 … 1,00');
  assert.equal(c({feature: 'hour', piece: 3, lo: 13, hi: 21}), 'день США (13–21 UTC)'); assert.equal(c({feature: 'wall_front', piece: 2, lo: .5, hi: null}), 'Плотность на пути: есть'); assert.equal(c({feature: 'volume_x', piece: 1}), 'Объём 15 мин к обычному: очень низко');
});
test('an entry and a record', () => {
  const d = R.reason('WL_KNOWN_FIB_618', {signal_ms: 1.7e12, side: 1, source: 'known_methods', source_version: '1.0', source_variant: 'K', because: [['delta_15m', 5, 1], ['volume_x', 1, -1], ['hour', 2]], values: {}, checks: ['past_only', 'closed_before_taught']});
  assert.match(d.setup, /лонг.*known_methods 1\.0/); assert.deepEqual(d.conditions, [{ok: true, text: 'Дельта 15 мин, по сделке: очень высоко'}, {ok: false, text: 'Объём 15 мин к обычному: очень низко — довод против'}, {ok: null, text: 'утро Европы (8–13 UTC)'}]); assert.deepEqual(d.others, []);
  const rec = {verdict: 'убыточна', winners: 10, losers: 20, covered: {first: '2020-03-25', last: '2026-12-29'}, same_share: .95, patterns: [{feature: 'delta_15m', piece: 5, lo: .2, hi: null, kind: 'good', of_winners: .3, of_losers: .2}], before: {net_bps: -12, win_rate: .3, trades: 9},
    whole_history: {net_bps: -8, win_rate: .35, trades: 3}, sealed_before: {net_bps: -10}, holdout: {trades: 2, net_bps: -9}, rules: {TOP: {better: true}}};
  const text = W.summary(R.parse('WL_KNOWN_FIB_618'), rec, R.FEATURES).join(' ');
  assert.match(text, /совпадают в среднем на 95,0 %.*от \+20,0 % \(30,0 % прибыльных, 20,0 % убыточных\).*было −0,120 %.*стало −0,080 %.*надёжное.*2026 год: было −0,100 %, стало −0,090 %/);
  assert.match(W.summary(R.parse('WL_KNOWN_FIB_618'), {...rec, rules: {}}).join(' '), /Сделок мало/);
  const [head, rows] = W.settingRows(null, [{config: 'LUCK', trades: 1, net_bps: 1, win_rate: .5}, {config: 'ALL', trades: 2, net_bps: -1, win_rate: .5}, {config: 'TOP', trades: 1, net_bps: 1, win_rate: .5, better_by_bps: 2, better: true}]);
  assert.equal(head.length, rows[0].length); assert.deepEqual(rows.map(r => r[0].split(' ')[0]), ['все', 'лучшая', 'контроль:']); assert.match(rows[1][6], /✓/);
});
test('all strategies in one sentence never promise a profit', () => {
  const r = {strategies: 371, judged: 300, trades: 7_000_001, winners: 3, losers: 4, same_share: .951, better: {TOP: 40, TREE: 55, LUCK: 1}, proven: 0, plus_sealed: [5, 9], common_patterns: [{feature: 'a', side: 'high', good: 9, bad: 1}, {feature: 'b', side: 'low', good: 2, bad: 8}]};
  assert.match(contrast(r), /совпадают примерно на 95 %.*улучшил 40 из 300, модель, которая сочетает условия, — 55, а отбор по случайным условиям — 1\..*доказанно прибыльной не стала ни одна.*не отличить от везения/);
  assert.deepEqual([repeated(r, 'good').map(p => p.feature), repeated(r, 'bad').map(p => p.feature)], [['a'], ['b']]);
});
