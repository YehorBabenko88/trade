import test from 'node:test';
import assert from 'node:assert/strict';
import * as P from '../../terminan/static/cluster_patterns.js';

const ev = (o = {}) => ({tf: '15m', t: 9e5, known_ms: 18e5, pattern: 'absorption', direction: 1, price: 100, strength: 2, features: {}, ...o});

test('markers: only the own timeframe and known names, split by direction', () => {
  const m = P.markers([ev(), ev({direction: -1, pattern: 'trapped'}), ev({tf: '1h'}), ev({pattern: 'constructor'}), ev({pattern: 'new_one'})], '15m');
  assert.equal(m.size, 1);
  assert.deepEqual([m.get(9e5).up.length, m.get(9e5).down.length], [1, 1]);
});

test('zones start when the pattern is known, never at its bar, and end', () => {
  const e = ev({tf: '1h', t: 36e5, known_ms: 72e5, pattern: 'stacked_imbalance', features: {lo: 98, hi: 101}});
  const view = {from: 0, to: 1e9, lo: 90, hi: 110};
  const [z] = P.zones([e], '15m', 12, view);
  assert.deepEqual([z.from, z.to, z.lo, z.hi], [72e5, 72e5 + 12 * 36e5, 98, 101]);
  assert.equal(P.zones([e], '15m', 12, {...view, to: 72e5}).length, 0);
  assert.equal(P.zones([e], '15m', 12, {...view, lo: 102}).length, 0);
  assert.equal(P.zones(Array.from({length: 99}, () => e), '15m', 12, view).length, P.MAX_ZONES);
});

test('marker text shrinks with the column', () => {
  const l = [ev(), ev({pattern: 'trapped'}), ev()];
  assert.equal(P.markerText(l, 60), 'ПГЛ ЛОВ');
  assert.equal(P.markerText(l, 30), 'ПГЛ+1');
  assert.equal(P.markerText(l, 12), '2');
  assert.equal(P.markerText(l, 5), '');
});

test('the past is told with its uncertainty, or not at all', () => {
  const s = {tf: '15m', pattern: 'absorption', direction: 1, horizon_minutes: 240, events: 900, mean_bps: 1.23, ci_low_bps: -1, ci_high_bps: 3};
  assert.equal(P.past(ev(), []), null);
  assert.equal(P.past(ev({direction: -1}), [s]), null);
  assert.match(P.past(ev(), [{...s, horizon_minutes: 60, mean_bps: 9}, s]), /\+1\.2 б\.п\. за 4 ч.*900.*не отличается/);
  assert.doesNotMatch(P.past(ev(), [{...s, ci_low_bps: .2}]), /не отличается/);
  assert.equal(P.lines([ev()], [])[0].head, '▲ Поглощение · 15m · 100');
});

test('hit finds the topmost box under the pointer', () => {
  const boxes = [{x: 0, y: 0, w: 10, h: 10, id: 1}, {x: 5, y: 5, w: 10, h: 10, id: 2}];
  assert.equal(P.hit(boxes, 7, 7).id, 2);
  assert.equal(P.hit(boxes, 40, 7), null);
});
