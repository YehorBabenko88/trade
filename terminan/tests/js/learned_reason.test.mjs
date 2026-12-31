import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import * as R from '../../terminan/static/strategy_reason.js';
import * as L from '../../terminan/static/learned_reason.js';
const read = f => fs.readFileSync(new URL('../../../math/scripts/strategy_audit/' + f, import.meta.url), 'utf8');

test('every source, mode and adapter of the audit has words', () => {
  const short = /SHORT = \{([\s\S]*?)\}/.exec(read('moving_report.py'))[1];
  const codes = [...short.matchAll(/: "(\w+)"/g)].map(m => m[1]);
  assert.ok(codes.length >= 12);
  for (const c of codes) { assert.equal(R.parse(`${c}1_LEARNED`).learned, 'MODEL', c); assert.doesNotMatch(R.title(`${c}1_X_WF`), /undefined/); }
  assert.deepEqual(Object.keys(L.MODES), /MODES = \((.*)\)/.exec(read('run_moving.py'))[1].match(/\w+/g));
  const spaces = read('hypothesis_spaces.py'), block = spaces.slice(spaces.indexOf('SPACES = {'), spaces.indexOf('MARKET = '));
  for (const m of block.matchAll(/^ {4}"(\w+)":/gm)) assert.notEqual(L.inputName(m[1] + '.x'), m[1] + '.x', m[1]);
});
test('names of other families are not taken', () => {
  for (const other of ['UT_POC_1H_ALL_BASE', 'GRID_N_SHIFT_LEVEL_BEST', 'NN_SELF_24H_WF', 'LS_LVL_1D_SWEEP_F_BASE', 'BO_BREAK_ALL_BASE', 'HY_001_07_BASE']) assert.equal(L.parse(other), null, other);
  assert.equal(R.parse('UT1_UT_POC_1H_ALL_BASE_WF').variant, 'UT_POC_1H_ALL_BASE'); assert.equal(R.parse('PORTFOLIO_ONE_MOVING').moving, true); assert.equal(R.levelName(R.parse('PORTFOLIO_ONE')), 'цена решения');
});
test('rules of other traders in words', () => {
  const code = read('trader_rules.py'), list = n => new RegExp(n + '[^=]*= (?:\\()?\\(([^)]*)\\)').exec(code)[1].match(/\w+/g);
  assert.deepEqual(Object.keys(L.WHOM), list('WHOM, MODELS'));
  for (const e of ['median', 'wide', 'time', 'patient']) assert.ok(code.includes(`"${e}"`) && /10 % самых/.test(L.setting(`10%/${e}`)), e);
  const p = R.parse('TR_LEAD_TREE_WF');
  assert.deepEqual([p.learned, p.name], ['PEOPLE', 'TR_LEAD_TREE']); assert.match(R.title('TR_LEAD_TREE_WF'), /ведущие трейдеры OKX.*по прошлому/);
  const e = R.reason('TR_LEAD_TREE_WF', {signal_ms: 1.7e12, side: 1, score: .71, values: {delta_15m: .1, basis: null}, checks: ['learned_after_history']});
  assert.match(e.setup, /лонг/); assert.match(e.rule, /71 %/); assert.deepEqual(e.others, [['Дельта 15 мин, по сделке', '+10,0 %']]);
  const s = L.summary(p, {verdict: 'убыточна', learned: {entries: 9, traders: 2, auc_strangers: .6, rule: [['ret_4h', '<=', -.01]]}, random_control: {net_bps: -15}, walk_forward: {trades: 3, net_bps: -9, net_ci: [-12, -6]}, holdout: {trades: 1, net_bps: 5, net_ci: [1, 9]}}).join(' ');
  assert.match(s, /AUC 0,60.*ret_4h <= -0.01.*Случайные входы: -0,150 %.*не проверка/);
});
test('entries and records in words', () => {
  const base = {signal_ms: 1.7e12, side: -1, source: 'untouched_levels', source_version: '1.0', source_variant: 'UT_X', values: {}};
  const move = R.reason('UT1_UT_X_WF', {...base, mode: 'LADDER', distance_bps: 85, moves: 3, checks: ['same_exit']});
  assert.match(move.setup, /шорт.*untouched_levels 1\.0, вариант UT_X/); assert.match(move.rule, /стоп и цель вместе.*0,85 %.*3/);
  const model = R.reason('UT1_LEARNED', {...base, forecast_bps: 12.5, because: {delta_15m: -.2, 'ZETA.stays': .4, stop_bp: 100, basis: null}, checks: ['past_only']});
  assert.match(model.setup, /ждала \+0,125 %/); assert.deepEqual(model.others, [['Дельта 15 мин, по сделке', '-20,0 %'], ['следы и дзета-функция переходов (stays)', '0,40'], ['расстояние до стопа', '1,00 %'], ['Базис, по сделке', 'нет данных']]);
  const text = L.summary(R.parse('UT1_X_WF'), {verdict: 'убыточна', default: 'LADDER/2atr', whole_history: {trades: 5, net_bps: -3, net_ci: [-9, 2], original_net_bps: -7}, walk_forward: {trades: 4, net_bps: -2, net_ci: [-5, 1], better_than_fixed_bps: [1, -1, 3]}, holdout: {}}).join(' ');
  assert.match(text, /-0,030 %.*Со своим выходом стратегии: -0,070 %.*неподвижных.*\+0,010 %.*сделок нет/);
  assert.match(L.summary(R.parse('PORTFOLIO_ONE'), {verdict: 'убыточна', without_model: {net_bps: -10, trades: 9, sealed_bps: -8, sealed_trades: 3}, walk_forward: {trades: 2, net_bps: 1, net_ci: [0, 2]}, holdout: {trades: 1, net_bps: 1, net_ci: [0, 2]}}).join(' '), /Без отбора: -0,100 %.*2026 год без отбора: -0,080 %/);
  assert.equal(L.setting('TRAIL/4atr'), 'стоп идёт за ценой, цели нет, расстояние 4 × часовой размах'); assert.equal(L.setting('MELT/10bp').endsWith('0,10 %'), true); assert.equal(L.setting('forecast>5bp'), 'прогноз выше 0,050 %');
});
