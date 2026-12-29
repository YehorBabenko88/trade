import {test} from 'node:test';
import assert from 'node:assert/strict';
import * as P from '../../terminan/static/candle_patterns.js';
const M = 6e4;
const e = (tf, t, pattern, direction, w = M) => ({tf, t: t * M, from_ms: t * M - (pattern === 'engulfing' ? w : 0), known_ms: t * M + w, pattern, direction, price: 100, strength: 1, high: 102, low: 98});

test('own patterns go to their candle, longer ones become one box per candle', () => {
  const events = [e('1m', 5, 'pin_bar', 1), e('1m', 5, 'inside_bar', 0), e('1m', 6, 'nonsense', 1), e('15m', 0, 'pin_bar', 1, 15 * M), e('15m', 0, 'engulfing', 1, 15 * M),
    e('15m', 15, 'inside_bar', 0, 15 * M), e('15m', 900, 'pin_bar', -1, 15 * M)];
  const m = P.markers(events, '1m');
  assert.deepEqual([...m.keys()], [5 * M]); assert.equal(m.get(5 * M).up.length, 1); assert.equal(m.get(5 * M).flat.length, 1);
  const b = P.boxes(events, '1m', {from: 0, to: 60 * M});
  assert.equal(b.length, 1); assert.equal(b[0].from, -15 * M); assert.equal(b[0].list.length, 2); assert.equal(P.codes(b[0].list), 'ПИН ПОГ');
  assert.match(P.lines(b[0].list)[0], /▲ Пин-бар · 15м/);
});

test('asks once for a window, again after it moved, and draws what it got', async () => {
  const asked = [], g = new Proxy({}, {get: (o, k) => o[k] ?? (() => {}), set: (o, k, v) => (o[k] = v, true)});
  let clock = 1e12, drawn = 0;
  const c = P.create({redraw: () => drawn++, now: () => clock, fetchJSON: async u => { asked.push(new URLSearchParams(u.split('?')[1]));
    return {state: 'OK', trading_authorized: false, own: '1m', longer: ['15m'], events: [e('1m', 5, 'pin_bar', 1)]}; }});
  const rows = Array.from({length: 400}, (_, i) => ({t: i * M, l: 99, h: 101}));
  const geo = {symbol: 'BTCUSDT', tf: '1m', tfMs: M, rows, start: 0, end: 60, dx: 40, xAt: i => i * 40 + 20, y: p => 200 - p, left: 0, right: 2400, top: 0, bottom: 300};
  c.draw(g, geo); await new Promise(r => setTimeout(r)); c.draw(g, geo);
  assert.equal(asked.length, 1); assert.equal(drawn, 1); assert.equal(c.drawn, 1);
  assert.match(c.hit(220, 107), /Пин-бар/); assert.equal(c.hit(500, 107), null);
  c.draw(g, {...geo, start: 200, end: 260}); await new Promise(r => setTimeout(r));
  assert.equal(asked.length, 2); assert.ok(Number(asked[1].get('start_ms')) <= 200 * M && Number(asked[1].get('end_ms')) >= 260 * M);
});
