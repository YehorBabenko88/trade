// Run: node --test tests/js/  (from terminan/). Pure functions of the DOM ladder.
import assert from 'node:assert/strict';
import {test} from 'node:test';
import * as D from '../../terminan/static/dom_ladder.js';

const book = (bids, asks, t = 1000) => D.normalizeBook({t, bids, asks});

test('volumes are abbreviated with a Russian decimal comma', () => {
  const cases = [[20500, '20,5K'], [144100, '144,1K'], [1.2e6, '1,2M'], [3600, '3,6K'], [15000, '15K'], [1, '1'],
    [0.5, '0,5'], [0.013, '0,013'], [12.34, '12,3'], [100, '100'], [999.6, '1K'], [999960, '1M'], [2.5e9, '2,5B'],
    [0, '0'], ['7.25', '7,25'], [NaN, '—'], [-1500, '-1,5K']];
  for (const [v, s] of cases) assert.equal(D.formatVolume(v), s, String(v));
  assert.equal(D.formatLot('0.3'), '0,3');
});

test('decimals read plain and exponent notation', () => {
  assert.equal(D.decimals('0.0050'), 4);
  assert.equal(D.decimals('100'), 0);
  assert.equal(D.decimals('1E-7'), 7);
  assert.equal(D.decimals('1.5e-3'), 4);
});

test('numbers of the data are shown without float noise', () => {
  assert.equal(D.plain('21.431999999999942'), '21.432');
  assert.equal(D.plain('0'), '0');
  assert.equal(D.plain('49317.4'), '49317.4');
  assert.equal(D.plain('x'), '—');
});

test('asks are above bids whatever the input order', () => {
  const nb = book([['99', '1'], ['99.5', '2'], ['98', '3']], [['101', '1'], ['100.5', '2'], ['102', '1']]);
  assert.deepEqual(nb.bids.map(r => r[1]), [99.5, 99, 98]);
  assert.deepEqual(nb.asks.map(r => r[1]), [100.5, 101, 102]);
  assert.equal(nb.crossed, false);
  const grid = D.makeGrid(nb, '0.5', 1);
  const agg = D.aggregate(nb, grid);
  const units = D.ladderUnits(D.centerTarget(agg, 1), 20, grid);
  const prices = units.map(u => Number(D.priceOf(u, grid)));
  assert.deepEqual(prices, [...prices].sort((a, b) => b - a), 'price grows upwards');
  for (const u of agg.asks.keys()) for (const v of agg.bids.keys()) assert.ok(units.indexOf(u) < units.indexOf(v));
  // Gaps are filled: one constant step, no missing rows.
  for (let i = 1; i < prices.length; i++) assert.equal(+(prices[i - 1] - prices[i]).toFixed(6), 0.5);
  assert.ok(prices.includes(100), 'the empty spread row is present');
});

test('a crossed book is flagged and malformed levels are skipped', () => {
  const nb = book([['101', '1'], ['x', '1'], ['99', '0']], [['100', '1'], null, ['102', '-1']]);
  assert.equal(nb.crossed, true);
  assert.equal(nb.bids.length, 1);
  assert.equal(nb.asks.length, 1);
});

test('the instrument tick is used, not the gaps between prices', () => {
  const nb = book([['1.0000', '5'], ['0.9990', '5']], [['1.0010', '5']]);
  const known = D.makeGrid(nb, '0.0001', 1);
  assert.equal(known.known, true);
  assert.equal(known.tick, 0.0001);
  assert.equal(known.dp, 4);
  const guessed = D.makeGrid(nb, null, 1);
  assert.equal(guessed.known, false);
  assert.ok(Math.abs(guessed.tick - 0.001) < 1e-12);
});

test('aggregation sums buckets, asks round up, bids round down, the spread never crosses', () => {
  const nb = book([['100.3', '1'], ['100.1', '2'], ['99.9', '4'], ['99.6', '8']], [['100.4', '1'], ['100.5', '2'], ['100.9', '3'], ['101.3', '5']]);
  const grid = D.makeGrid(nb, '0.1', 4);
  const agg = D.aggregate(nb, grid);
  // bucket = 0.4: bids 100.3,100.1 -> 100.0; 99.9,99.6 -> 99.6. asks 100.4 -> 100.4; 100.5,100.9 -> 100.8 / 101.2; 101.3 -> 101.6
  const px = m => Object.fromEntries([...m].map(([u, x]) => [D.priceOf(u, grid), x.qty]));
  assert.deepEqual(px(agg.bids), {'100.0': 3, '99.6': 12});
  assert.deepEqual(px(agg.asks), {'100.4': 1, '100.8': 2, '101.2': 3, '101.6': 5});
  assert.ok(agg.bestBidU < agg.bestAskU);
  // Property check: random books never cross after aggregation, for every step.
  let seed = 7; const rnd = () => (seed = (seed * 48271) % 2147483647) / 2147483647;
  for (let k = 0; k < 300; k++) {
    const mid = 1000 + Math.floor(rnd() * 1000), spread = 1 + Math.floor(rnd() * 3);
    const bids = Array.from({length: 10}, (_, i) => [((mid - i) / 100).toFixed(2), '1']);
    const asks = Array.from({length: 10}, (_, i) => [((mid + spread + i) / 100).toFixed(2), '1']);
    for (const step of D.AGGS) {
      const nb2 = book(bids.reverse(), asks);
      const a = D.aggregate(nb2, D.makeGrid(nb2, '0.01', step));
      assert.ok(a.bestBidU < a.bestAskU, `crossed at ${mid}/${spread} x${step}`);
      for (const u of [...a.bids.keys(), ...a.asks.keys()]) assert.equal(u % step, 0);
    }
  }
});

