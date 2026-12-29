import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import * as R from '../../terminan/static/strategy_reason.js';
import * as Q from '../../terminan/static/research_reason.js';
const read = f => fs.readFileSync(new URL('../../../math/scripts/strategy_audit/' + f, import.meta.url), 'utf8');

test('every situation and way of the audit has words, and no other', () => {
  const py = read('run_situations.py'), names = [...py.slice(py.indexOf('SITUATIONS = ('), py.indexOf('ways = {')).matchAll(/"(\w+)"/g)].map(m => m[1]);
  assert.deepEqual(Object.keys(Q.SITUATIONS), names);
  const ways = Object.fromEntries([...py.slice(py.indexOf('ways = {'), py.indexOf('RULES = ')).matchAll(/"(\w+)": "(\w+)"/g)].map(m => [m[1], m[2]]));
  for (const n of names) assert.deepEqual(Object.keys(Q.SITUATIONS[n][2]).sort(), [...(ways[n] || 'F')].sort(), n);
  for (const s of [...py.slice(py.indexOf('SOURCES = {'), py.indexOf('BOX = ')).matchAll(/"(\w+)":/g)]) assert.ok(R.title(`LS_${s[1]}_TOUCH1_F_BASE`), s[1]);
});
test('names are read through the common entry points', () => {
  assert.equal(R.parse('LS_SWING_4H_RETESTBAD_F_WF').name, 'LS_SWING_4H_RETESTBAD_F'); assert.equal(R.parse('LS_ROUND_NEAR_T_BASE').source, 'ROUND');
  assert.match(R.title('GRID_N_SHIFT_LEVEL_BEST'), /^сетка лонг и шорт сразу · сдвигается за ценой · старт у неперебитого уровня/);
  assert.match(R.title('NN_SELF_24H_WF'), /^самообучающаяся сеть · прогноз на сутки/); assert.match(R.title('NN_META_FREE_WF'), /без стопа/);
  for (const bad of ['LS_LVL_1D_MISS_T_WF', 'GRID_L_WAIT_X_BASE', 'NN_ABC_1H_WF', 'LS_X_NEAR_F_WF', 'DCA_L_HOLD_ALL']) assert.equal(R.parse(bad), null, bad);
  const py = read('run_grids.py');
  for (const s of /STARTS = \((.*)\)/.exec(py)[1].match(/\w+/g)) for (const e of /ENDS = \((.*)\)/.exec(py)[1].match(/\w+/g)) assert.ok(R.title(`GRID_L_${e}_${s}_BASE`));
  for (const m of /PRICE_MODELS = \((.*)\)/.exec(read('run_neural.py'))[1].match(/\w+/g)) assert.ok(R.title(`NN_${m}_4H_BASE`), m);
});
test('entries, settings and records in words', () => {
  const d = {level: 100000, born_ms: 1.7e12, signal_ms: 1.71e12, side: 1, values: {delta_15m: .2, hour: null}, checks: ['fill_price', 'result_adds_up']};
  const r = R.reason('LS_LVL_1D_SWEEP_F_BASE', d);
  assert.match(r.setup, /проколола уровень.*100\s000 — экстремум 1д.*лонг/); assert.equal(r.checks, 2); assert.equal(r.met, true); assert.deepEqual(r.others, [['Дельта 15 мин, по сделке', '+20,0 %']]);
  assert.match(R.reason('GRID_L_WAIT_ALL_BASE', {anchor: 5e4, order: 2, orders: 10, share: .1, side: 1, setting: 'sV/n10/x1.5', signal_ms: 1.7e12, values: {}, checks: []}).rule, /шаг по волатильности, 10 заявок, объём ×1,5/);
  assert.match(R.reason('NN_META_SL_WF', {forecast: .0031, source: 'BOX', situation: 'RETEST', side: -1, signal_ms: 1.7e12, values: {}}).setup, /ждала 0,31 %, шорт\. Сигнал: граница тихих суток, ретест/);
  assert.equal(Q.setting('tpNEXT/nosl/open'), 'цель: следующий уровень, без стопа, без срока'); assert.equal(Q.setting('tp1.15/sl3/30d'), 'цель 1,15 %, стоп 3 %, до 30 дн'); assert.equal(Q.setting('s0.5/n8/x2/d1.5/tp2'), 'шаг 0,5 %, 8 заявок, объём ×2, расстояние ×1,5, цель 2 %');
  const text = Q.summary({research: 'LS'}, {verdict: 'преимущество не доказано', default: {win_rate: .975, net_bps: 104, worst_pct: -1824, most_open: 77, still_open: 60, edge_bps: 5, edge_ci: [-9, 20]}}).join(' ');
  assert.match(text, /прибыльных 97,5 %.*\+1,040 %.*-1824 %.*до 77, не закрылись 60/);
  assert.equal(Q.settingRows({research: 'DCA'}, [{config: 's1/n4/x1/d1/tp2', sharpe: 1, year_pct: 3, drawdown_pct: 4, sealed_pct: -1, sealed_drawdown_pct: 2}])[1][0][4], '-1,00 %');
});
test('a hypothesis of the engine in words', () => {
  const p = R.parse('HY_001_07_BASE');
  assert.equal(p.name, 'HY_001_07'); assert.match(R.title('HY_012_03_BASE'), /гипотеза 12\.3/); assert.equal(R.parse('HY_1_7_BASE'), null); assert.equal(R.levelName(p), 'цена решения');
  const e = R.reason('HY_001_07_BASE', {signal_ms: 1.7e12, side: -1, value: .93, bound: .9, hours: 4, words: '[топология: доля главной впадины, окно 4 дня]', parts: {'[топология]': .5, x: null}, values: {}, checks: ['past_only']});
  assert.match(e.setup, /необычно высоко \(0,93, граница 0,90\): \[топология.*Шорт на 4 ч/); assert.match(e.rule, /\[топология\] = 0,50; x = —/); assert.deepEqual(e.others, []);
  const text = Q.summary(p, {verdict: 'преимущество не доказано', words: 'A', fields: ['топология'], rule: {shape: 'BOTH', way: -1, low: -.9, high: .8, hold: 240}, search: {net_bps: 20, trades: 300},
    walk_forward: {net_bps: -3, trades: 200, usual_bps: -15, p: .4, needed_p: .0025}, holdout: {trades: 0}, engine: {rounds: 2, tried: 40000, tested: 20, confirmed: 0, best_t: 5.1, control_best_t: 4.9}}).join(' ');
  assert.match(text, /высоко \(выше 0,80\) — шорт; необычно низко \(ниже -0,90\) — лонг; выход через 4 ч/); assert.match(text, /случайно: 40,0 %.*меньше 0,250 %/); assert.match(text, /40\s000/);
  const py = read('run_hypotheses.py');
  for (const m of /STOPS = \{(.*)\}/.exec(py)[1].matchAll(/"([^"]+)":/g)) assert.notEqual(Q.settingRows(p, [{config: m[1], trades: 1}])[1][0][0], m[1]);
});
