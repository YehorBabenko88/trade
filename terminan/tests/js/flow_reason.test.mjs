import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {FLOW, FOOTPRINT, parse, setting, settingRows} from '../../terminan/static/flow_reason.js';
import '../../terminan/static/strategy_reason.js';

const R = globalThis.TerminanStrategyReason, T = 1.7e12;
const python = f => readFileSync(new URL(`../../../math/scripts/strategy_audit/${f}.py`, import.meta.url), 'utf8');
const list = (text, name) => new RegExp(`^${name}(?:, \\w+)* = \\(([^)]*)\\)`, 'm').exec(text)[1].match(/[A-Za-z0-9_]+/g);

test('every set-up, context and setting of the audit has words, and no other set-up does', () => {
  const fp = python('footprint'), run = python('run_footprint'), flow = python('run_flow');
  assert.deepEqual(list(fp, 'SETUPS'), Object.keys(FOOTPRINT));
  assert.deepEqual(list(flow, 'SETUPS'), Object.keys(FLOW));
  for (const tf of ['5M', '15M', '1H', 'VOL', 'RANGE']) for (const c of list(run, 'CONTEXTS')) assert.ok(parse(`FP_${tf}_STACK3_${c}_WF`), c);
  for (const f of list(flow, 'FILTERS')) assert.ok(parse(`FL_TAIL_${f}_BASE`), f);
  for (const way of ['hold', 'even', 'trail', 'check', 'all', 'half', 'flow']) for (const goal of ['1r', '2r', '3r', 'next', 'own']) assert.doesNotMatch(setting(`${goal}/${way}`), /undefined|\//);
  assert.equal(setting('tp1.15/10x/open'), 'цель 1,15 %, плечо 10, без срока');
  assert.equal(setting('tpNEXT/3x/7d'), 'цель на следующем уровне, плечо 3, до 7 дн');
  for (const bad of ['FP_1H_NOTHING_ANY_WF', 'FL_TAIL_SOME_WF', 'LQ_NOTHING_NEAR_F_WF']) assert.equal(parse(bad), null);
});

test('a footprint trade shows its zone and POC', () => {
  const run = 'FP_15M_STACK3_LEVEL_WF', d = {setup: 'STACK3', setting: '2r/trail', side: 1, signal_ms: T + 9e5, bar_ms: T, bar_end_ms: T + 9e5, zone: [100, 104], poc: 102, last_stop: 101, level: 'vwap', values: {delta: 12.5, volume: 90}, checks: ['fill_price']};
  assert.equal(R.title(run), 'стопка дисбалансов ×3 · 15м · у уровня · параметры по прошлому');
  const r = R.reason(run, d);
  assert.match(r.setup, /Зона 100–104, POC 102, рядом VWAP дня/); assert.match(r.rule, /стоп идёт за ценой.*последний стоп 101/);
  assert.deepEqual(r.checkNames, ['цена входа была на рынке']);
  assert.deepEqual(R.zone(run, d), {kind: 'дисбаланс 15м', low: 100, high: 104, known_ms: T});
  assert.deepEqual(R.shape(run, d).lines, [{points: [[T, 102], [T + 9e5, 102]], text: 'POC', main: false}]);
});

test('a flow trade shows its level, a liquidated one its situation', () => {
  const d = {setup: 'ABSORB', setting: '1r/half', side: -1, signal_ms: T, level: 200, low: 201, high: null, level_type: 'ROUND', last_stop: 202, values: {rate_x: 4.2, bought: .8, hot: 1.1, book: .1, range_bp: 20, wall_x: 0}, checks: []};
  const r = R.reason('FL_ABSORB_HOT_BASE', d);
  assert.match(r.setup, /Шорт.*круглая тысяча 200/); assert.match(r.rule, /^Половина/); assert.equal(r.others.length, 4);
  assert.equal(R.shape('FL_ABSORB_HOT_BASE', d).lines.length, 2);
  assert.equal(R.zone('FL_ABSORB_HOT_BASE', d), null);
  const run = 'LQ_LVL_1D_FAILED_F_BASE';
  assert.match(R.title(run), /экстремум 1д: ложный пробой.*плечо 10/);
  const l = R.reason(run, {level: 100, born_ms: T, signal_ms: T + 1, side: 1, values: {}, checks: ['margin_is_the_most_lost']});
  assert.match(l.rule, /ликвидация/); assert.deepEqual(l.checkNames, ['потеряно не больше залога']);
  const text = R.summary(parse(run), {verdict: 'убыточна', default: {trades: 10, net_bps: -20, gross_bps: -10, stop_rate: .11, usual_bps: -19}, holdout: {trades: 2, net_bps: -5, stop_rate: 0}}).join(' ');
  assert.match(text, /ликвидировано 11,0 %.*любой другой момент/);
  assert.equal(settingRows(null, [{config: 'tp4/2x/open', trades: 1, net_bps: 1, win_rate: .5}])[1][0][0], 'цель 4 %, плечо 2, без срока');
});