test('auto-centre follows the spread with hysteresis', () => {
  assert.equal(D.autoCenter(null, 100, 30, 1), 100);
  assert.equal(D.autoCenter(100, 103, 30, 1), 100, 'small drift keeps the ladder still');
  assert.equal(D.autoCenter(100, 107, 30, 1), 107, 'large drift re-centres');
  assert.equal(D.autoCenter(100, null, 30, 1), 100);
});

test('ladder rows never go to zero or negative prices', () => {
  const grid = {tick: 1, anchor: 0, dp: 0, agg: 1};
  const units = D.ladderUnits(3, 20, grid);
  assert.equal(Math.min(...units), 1);
});

test('densities: N x median, absolute quote threshold, and/or', () => {
  const levels = [1, 2, 2, 3, 2, 50, 2, 1].map((qty, i) => ({u: i, qty, quote: qty * 100}));
  assert.deepEqual([...D.findDensities(levels, {mult: 5}).keys()], [5]);
  assert.equal(D.findDensities(levels, {mult: 5}).get(5).ratio, 25);
  assert.deepEqual([...D.findDensities(levels, {mult: 0, minQuote: 300}).keys()], [3, 5]);
  assert.deepEqual([...D.findDensities(levels, {mult: 5, minQuote: 300, logic: 'or'}).keys()], [3, 5]);
  assert.deepEqual([...D.findDensities(levels, {mult: 5, minQuote: 6000, logic: 'and'}).keys()], []);
  assert.deepEqual([...D.findDensities(levels, {mult: 0, minQuote: 0}).keys()], []);
  assert.equal(D.median([3, 1, 2, 0, NaN]), 2);
});

test('a density that disappears is eaten when trades hit it, pulled otherwise', () => {
  const grid = {tick: 0.5, anchor: 0, dp: 1, agg: 1};
  const mk = (bids, asks, t) => D.aggregate(book(bids, asks, t), grid);
  const prev = mk([['99.5', '2'], ['99', '40'], ['98.5', '2'], ['98', '3']], [['100.5', '2'], ['101', '60'], ['101.5', '2'], ['102', '3']], 1000);
  const dens = D.bookDensities(prev, {mult: 5});
  assert.deepEqual(dens.map(d => [d.side, D.priceOf(d.u, grid)]).sort(), [['asks', '101.0'], ['bids', '99.0']]);
  // Ask 101 is eaten by buys; bid 99 vanishes with no sells there: pulled.
  const next = mk([['99.5', '2'], ['98.5', '2'], ['98', '3']], [['101.5', '2'], ['102', '3']], 3000);
  const trades = [{t: 2000, p: '101', v: '45', side: 'Buy'}, {t: 2100, p: '100.5', v: '2', side: 'Buy'},
    {t: 2200, p: '99', v: '1', side: 'Buy'}];
  const out = D.classifyRemovals(prev, next, dens, trades, grid);
  const by = Object.fromEntries(out.map(x => [D.priceOf(x.u, grid), x]));
  assert.equal(by['101.0'].kind, 'eaten');
  assert.equal(by['101.0'].traded, 45);
  assert.equal(by['99.0'].kind, 'pulled', 'a buy at a bid level does not eat it');
  // Trades outside the interval between the two books do not count.
  const old = D.classifyRemovals(prev, next, dens, [{t: -5000, p: '101', v: '60', side: 'Buy'}], grid);
  assert.equal(old.find(x => x.side === 'asks').kind, 'pulled');
  // A density that only shrinks a little is not reported.
  const kept = mk([['99.5', '2'], ['99', '35'], ['98.5', '2'], ['98', '3']], [['100.5', '2'], ['101', '60'], ['101.5', '2'], ['102', '3']], 3000);
  assert.deepEqual(D.classifyRemovals(prev, kept, dens, [], grid), []);
  // Same book time: nothing to compare.
  assert.deepEqual(D.classifyRemovals(prev, prev, dens, trades, grid), []);
});

