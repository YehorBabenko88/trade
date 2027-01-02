import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {ACCOUNTS, parse, reason, setting, summary, title} from '../../terminan/static/accounts_reason.js';
import '../../terminan/static/strategy_reason.js';

const R = globalThis.TerminanStrategyReason;

test('every strategy of accounts.py has words, and no other', () => {
  const source = readFileSync(new URL('../../../math/scripts/strategy_audit/accounts.py', import.meta.url), 'utf8');
  const names = [...source.match(/DEFAULTS = \{([^}]*)\}/)[1].matchAll(/"([A-Z_]+)":/g)].map(m => m[1]);
  const refs = [...source.match(/plans = \{([^}]*)\}/)[1].matchAll(/"([A-Z_]+)":/g)].map(m => m[1]);
  assert.deepEqual([...names, ...refs, 'REBALANCE'].sort(), Object.keys(ACCOUNTS).sort());
});

test('names, settings and reasons', () => {
  assert.equal(parse('PF_NOTHING_WF'), null);
  assert.equal(title(parse('PF_DCA_DIP')), 'покупка каждую неделю на спаде');
  assert.equal(R.title('PF_TREND_LS_WF'), 'тренд с заданным риском · параметры по прошлому');
  assert.equal(setting(parse('PF_TREND_LS'), '28+90+365/0.3'), 'сроки 28, 90, 365 дней, риск 30 % в год');
  assert.equal(setting(parse('PF_CARRY'), '21/0.5'), 'средняя выплата за 21 раз выше 0,005 %');
  const d = {signal_ms: 1.7e12, side: -1, method: 'MAKER', part: 'WF', values: {}, checks: ['result_adds_up']};
  assert.match(R.reason('PF_MAKER_WF', d).setup, /насквозь\. Шорт/);
  assert.deepEqual(reason(parse('PF_MAKER_WF'), d).checkNames, ['результат сходится']);
  assert.match(summary(parse('PF_HOLD'), {put_in: 1, end: 12.5, years: 6.8, deepest_fall_pct: 77}).join(' '), /вложено 100 \$, в конце 1250 \$/);
  assert.match(summary(parse('PF_CARRY'), {verdict: 'мало данных'}).join(' '), /на споте другой биржи/);
});
