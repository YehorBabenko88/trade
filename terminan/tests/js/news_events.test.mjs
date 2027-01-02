import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {LINES, create, lines, turns} from '../../terminan/static/news_events.js';

const H = 36e5, T = 1.7e12 - 1.7e12 % H;
const rows = Array.from({length: 60}, (_, i) => { const c = 100 + (i < 30 ? i : 60 - i); return {t: T + i * H, o: c, h: c + 1, l: c - 1, c}; });
const event = (i, line = 'CRYPTO', burst = 9) => ({candle_ms: T + i * H, t: T + i * H + 6e4, until_ms: T + (i + 3) * H, line, burst, tone: -3, articles: 40, headlines: [{t: T, text: 'sec <b>sues</b> binance', outlet: 'a.com'}]});
const g = new Proxy({}, {get: (o, k) => k in o ? o[k] : () => {}, set: (o, k, v) => { o[k] = v; return true; }});
const geo = {tfMs: H, rows, start: 0, end: 60, dx: 10, xAt: i => i * 10 + 5, y: p => 300 - p, left: 0, right: 600, top: 0, bottom: 300};

test('every line of the news has words, and no other', () => {
  const source = readFileSync(new URL('../../../math/scripts/strategy_audit/gdelt.py', import.meta.url), 'utf8');
  const names = [...source.matchAll(/^ {4}"([A-Z]+)": \(?_\(/gm)].map(m => m[1]);
  assert.deepEqual(['CRYPTO', ...names, 'WORLD', 'CONFLICT'], Object.keys(LINES));
});

test('a turn needs candles on both sides', () => {
  assert.deepEqual([...turns(rows, 0, 60)], [[30, 1]]);
  assert.equal(turns(rows.slice(0, 35), 0, 35).size, 0);
});

test('news are loaded once, drawn on the candle, and told at the turn', async () => {
  const asked = []; let drawn = 0;
  const N = create({redraw: () => drawn++, now: () => T + 1000 * H, fetchJSON: async u => { asked.push(u); return {trading_authorized: false, events: [event(29), event(29, 'WAR', 4), event(10, 'FED'), event(12, 'toString')]}; }});
  N.draw(g, geo); await new Promise(r => setTimeout(r));
  N.draw(g, geo); N.draw(g, geo);
  assert.equal(asked.length, 1); assert.match(asked[0], /^\/api\/news\?start_ms=\d+&end_ms=\d+&bucket_ms=3600000$/);
  assert.equal(drawn, 1); assert.equal(N.drawn, 2); assert.equal(N.peaks, 1);                 // the news came a candle before the top
  const top = N.hit(305, 300 - 131 - 7);
  assert.match(top, /^Вершина/); assert.match(top, /«sec <b>sues<\/b> binance» a.com/); assert.match(top, /задним числом/); assert.match(top, /GDELT/);
  assert.match(N.hit(105, 289), /ставки и центробанки: всплеск 9.0, статей за час 40/); assert.equal(N.hit(405, 289), null);
  N.clear(); assert.equal(N.drawn, 0);
});

test('a failure is told and does not break the chart', async () => {
  const N = create({redraw() {}, now: () => 0, fetchJSON: async () => { throw Error('HTTP 503'); }});
  N.draw(g, geo); await new Promise(r => setTimeout(r)); N.draw(g, geo);
  assert.match(N.error, /503/); assert.equal(N.drawn, 0); assert.deepEqual(lines([]), []);
});
