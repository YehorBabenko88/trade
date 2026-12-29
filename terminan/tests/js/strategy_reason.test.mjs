import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import * as R from '../../terminan/static/strategy_reason.js';
const D = {mode: 'TOWARD', family: 'POC_1H', target: 100000, target_born_ms: 0, signal_ms: 6e4, signal_price: 101600, needed_away_pct: 1.5, needed_age_days: null,
  values: {delta_15m: .14, move_15m: .001, delta_5m: null, age_h: 80, volatility_rank: 2, imbalance: .3, clusters_4h: 2, candles_1h: 0, ret_7d: .05}, checks: ['signal_before_fill', 'target_untouched']};

test('names of the variants are read back, others are left alone', () => {
  assert.deepEqual(R.parse('UT_POC_1H_DELTA_WITH_BASE'), {mode: 'TOWARD', kind: 'POC', tf: '1H', rule: 'DELTA_WITH', role: 'BASE'});
  assert.deepEqual(R.parse('UR_LVL_1D_BREAK_CANDLES_4H_WF'), {mode: 'BREAK', kind: 'LVL', tf: '1D', rule: 'CANDLES_4H', role: 'WF'});
  for (const bad of ['CL_X_BASE', 'UT_POC_1H_NOPE_BASE', 'UR_POC_1H_ALL_WF', '', null]) assert.equal(R.parse(bad), null);
  assert.match(R.title('UT_POC_1H_DELTA_WITH_BASE'), /^к неперебитому POC 1ч · /);
});

test('the reason states the setup, the rule with its value and the checks', () => {
  const r = R.reason('UT_POC_1H_DELTA_WITH_BASE', D);
  assert.match(r.setup, /ушла на 1,60 % \(нужно от 1,5 %\) от неперебитого POC 1ч/);
  assert.deepEqual(r.conditions, [{ok: true, text: 'Дельта 15 мин, по сделке: +14,0 % (нужно от +10,0 %)'}]);
  assert.equal(r.met, true); assert.equal(r.checks, 2);
  const missing = R.reason('UT_POC_1H_TURNED_BASE', D);           // no value: the condition is shown as not met, never invented
  assert.deepEqual(missing.conditions.map(c => c.ok), [true, false]); assert.equal(missing.met, false);
  assert.equal(R.reason('UT_POC_1H_THREE_AGREE_BASE', D).met, true);
  assert.match(R.reason('UR_POC_1H_BOUNCE_HOT_WF', {...D, needed_age_days: 1}).setup, /Первое касание .* не тронутого 3,3 дн \(нужно от 1 дн\)/);
  assert.equal(R.reason('UT_POC_1H_ALL_BASE', null), null);
});

test('rules are those of the audit script', () => {
  const src = fs.readFileSync(new URL('../../../math/scripts/strategy_audit/run_untouched.py', import.meta.url), 'utf8');
  const block = src.slice(src.indexOf('\nFILTERS = {'), src.indexOf('# ------------------------------------------------------------------ signals'));
  const names = [...block.matchAll(/"([A-Z0-9_]+)": (?:lambda|None)/g)].map(m => m[1]);
  assert.equal(names.length, 33);
  for (const [i, name] of names.entries()) {
    const at = block.indexOf(`"${name}":`), code = block.slice(at, i + 1 < names.length ? block.indexOf(`"${names[i + 1]}":`) : undefined);
    if (name === 'THREE_AGREE') continue;
    const py = [...code.matchAll(/x\["(\w+)"\] (>=|<=|==|>) (-?[\d.]+)/g)].map(m => [m[1], m[2], Number(m[3])]);
    assert.deepEqual(R.RULES[name][1].map(t => [t[0], t[1], t[2]]), py, name);
  }
});
