// Run: cd terminan && node --test tests/js/*.test.mjs
import assert from 'node:assert/strict';
import {test} from 'node:test';
import * as C from '../../terminan/static/cluster_curtain.js';
import * as D from '../../terminan/static/dom_ladder.js';

const TICK = 0.1;
const lv = obj => new Map(Object.entries(obj).map(([u, [buy, sell]]) => [Number(u), {buy, sell}]));
const plain = m => Object.fromEntries([...m].sort((a, b) => a[0] - b[0]).map(([u, x]) => [u, [+x.buy.toFixed(9), +x.sell.toFixed(9)]]));

test('Grid cells land on the integer tick grid; bad cells are skipped', () => {
  const m = C.levelsFromCells([['100.1', '2', '1'], ['100.10000000001', '1', '0'], ['100.3', '0', '4'],
    ['x', '1', '1'], ['100.2', '-1', '1'], ['100.4', '0', '0']], TICK);
  assert.deepEqual(plain(m), {1001: [3, 1], 1003: [0, 4]});
});

test('aggregating a footprint to a step sums buckets that start on a multiple of the step', () => {
  const m = lv({1000: [1, 2], 1001: [3, 0], 1003: [0, 5], 1004: [2, 2], 999: [1, 1]});
  assert.deepEqual(plain(C.aggregateLevels(m, 2)), {998: [1, 1], 1000: [4, 2], 1002: [0, 5], 1004: [2, 2]});
  assert.deepEqual(plain(C.aggregateLevels(m, 5)), {995: [1, 1], 1000: [6, 9]});
  // Volume is conserved at every step.
  for (const step of [1, 2, 4, 5, 10, 25]) {
    const total = [...C.aggregateLevels(m, step).values()].reduce((a, x) => a + x.buy + x.sell, 0);
    assert.equal(total, 17);
  }
});

test('POC is the largest level (lowest price on a tie) and the value area holds 70 %', () => {
  const st = C.columnStats(lv({100: [1, 0], 101: [2, 2], 102: [5, 5], 103: [3, 1], 104: [1, 0], 105: [5, 5]}), 1);
  assert.equal(st.poc, 102);                       // 10 at 102 and at 105: the lower price wins
  assert.equal(st.vol, 30);
  // 102 (10) -> up 103 (4) -> down 101 (4, tie with 104? no: up 104=1 < down 101=4) -> ...
  assert.ok(st.vaLo <= 102 && st.vaHi >= 102);
  const inside = st.levels.filter(l => l.u >= st.vaLo && l.u <= st.vaHi).reduce((a, l) => a + l.vol, 0);
  assert.ok(inside >= 0.7 * st.vol);
  const va = C.valueArea([{vol: 1}, {vol: 1}, {vol: 8}, {vol: 1}], 2);
  assert.deepEqual(va, {lo: 2, hi: 2});            // 8 of 11 is already 72 %
  assert.deepEqual(C.valueArea([], -1), {lo: -1, hi: -1});
});

test('delta per level and per column', () => {
  const st = C.columnStats(lv({10: [7, 2], 11: [1, 4]}), 1);
  assert.deepEqual(st.levels.map(l => l.delta), [5, -3]);
  assert.equal(st.delta, 2);
  assert.equal(st.maxAbsDelta, 5);
  assert.equal(C.cellText(st.levels[0], 'delta'), '+5');
  assert.equal(C.cellText(st.levels[1], 'delta'), '-3');
  assert.equal(C.cellText(st.levels[0], 'bidask'), '2×7');
  assert.equal(C.cellText({vol: 182700}, 'volume'), '182,7K');
});

test('stacked imbalances: three levels in a row at 3:1 or more, compared diagonally', () => {
  // buys at u vs sells at u-1
  const m = lv({100: [1, 2], 101: [9, 1], 102: [6, 1], 103: [12, 1], 104: [2, 2]});
  const st = C.columnStats(m, 1);
  assert.equal(st.imbalance.cells.get(101), 'buy');   // 9 >= 3*2
  assert.equal(st.imbalance.cells.get(102), 'buy');   // 6 >= 3*1
  assert.equal(st.imbalance.cells.get(103), 'buy');
  assert.deepEqual(st.imbalance.runs, [{side: 'buy', from: 101, to: 103}]);
  // Two in a row is not stacked.
  const two = C.columnStats(lv({100: [1, 2], 101: [9, 1], 102: [6, 1], 103: [2, 5]}), 1);
  assert.deepEqual(two.imbalance.runs, []);
  // Sell side: sells at u vs buys at u+1, with a step of 2 ticks.
  const s = C.columnStats(lv({100: [0, 9], 102: [1, 6], 104: [1, 3], 106: [1, 1]}), 2);
  assert.deepEqual(s.imbalance.runs, [{side: 'sell', from: 100, to: 104}]);
});

