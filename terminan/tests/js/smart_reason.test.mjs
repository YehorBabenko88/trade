import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import '../../terminan/static/strategy_reason.js';
import {SETUPS, setting} from '../../terminan/static/smart_reason.js';
const R = globalThis.TerminanStrategyReason, python = readFileSync(new URL('../../../math/scripts/strategy_audit/run_smart.py', import.meta.url), 'utf8');
const list = name => [...new RegExp(`^${name} = \\(([^)]*)\\)`, 'm').exec(python)[1].matchAll(/"(\w+)"/g)].map(m => m[1]);

test('every strategy of run_smart.py has its words', () => {
  assert.deepEqual(Object.keys(SETUPS).sort(), list('SETUPS').sort());
  for (const s of Object.keys(SETUPS)) for (const tf of ['5M', '15M', '1H', '4H']) for (const role of ['BASE', 'WF']) {
    const run = `${['FILL', 'GO'].includes(s) ? 'GAP' : 'SMC'}_${tf}_${s}_${role}`;
    assert.equal(R.parse(run).smart, run.slice(0, 3)); assert.ok(R.title(run).includes(SETUPS[s][0]));
  }
  assert.match(R.title('GAP_CME_FILL_WF'), /гэп выходных CME: на закрытие/);
  for (const bad of ['SMC_1H_FILL_WF', 'GAP_1H_OB_WF', 'SMC_CME_OB_WF', 'SMC_1H_NOPE_WF', 'SMC_1H_OB']) assert.equal(R.parse(bad), null);
});
test('an entry, its zone and its record in words', () => {
  const d = {signal_ms: 1.7e12, side: 1, zone: [40000, 40100], born_ms: 1.69e12, known_ms: 1.695e12, confirmed: true, values: {}, checks: ['known_before_fill', 'result_adds_up']};
  const r = R.reason('SMC_1H_OB_WF', d);
  assert.match(r.setup, /ордер-блок.*40\D000–40\D100, лонг/); assert.equal(r.checks, 2);
  assert.deepEqual(R.zone('SMC_1H_OB_WF', d), {kind: 'OB 1ч', low: 40000, high: 40100, known_ms: 1.69e12});
  assert.equal(R.zone('HY_001_01_BASE', d), null);
  assert.equal(setting('confirm/pool'), 'вход после подтверждающей свечи, цель у стопов за противоположной вершиной');
  const p = R.parse('GAP_1H_FILL_BASE'), text = R.summary(p, {verdict: 'убыточна', default: 'touch/full', whole_history: {trades: 1234, net_bps: -12}, walk_forward: {trades: 5, net_bps: -10, net_ci: [-20, 1]}, holdout: {trades: 0}, closing: {gaps: 100, closed: .7, other_side: .69, size_bps: 20}}).join(' ');
  assert.match(text, /вся история: -0,120 % на сделку, сделок 1.234/);
  assert.match(text, /70,0 % закрылись.*69,0 %/);
  assert.equal(R.settingRows(p, [{config: 'touch/half', trades: 3, net_bps: 1, win_rate: .5, sealed_bps: null}])[1][0][0], 'вход сразу, цель: половина гэпа');
});
