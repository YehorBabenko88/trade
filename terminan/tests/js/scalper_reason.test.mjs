import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import * as R from '../../terminan/static/strategy_reason.js';
import * as S from '../../terminan/static/scalper_reason.js';
const read = f => fs.readFileSync(new URL('../../../math/scripts/strategy_audit/' + f, import.meta.url), 'utf8');
const D = {side: 1, level: 100000, extreme: null, signal_ms: 1.7e12, values: {level_type: 0, touches: 3, low_slope_bp: 2, pullback_bp: 22, wall_ratio: 4.2, eaten: .7,
  eaten_by_tape: 1.1, burst: 5, imbalance_5s: .4}, checks: ['signal_known', 'result']};

test('scalping variants are read through the common entry points', () => {
  assert.deepEqual(R.parse('BO_BREAK_PREV_DAY_WF'), {scalp: true, name: 'BO_BREAK_PREV_DAY', kind: 'BO', trigger: 'BREAK', rule: 'PREV_DAY', role: 'WF'});
  assert.match(R.title('RV_GRID_FULL_BASE'), /^возврат после выноса, сетка/);
  for (const bad of ['BO_TURN_ALL_BASE', 'RV_TURN_TOUCH_BASE', 'BO_BREAK_ALL']) assert.equal(R.parse(bad), null);
  assert.equal(R.levelName(R.parse('UT_POC_1H_ALL_BASE')), 'неперебитый POC 1ч'); assert.equal(R.levelName(R.parse('BO_BREAK_ALL_BASE')), 'уровень');
});
test('a condition that was not met is shown as such', () => {
  const r = R.reason('BO_BREAK_FULL_WF', D);
  assert.match(r.setup, /закрепилась выше уровня 100\s000 \(экстремум дня\)/);
  assert.deepEqual(r.conditions.map(c => c.ok), [true, true, true, true, false, true, true, true]); assert.equal(r.met, false);
  assert.equal(R.reason('BO_BREAK_WALL_WF', D).met, true);
  const v = {...D.values, spike_pct: 1.2, regained: .1, climax: 6, vwap_dist_pct: -2, absorb: 0, wall_near: 4};
  assert.equal(R.reason('RV_TURN_FULL_BASE', {...D, extreme: 98800, spike_window_s: 300, values: v}).met, true);
});
test('names and bounds are those of the audit script', () => {
  const py = read('run_scalper.py'), names = [...py.slice(py.indexOf('\nFEATURES = ('), py.indexOf('\nF = {')).matchAll(/"(\w+)"/g)].map(m => m[1]);
  assert.deepEqual(Object.keys(S.FEATURES).sort(), names.sort());
  const text = read('scalper_report.py'), code = text.slice(text.indexOf('def conditions'), text.indexOf('def load'));
  const bounds = new Set([...code.matchAll(/f\("(\w+)"\)\)? (>=|<=|>) (-?[\d.]+)/g)].map(m => [m[1], m[2], Number(m[3])].join(' ')));
  bounds.delete('return_24h_pct <= 1.5'); bounds.add('return_24h_pct <= 1.5'); bounds.add('return_24h_pct >= -1.5');
  const shown = new Set(Object.values(S.RULES).flatMap(k => Object.values(k)).flatMap(r => r[1]).filter(t => t[0] !== 'level_type').map(t => t.join(' ')));
  assert.deepEqual([...shown].sort(), [...bounds].sort());
  const checks = /CHECKS = \(([^)]*)\)/.exec(text)[1].match(/\w+/g);
  assert.equal(R.reason('BO_BREAK_ALL_WF', {...D, checks}).checkNames.some(c => /^[a-z_]+$/.test(c)), false);
});

test('the verdict and every setting are told in words', () => {
  const p = S.parse('BO_BREAK_ALL_BASE'), T = globalThis.TerminanStrategyReason;
  const said = T.summary(p, {verdict: 'убыточна', default: 'sl8/m10/fade', whole_history: {trades: 9, win_rate: .07, gross_bps: -.15, net_bps: -12.1}, controls: {random: {gross_bps: .03}}, walk_forward: {trades: 0}, holdout: {trades: 0}});
  assert.equal(said.length, 2); assert.match(said[1], /стоп 8 б\.п\. за уровнем, выход без движения за 10 с.*прибыльных 7 %.*-0,121 %/);
  assert.match(S.setting('1.5%in300s/tp50/sl25/15m'), /^вынос 1,5 % за 5 мин, цель 50 %/);
  const [head, rows] = T.settingRows(p, [{config: 'sl3/m0/half', trades: 5, net_bps: -20, win_rate: .1, sealed_trades: 0, sealed_bps: null}, {config: 'sl8/m5/tp1.5', trades: 4, net_bps: -3, win_rate: .2, sealed_trades: 1, sealed_bps: 2}]);
  assert.equal(head.length, rows[0].length); assert.match(rows[0][0], /цель 1,5 %/); assert.equal(rows[1][5], '—');
});
