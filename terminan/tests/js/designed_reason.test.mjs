import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {BASKETS, parse, rows, setting, settingRows, summary, told} from '../../terminan/static/designed_reason.js';
import '../../terminan/static/strategy_reason.js';

const R = globalThis.TerminanStrategyReason;
const python = readFileSync(new URL('../../../math/scripts/strategy_audit/designed.py', import.meta.url), 'utf8');
const span = (trades, sum) => ({trades, net_bps: 12.5, sum_usdt: sum, t_week: 1});
const plan = {periods: {taught: span(40, 900), check: span(20, 50), in_2026: span(0, -10)}, account: {balance: 1940, trades: 60, liquidations: 0, drawdown_pct: 12.1}};

test('every basket has words, and no other', () => {
  const names = [...python.match(/^BASKETS = \{[\s\S]+?\)\}/m)[0].matchAll(/"([A-Z]+)": \(/g)].map(m => m[1]);
  assert.deepEqual([...names, 'TEAM', 'PORTFOLIO'], Object.keys(BASKETS));
  for (const bad of ['DESIGN_4H_toString', 'DESIGN_4H_X_WF', 'DESIGN_1H_TREND', '']) assert.equal(parse(bad), null);
  assert.equal(R.title('DESIGN_4H_RATES_WF'), 'Собранная: Ставки и экономика · 4ч');
});

test('every setting of the grid is told in words', () => {
  const list = k => python.match(new RegExp(`${k}.*`))[0];
  for (const f of ['both', 'trend', 'long']) assert.ok(list('FILTERS, EXITS').includes(`"${f}"`));
  for (const e of ['flip', 'zero', 'trail', '3r']) { assert.ok(list('FILTERS, EXITS').includes(`"${e}"`)); assert.doesNotMatch(setting(`0.2/5d/3atr/trend/${e}`), /undefined|atr/); }
  assert.equal(setting('0.2/5d/2atr/long/zero'), 'перевес голосов от 20 %, сигнал живёт 5 дн, стоп 2 ATR, только лонг, выход, когда голос угас');
  assert.equal(setting('x'), 'x');
  assert.match(settingRows(null, [{config: '0.2/5d/2atr/long/zero', trades: 5, net_bps: 100, win_rate: .5, sealed_bps: null}])[1][0].join('|'), /\+1,00 %\|50,0 %\|—/);
});

test('an entry, a result and the page', () => {
  const t = R.reason('DESIGN_4H_TREND_WF', {signal_ms: 1.7e12, side: -1, values: {vote: -.4}, setting: '0.2/5d/2atr/long/zero', checks: ['result_adds_up']});
  assert.match(t.setup, /шорт/); assert.deepEqual(t.others, [['Перевес голосов', '40 %']]); assert.deepEqual(t.checkNames, ['результат сходится']);
  const s = summary(parse('DESIGN_4H_TREND'), {verdict: 'преимущество не доказано', design: {...plan, chosen: '0.2/5d/2atr/long/zero', luck: {p: .31}}}).join(' ');
  assert.match(s, /не доказано.*\+0,13 %.*сделок 40.*2026 год: сделок нет.*31 случаях/);
  const r = {strategies: [{key: 'TREND', design: {...plan, chosen: '0.2/5d/2atr/long/zero'}}], portfolio: plan, portfolio_capped: plan, luck: {PORTFOLIO: {p: .31}}};
  assert.deepEqual(rows(r).map(x => x.name), ['Тренд', 'Портфель из пяти', 'Портфель без ликвидаций']);
  assert.match(told(r), /1.?940 USDT.*заработано 900 USDT.*годы 40.*31 случаях из 100, поэтому преимущество не доказано/);
});
