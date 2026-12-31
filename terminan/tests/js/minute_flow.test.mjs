import test from 'node:test';
import assert from 'node:assert/strict';
import {MINUTE, balanceText, candleFromTape, leftText, newPrints, showClock, stepForMinute} from '../../terminan/static/minute_flow.js';

const at = 1000 * MINUTE;
const trade = (ms, p, v, side) => ({t: at + ms, p: String(p), v: String(v), side});
const unitFor = p => Math.floor(Number(p));

test('new prints: only trades between two clocks, joined by row and side, the largest first', () => {
  const list = [trade(0, 10, 9, 'buy'), trade(100, 10, 1, 'buy'), trade(200, 10.5, 2, 'Buy'), trade(300, 10, 5, 'Sell'), trade(301, 12, 50, 'buy'), trade(250, 12, 0, 'buy')];
  assert.deepEqual(newPrints(list, {from: at, to: at + 300, unitFor}), [{u: 10, side: 'sell', vol: 5}, {u: 10, side: 'buy', vol: 3}]);
  assert.equal(newPrints(list, {from: at, to: at + 300, unitFor, most: 1}).length, 1);
  assert.deepEqual(newPrints(list, {from: null, to: at + 300, unitFor}), []);
});

test('the running candle comes from the tape only while Grid has not sent it', () => {
  const rows = [{t: at - MINUTE, c: '9'}], list = [trade(-5, 8, 1, 'buy'), trade(10, 10, 1, 'buy'), trade(20, 12, 2, 'sell'), trade(30, 9, 3, 'buy'), trade(900, 50, 1, 'buy')];
  const c = candleFromTape(rows, list, at + 500, MINUTE);
  assert.deepEqual(c, {t: at, o: '10', h: '12', l: '9', c: '9', v: 6, complete: false, tape: true});
  assert.equal(candleFromTape([...rows, c], list, at + 1000, MINUTE).h, '50');
  assert.equal(candleFromTape([...rows, {t: at}], list, at + 500, MINUTE), null);
  assert.equal(candleFromTape(rows, list, at + 5, MINUTE), null);
  assert.equal(candleFromTape([{t: at - 3 * MINUTE}], list, at + 500, MINUTE), null);
});

test('the clock of the tape does not run backwards, but accepts a new clock', () => {
  assert.equal(showClock(null, 10000, 2000), 8000);
  assert.equal(showClock(8000, 9900, 2000), 8000);
  assert.equal(showClock(8000, 11000, 2000), 9000);
  assert.equal(showClock(80000, 11000, 2000), 9000);
});

test('the sentence and the time left', () => {
  assert.deepEqual([leftText(-5), leftText(1200), leftText(200000), leftText(8000000)], ['0 с', '2 с', '4 мин', '3 ч']);
  assert.equal(balanceText(0, 0), 'Сделок пока нет');
  assert.match(balanceText(8, 2), /^Покупают активнее: 80 %/);
  assert.match(balanceText(1, 3), /^Продают активнее: 75 %/);
  assert.equal(balanceText(5, 5), 'Покупают и продают поровну');
});

test('the step fits a usual minute into half of the rows and stays while it fits', () => {
  const steps = [1, 2, 4, 8, 10], ranges = Array(20).fill(20);
  const ask = (more = {}) => stepForMinute({ranges, tick: 0.1, rows: 40, steps, ...more});
  assert.equal(ask(), 10);
  assert.equal(ask({ranges: Array(20).fill(5)}), 4);
  assert.equal(ask({ranges: Array(20).fill(5), current: 8}), 8);
  assert.equal(ask({ranges: Array(20).fill(5), current: 1}), 4);
  assert.equal(ask({ranges: Array(20).fill(900)}), 10);
  assert.equal(ask({ranges: [1, 2]}), null);
  assert.equal(ask({ranges: Array(20).fill(5.4), span: 26}), 8);      // a sharp move of the last minutes stays on the screen
  assert.equal(ask({ranges: Array(20).fill(2), span: 900}), 2);
  assert.equal(ask({steps: [1, 4, 20], ranges: Array(20).fill(7), span: 900}), 4);     // but a minute keeps some of its rows
});
