import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {structure, zones, lines, create, KINDS} from '../../terminan/static/smart_money.js';

const F = JSON.parse(readFileSync(new URL('../fixtures/smart_money.json', import.meta.url)));
const rows = F.rows.map(([t, o, h, l, c]) => ({t, o: String(o), h: String(h), l: String(l), c: String(c)}));
const flat = e => [e.bar, KINDS.indexOf(e.kind), e.side, e.low, e.high, e.origin, e.fvg, e.swept, e.equal, e.stop];
const theirs = Array.isArray(F.events[0]) ? F.events : F.events.map(flat);

test('the browser finds exactly what Math found', () => {
  const mine = structure(rows).map(flat);
  assert.equal(mine.length, theirs.length);
  mine.forEach((e, i) => e.forEach((v, j) => assert.ok(v === theirs[i][j] || Number.isNaN(v) && theirs[i][j] == null || Math.abs(v - theirs[i][j]) < 1e-9, `event ${i} field ${j}: ${v} ${theirs[i][j]}`)));
  assert.equal(new Set(mine.map(e => e[1])).size, 7);
});
test('an event never changes when later candles arrive', () => {
  const all = structure(rows).filter(e => e.bar < 150);
  assert.deepEqual(structure(rows.slice(0, 150)), all);
});
test('a zone is touched before it is closed through', () => {
  const list = zones(rows, structure(rows));
  assert.ok(list.some(z => z.closed != null) && list.some(z => z.touched != null));
  for (const z of list) if (z.closed != null) assert.ok(z.touched > z.bar && z.touched <= z.closed && !z.live);
});
test('draws closed candles only and names what is under the pointer', () => {
  const g = new Proxy({}, {get: (t, k) => t[k] ?? (() => {}), set: (t, k, v) => (t[k] = v, true)}), step = rows[1].t - rows[0].t, texts = [];
  const lo = Math.min(...rows.map(r => +r.l)), hi = Math.max(...rows.map(r => +r.h));
  g.fillText = s => texts.push(s);
  const geo = {symbol: 'X', tf: '15m', tfMs: step, rows, start: 0, end: rows.length, dx: 5, xAt: i => i * 5 + 2.5, y: p => (hi - p) / (hi - lo) * 400, left: 0, right: rows.length * 5, top: 0, bottom: 400};
  const s = create({now: () => rows.at(-1).t + step});
  s.draw(g, geo);
  assert.ok(s.drawn > 5 && texts.some(x => x.startsWith('OB')) && texts.includes('BOS'));
  const h = s.hits.at(-1);
  assert.match(s.hit(h.x + 1, h.y + h.h / 2), /известен по закрытию свечи/);
  const early = create({now: () => rows[10].t}); early.draw(g, geo); assert.equal(early.drawn, 0);
  s.clear(); assert.equal(s.hit(h.x + 1, h.y + 1), null);
  assert.ok(lines(structure(rows).find(e => e.kind === 'OB'), rows)[0].includes('Ордер-блок'));
});