test('tape ring buffer keeps the newest N, deduplicates and prunes by age', () => {
  const tape = new D.TapeBuffer(3);
  assert.equal(tape.add([{id: 'a', t: 1}, {id: 'b', t: 2}]), 2);
  assert.equal(tape.add([{id: 'b', t: 2}, {id: 'c', t: 3}, {id: 'd', t: 4}]), 2);
  assert.deepEqual(tape.toArray().map(t => t.id), ['b', 'c', 'd']);
  assert.equal(tape.push({id: 'a', t: 1}), true, 'an evicted key can come back');
  assert.deepEqual(tape.toArray().map(t => t.id), ['c', 'd', 'a']);
  tape.prune(4);
  assert.deepEqual(tape.toArray().map(t => t.id), ['d', 'a']);
  // Trades without id are keyed by their content.
  const anon = new D.TapeBuffer(10);
  assert.equal(anon.add([{t: 5, p: '1', v: '2', side: 'Buy'}, {t: 5, p: '1', v: '2', side: 'Buy'}]), 1);
  assert.equal(anon.newest().t, 5);
  anon.clear();
  assert.equal(anon.length, 0);
});

test('tape circles: placed by time and price, grouped, sized by volume, filtered', () => {
  const rows = new Map([[200, 9], [199, 27]]);
  const opts = {nowMs: 60000, spanMs: 60000, width: 300, bucketMs: 1000, minR: 5, maxR: 15,
    unitFor: p => Math.round(Number(p)), yOf: u => rows.get(u) ?? null};
  const trades = [
    {t: 59500, p: '200', v: '3', side: 'Buy'}, {t: 59700, p: '200', v: '1', side: 'Buy'},   // grouped: 4
    {t: 30500, p: '199', v: '1', side: 'Sell'},                                             // half way back
    {t: 59600, p: '150', v: '9', side: 'Sell'},                                             // row not visible
    {t: -2000, p: '199', v: '9', side: 'Sell'},                                             // older than the span
  ];
  const c = D.tapeCircles(trades, opts);
  assert.equal(c.length, 2);
  const [old, recent] = c;
  assert.deepEqual([recent.side, recent.vol, recent.n, recent.y, recent.label], ['buy', 4, 2, 9, '4']);
  assert.equal(recent.r, 15, 'the largest group gets the largest circle');
  assert.ok(recent.x > 280 && recent.x <= 285);
  assert.deepEqual([old.side, old.y], ['sell', 27]);
  assert.ok(Math.abs(old.x - 152.5) < 0.01, 'about thirty seconds ago (bucket centre 30.5 s) is near the middle of a sixty second axis');
  assert.ok(old.r < recent.r);
  assert.equal(D.tapeCircles(trades, {...opts, minVolume: 2}).length, 1, 'minimum volume filter');
  // Time moves on: the same trade moves to the left.
  const later = D.tapeCircles(trades, {...opts, nowMs: 70000}).find(x => x.side === 'buy');
  assert.ok(Math.abs(later.x - 247.5) < 0.01, 'ten seconds later it is 50 px further left (300 px per 60 s)');
  assert.ok(D.tapeBucketMs(60000, 300) >= 250);
});

test('settings from storage are validated', () => {
  const s = D.sanitizeSettings({agg: 3, lots: ['30', '0,3', 'x', '-1'], lot: '0.3', densityMult: -1, densityLogic: 'and', tapeSeconds: 5});
  assert.deepEqual(s, {agg: 1, lots: ['30', '0.3'], lot: '0.3', densityMult: 5, densityMinQuote: 0, densityLogic: 'and', tapeMin: 0, tapeSeconds: 60, autoStep: true});
  assert.deepEqual(D.sanitizeSettings(null).lots, ['0.01', '0.1', '0.5', '1']);
  assert.deepEqual(D.parseLots('30; 10 0,3 0.4|0,5 abc 30'), ['30', '10', '0.3', '0.4', '0.5']);
  assert.equal(D.stepAgg(1, 1), 2);
  assert.equal(D.stepAgg(10, 1), 10);
  assert.equal(D.stepAgg(1, -1), 1);
  assert.equal(D.stepAgg(8, 1), 10);
});

test('a ladder tied to the chart takes wider steps, still whole ticks', () => {
  assert.equal(D.sanitizeSettings({agg: 100}).agg, 100);
  assert.equal(D.sanitizeSettings({agg: 3}).agg, 1);
  assert.equal(D.stepAgg(10, 1, D.WIDE_AGGS), 20);
  assert.equal(D.stepAgg(20, -1, D.WIDE_AGGS), 10);
  // Back on the plain steps after untying: from x100 the next step down is x10.
  assert.equal(D.stepAgg(100, -1), 10);
  assert.equal(D.stepAgg(100, 1), 10);
  assert.ok(D.WIDE_AGGS.every(a => Number.isInteger(a) && a > 0));
});
