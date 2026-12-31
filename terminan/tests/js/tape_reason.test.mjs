import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {FILTER, MANAGE, TAPE, WAY, setting} from '../../terminan/static/tape_reason.js';
import {runOf} from '../../terminan/static/results.js';
import '../../terminan/static/strategy_reason.js';

const R = globalThis.TerminanStrategyReason, python = f => readFileSync(new URL(`../../../math/scripts/strategy_audit/${f}.py`, import.meta.url), 'utf8');
const words = text => text.match(/[A-Za-z0-9]+/g);

test('every set-up, way, filter and setting of the audit has words, and nothing else does', () => {
  const code = python('run_tape'), setups = words(/^SETUPS = \(([^*]*)\*/m.exec(code)[1]);
  assert.deepEqual(Object.keys(TAPE), [...setups, ...Array.from({length: 12}, (_, k) => `SHAPE${String(k + 1).padStart(2, '0')}`)]);
  const [, ways, filters] = /^WAYS, FILTERS = \(([^)]*)\), \(([^)]*)\)/m.exec(code), [, stops, , targets, how] = /^STOPS, HOLDS, TARGETS, MANAGE = \(([^)]*)\), \(([^)]*)\), \(([^)]*)\), \(([^)]*)\)/m.exec(code);
  assert.deepEqual(words(ways), Object.keys(WAY)); assert.deepEqual(words(filters), Object.keys(FILTER)); assert.deepEqual(words(how).sort(), Object.keys(MANAGE).sort());
  for (const s of words(stops)) for (const t of words(targets)) for (const m of words(how)) assert.doesNotMatch(setting(`s${s}/${t}r/${m}`), /undefined|\//);
  for (const s of Object.keys(TAPE)) for (const w of Object.keys(WAY)) for (const f of Object.keys(FILTER)) assert.ok(R.title(`TP_${s}_${w}_${f}_WF`), s);
  for (const bad of ['TP_NOTHING_WITH_ALL_WF', 'TP_ACC3_WITH_ALL', 'MM_FLUID_10m_1X', 'MM_ALL', '']) assert.equal(R.parse(bad), null, bad);
  assert.equal(setting('s8/2r/hold'), 'средний стоп (8 обычных ходов минуты), цель 2 стопа, стоп и цель не двигаются');
});
test('a trade on the tape says what the tape did and which side was taken', () => {
  const d = {setup: 'ACC6', way: 'AGAINST', setting: 's3/1r/calm', side: 1, tape_side: -1, signal_ms: 1.7e12, last_stop: 101.5, values: {speed: 7.2, volume: 9, share: .8, size: 1.2, hot: 1.4, book: -.2, trend: 0, range_bp: 4}, checks: ['fill_price']};
  const r = R.reason('TP_ACC6_AGAINST_ALL_WF', d);
  assert.match(r.setup, /вместо покупок продажи\)\. Лонг против ленты, сигнал 2023-11-14 22:13:20 UTC/); assert.match(r.rule, /Близкий стоп.*лента успокоилась; последний стоп 101,5/);
  assert.deepEqual(r.checkNames, ['цена входа была на рынке']); assert.deepEqual(r.others[0], ['Скорость ленты к обычной', '×7,2']);
});
test('a forecast of the flow, records and tables', () => {
  const run = 'MM_FLUID_10M_2X', p = R.parse(run);
  assert.equal(R.title(run), 'жидкость под давлением покупок и продаж · прогноз на 10 минут вдвое больше расходов'); assert.equal(runOf('market_models', run), run); assert.equal(runOf('tape_patterns', 'TP_ACC3_WITH_ALL'), 'TP_ACC3_WITH_ALL_WF');
  assert.match(R.reason(run, {signal_ms: 1.7e12, side: -1, forecast_bp: -25, values: {}, checks: ['past_only']}).setup, /Шорт.*−0,250 % за 10 минут/);
  assert.match(R.summary(p, {verdict: 'мало данных', walk_forward: {trades: 5, net_bps: -128, gross_bps: -116, win_rate: .4, net_ci: [null, null]}, holdout: {trades: 0}}).join(' '), /мало данных.*−1,280 % на сделку, сделок 5.*без расходов −1,160 %.*2026 год: сделок нет/);
  assert.match(R.summary(R.parse('MC_ALL'), {}).join(' '), /не стратегия/);
  const q = R.parse('TP_WAKE_WITH_BOOK_WF');
  assert.match(R.summary(q, {verdict: 'убыточна', whole_history: {trades: 9, net_bps: -10, gross_bps: 1, win_rate: .3}, controls: {random: {net_bps: -11}}, after_signal: {300: [1.5, .5, 2.5, 1]}, walk_forward: {trades: 0}, holdout: {trades: 0}}).join(' '), /Случайные входы.*−0,110 %.*через 5 минут после сигнала: \+0,015 % в сторону ленты.*слишком мало/);
  for (const [a, rows] of [[p, [{config: 'before', trades: 1}]], [q, [{config: 's8/2r/hold', trades: 1, net_bps: 1}]]]) { const [head, [row]] = R.settingRows(a, rows); assert.equal(head.length, row.length); }
});
test('the comparison of winners and losers knows the tape', () => assert.equal(R.title('WL_PRINTS_ACC6_AGAINST'), 'лента: ускорение ленты ×6, против ленты · отбор по прошлым сделкам'));