test('merging the live tape counts every trade once and never one the footprint already has', () => {
  const stored = lv({1000: [5, 3]});                   // whole minutes up to coveredThrough
  const start = 0, end = 300000, coveredThrough = 120000;
  const trades = [
    {id: 'a', t: 60000, p: '100.0', v: '7', side: 'Buy'},     // inside a stored minute: already counted
    {id: 'b', t: 130000, p: '100.0', v: '2', side: 'Buy'},
    {id: 'b', t: 130000, p: '100.0', v: '2', side: 'Buy'},    // the same trade again (two polls)
    {id: 'c', t: 140000, p: '100.1', v: '1.5', side: 'Sell'},
    {t: 150000, p: '100.1', v: '1', side: 'Sell'},            // no id: time|price|qty|side
    {t: 150000, p: '100.1', v: '1', side: 'Sell'},
    {id: 'd', t: 300000, p: '100.2', v: '9', side: 'Buy'},    // next candle
  ];
  const r = C.mergeLive(stored, {coveredThrough, start, end, trades, tick: TICK});
  assert.deepEqual(plain(r.levels), {1000: [7, 3], 1001: [0, 2.5]});
  assert.equal(r.added, 3);
  assert.deepEqual(plain(stored), {1000: [5, 3]}, 'the stored footprint is not mutated');
  // Merging again with a longer tape gives the same answer for the same trades.
  const again = C.mergeLive(stored, {coveredThrough, start, end, trades: [...trades, ...trades], tick: TICK});
  assert.deepEqual(plain(again.levels), plain(r.levels));
  // When Grid stores the next minute, its trades leave the live part: still once.
  const later = C.mergeLive(lv({1000: [7, 3], 1001: [0, 2.5]}), {coveredThrough: 180000, start, end, trades, tick: TICK});
  assert.deepEqual(plain(later.levels), {1000: [7, 3], 1001: [0, 2.5]});
  assert.equal(C.tradeKey({id: 5}), 'i5');
  assert.equal(C.tradeKey({id: 5}), D.TapeBuffer.key({id: 5}));
  assert.deepEqual(C.diffLevels(stored, r.levels), [{u: 1000, from: 8, to: 10}, {u: 1001, from: 0, to: 2.5}]);
});

test("a column's x equals its candle's x on the chart", () => {
  const box = {start: 40, end: 100, dx: 12.5, xAt: i => (i - 40 + 0.5) * 12.5};
  for (const i of [40, 41, 77, 99]) {
    assert.equal(C.columnX(i, box), box.xAt(i));
    const r = C.columnRect(i, box);
    assert.equal(r.left + r.width / 2, box.xAt(i));
    assert.ok(r.width < box.dx);
  }
});

test('price -> y is the same for the ladder and the curtain on the shared scale', () => {
  const rowH = 18, tick = 0.0001, agg = 2, rowStep = tick * agg, top = 2.1480, offsetY = 37;
  const scale = C.ladderScale({topPrice: top, rowStep, rowH, offsetY});
  // The chart range that reproduces the ladder rows on the chart canvas.
  const ph = 500, {hi, lo} = C.chartRangeFor(scale, ph);
  const chartY = p => 6 + (hi - p) / (hi - lo) * (ph - 12);
  const grid = {tick, anchor: 0, agg, dp: 4};
  const units = D.ladderUnits(D.unitOf(top, grid) - agg * 10, 21, grid);
  units.forEach((u, i) => {
    const price = u * tick, rowCentre = offsetY + i * rowH + rowH / 2;
    assert.ok(Math.abs(scale.y(price) - rowCentre) < 1e-6, `row ${i}`);
    assert.ok(Math.abs(chartY(price) - rowCentre) < 1e-6, `chart ${i}`);
    // A cluster level of the ladder step sits exactly on its row.
    const band = C.levelBand(u, agg, tick, chartY, agg);
    assert.ok(Math.abs(band.mid - rowCentre) < 1e-6);
    assert.ok(Math.abs(band.bottom - band.top - rowH) < 1e-6);
  });
  assert.ok(Math.abs(scale.price(scale.y(2.1234)) - 2.1234) < 1e-12);
});

