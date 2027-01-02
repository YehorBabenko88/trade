import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import * as G from '../../terminan/static/globe_math.js';

const f = JSON.parse(readFileSync(new URL('./globe.fixture.json', import.meta.url), 'utf8')), g = G.open(f.record), names = Object.keys(f.layers);
const layer = (k, h) => ({at: G.unpack.u2(f.layers[names[k]].at), areas: f.layers[names[k]].areas[h], map: f.layers[names[k]].maps[h]});

test('the page counts what the search counted (the fixture is made by globe.py)', () => {
  for (const [kind, h, stack, want] of f.want) {
    const got = G.walk(g, G.signals(g, kind, stack.map(k => layer(k, h))), h);
    want.forEach(([n, mean, t], p) => { assert.equal(got[p].trades, n); assert.ok(Math.abs(got[p].mean - 1e4 * mean) < 1e-6 && Math.abs(got[p].t - t) < 1e-6, `${kind} ${h} ${p}`); });
  }
  assert.ok(f.want.some(w => w[0] === 'OVERLAP' && w[3][1][0] > 30) && f.want.some(w => w[0] === 'MEET' && w[3][1][0] > 30) && f.want.some(w => w[0] === 'VOTE' && w[3][1][0] > 30));
});
test('crossings are cells of one sign in every layer, and turned layers cross by chance', () => {
  assert.deepEqual([...G.crossings([[1, -1, 0, 1], [1, 1, 0, 1], [1, -1, 1, -1]])], [[0, 1]]);
  assert.equal(G.crossings([]).size, 0);
  const cap = f.record.centres.map(c => c[1] > .6 ? 1 : 0), s = G.spun(f.record.centres, [cap, cap], 100, Math.random);
  assert.equal(s.real, cap.reduce((a, b) => a + b)); assert.ok(s.mean < s.real / 2 && s.share < .1);
});
test('a cell has the corners of its neighbours', () => {
  const o = G.outlines(f.record.centres, f.record.ring);
  assert.deepEqual([...new Set(o.map(c => c.length))].sort(), [5, 6]);
  for (const [k, c] of o.entries()) for (const p of c) assert.ok(p[0] * f.record.centres[k][0] + p[1] * f.record.centres[k][1] + p[2] * f.record.centres[k][2] > .95);
});
test('the verdict asks more of somebody who tried more', () => {
  const r = (n, mean, t) => ({trades: n, mean, t}), good = [r(900, 9, 4), r(300, 8, 2.5), r(90, 7, 1)];
  assert.ok(Math.abs(G.chance(1.96) - .025) < 1e-4 && Math.abs(G.chance(-1) - .8413) < 1e-4);
  assert.equal(G.verdict(good, 1)[0], 'good'); assert.equal(G.verdict(good, 50)[0], 'open');
  assert.equal(G.verdict([good[0], r(300, -1, -.2), good[2]])[0], 'bad'); assert.equal(G.verdict([good[0], good[1], r(90, -3, -1)])[0], 'bad'); assert.equal(G.verdict([good[0], r(8, 50, 3), good[2]])[0], 'few');
});
