import test from 'node:test';
import assert from 'node:assert/strict';
import {chosen, frame, gain, money, share, told, VIEWS} from '../../terminan/static/rating.js';

const group = o => ({settings: 1000, names: 20, trades: 5000000, taken: 9, in_profit: 120, ruined: 700, liquidations: 4321, with_liquidation: 401, median_balance: 90, best_balance: 12208, ...o});
const r = {rules: {deposit: 1000, margin: 100, leverage: 10, least_trades: 100, deepest_fall_pct: 50}, total: group(), steady: [], steady_settings: 0, leaders: [], most_liquidated: [], walked: null,
  choice: {chosen: {accounts: 40, in_profit_2026: 9, median_2026: -80}, chosen_with_profit_before: {accounts: 20, in_profit_2026: 5, median_2026: -60.4}, all: {accounts: 800, in_profit_2026: 240, median_2026: -50}},
  luck: {coin: group({settings: 480, in_profit: 12, best_balance: 1500})}};
const plain = t => t.replaceAll('\u00a0', ' ');

test('the table is told with its own numbers', () => {
  const t = plain(told(r));
  assert.match(t, /1 000 USDT, 100 USDT на сделку, плечо 10\. Всего 1 000 счетов и 5 000 000 сделок\./);
  assert.match(t, /В плюсе закончили 120 \(12 %\), разорились 700 \(70 %\)\. Ликвидаций 4 321, они были на 401 счёте\./);
});
test('a choice on the past that did not help is called so', () => {
  const t = plain(chosen(r));
  assert.match(t, /5 из 20 \(25 %\), обычный итог года −60 USDT/); assert.match(t, /30 % и −50 USDT, то есть выбор по прошлому не помог/); assert.match(t, /монета, в плюсе 3 %, лучший дошёл до 1 500 USDT/);
  assert.doesNotMatch(chosen({...r, choice: {...r.choice, all: {...r.choice.all, median_2026: -90}}}), /не помог/);
  assert.equal(chosen({...r, choice: null}), '');
});
test('numbers and frames', () => {
  assert.equal(plain(gain(1234.4)), '+1 234'); assert.equal(gain(-.2), '0'); assert.equal(gain(-51), '−51'); assert.equal(money(null), 'нет данных');
  assert.equal(share(1, 300), '0,3 %'); assert.equal(share(0, 0), '0 %'); assert.equal(share(1, 2), '50 %');
  assert.equal(frame('30m'), '30 мин'); assert.equal(frame('1mo'), '1 мес'); assert.equal(frame('range'), 'по ходу цены'); assert.equal(frame('-'), 'без таймфрейма');
});
test('an empty selection says so instead of promising', () => { assert.equal(VIEWS.steady[2](r), 'Ни одна настройка не прошла отбор.'); assert.deepEqual(VIEWS.walked[1](r), []); });