test('levels are ordered with the price growing upwards', () => {
  const st = C.columnStats(lv({105: [1, 1], 101: [1, 1], 103: [1, 1]}), 1);
  assert.deepEqual(st.levels.map(l => l.u), [101, 103, 105]);
  const y = p => 300 - p * 10;    // any chart: a higher price has a smaller y
  const bands = st.levels.map(l => C.levelBand(l.u, 1, 1, y));
  for (let i = 1; i < bands.length; i++) assert.ok(bands[i].mid < bands[i - 1].mid);
  for (const b of bands) assert.ok(b.top < b.bottom);
});

test('the step coarsens automatically on zoom so the text fits, else colour only', () => {
  // 0.1 tick at 50 px per price unit: 5 px per tick -> x4 = 20 px (x2 = 10 px is below 11).
  assert.deepEqual(C.displayMult({tick: 0.1, pxPerPrice: 50}), {mult: 4, text: true, px: 20});
  // Zoomed in: one tick is enough.
  assert.equal(C.displayMult({tick: 0.1, pxPerPrice: 200}).mult, 1);
  // Always a multiple of the base (the fetched step) and at least the user's minimum.
  const d = C.displayMult({base: 5, minMult: 8, tick: 0.1, pxPerPrice: 1000});
  assert.equal(d.mult % 5, 0); assert.ok(d.mult >= 8); assert.equal(d.mult, 10);
  // Zoomed far out with a cap: colour only.
  const far = C.displayMult({tick: 0.1, pxPerPrice: 0.01, maxMult: 50});
  assert.deepEqual([far.mult, far.text], [50, false]);
  // Coarser zoom never gives a finer step.
  let last = 0;
  for (const ppp of [400, 200, 100, 50, 20, 10, 5, 1]) {
    const m = C.displayMult({tick: 0.1, pxPerPrice: ppp}).mult;
    assert.ok(m >= last); last = m;
  }
});

test('the fetched step keeps every candle under the level bound', () => {
  const rows = [{h: '101', l: '100'}, {h: '130', l: '100'}];
  const m = C.fetchMult(rows, 0.1, {maxLevels: 100});
  assert.ok((30 / 0.1 + 1) / m <= 100);
  assert.equal(m, 4);
  assert.equal(C.fetchMult([], 0.1), 1);
});

test('settings are sanitised', () => {
  assert.deepEqual(C.sanitizeCurtain({open: 'yes', frac: 7, mode: 'x', tie: true, walls: 1, minMult: 3}),
    {open: true, frac: 0.6, mode: 'volume', tie: true, walls: false, patterns: true, zones: false, minMult: 1});
  assert.deepEqual(C.sanitizeCurtain({open: false, frac: 0.7, mode: 'delta', tie: false, zones: true, patterns: false, minMult: 5}),
    {open: false, frac: 0.7, mode: 'delta', tie: false, walls: false, patterns: false, zones: true, minMult: 5});
});

test('cell colours follow the dominant side with intensity by share', () => {
  const st = C.columnStats(lv({1: [9, 1], 2: [1, 1], 3: [0, 4]}), 1);
  const [l1, l2, l3] = st.levels;
  const c1 = C.cellColor(l1, st, 'volume'), c3 = C.cellColor(l3, st, 'volume');
  assert.deepEqual(c1.slice(0, 3), C.GREEN); assert.deepEqual(c3.slice(0, 3), C.RED);
  assert.ok(c1[3] > C.cellColor(l2, st, 'volume')[3]);
  assert.ok(C.cellColor(l1, st, 'delta')[3] > C.cellColor(l3, st, 'delta')[3]);
  assert.ok(C.easeOutCubic(0) === 0 && C.easeOutCubic(1) === 1 && C.easeOutCubic(0.5) > 0.5);
  assert.equal(C.tweenAt({from: 0, to: 10, t0: 0, dur: 100}, 100), 10);
});

test('the ladder lends its price range only to candles it can show', () => {
  const frame = {hi: 101, lo: 99};
  assert.equal(C.frameHolds(frame, {hi: 100.5, lo: 99.5}), true);   // minutes
  assert.equal(C.frameHolds(frame, {hi: 110, lo: 90}), false);      // hours
  assert.equal(C.frameHolds(frame, {hi: 120, lo: 110}), false);     // the ladder stands elsewhere
  const near = {hi: 101.3, lo: 99};                                 // 87 % shown: as it was
  assert.equal(C.frameHolds(frame, near, true), true);
  assert.equal(C.frameHolds(frame, near, false), false);
  assert.equal(C.frameHolds(frame, near, false, 0.6), true);        // beside open clusters
  assert.equal(C.frameHolds(frame, {hi: 103, lo: 97}, true, 0.6), false);
});
