// The globe of knowledge: what the page counts. The same rules as math/scripts/strategy_audit/globe.py, so a stack put together here gives the numbers of the
// search; tests/js/globe.test.mjs checks both against one count. Pure functions, no DOM.
export const NEAR = Math.cos(Math.PI / 9), FAR = Math.cos(Math.PI / 3), DAY = 1440, MOST = 6;
export const KINDS = Object.freeze({OVERLAP: 'Наложение участков', MEET: 'Встреча точек', MEET_FADE: 'Встреча точек, наоборот', VOTE: 'Голосование слоёв'});
const bytes = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
export const unpack = {u2: s => new Uint16Array(bytes(s).buffer), i2: s => new Int16Array(bytes(s).buffer), u4: s => new Uint32Array(bytes(s).buffer)};

/** Direction of every number of the 256 by 256 net: east, north, front. */
export function directions() {
  const out = new Float32Array(65536 * 3);
  for (let k = 0; k < 65536; k++) {
    const lat = (((k >> 8) + .5) / 256 - .5) * Math.PI, lon = ((k & 255) + .5) / 128 * Math.PI;
    out[3 * k] = Math.cos(lat) * Math.cos(lon); out[3 * k + 1] = Math.sin(lat); out[3 * k + 2] = Math.cos(lat) * Math.sin(lon);
  }
  return out;
}
export function nearest(centres, x, y, z) {
  let best = -2, at = 0;
  for (let c = 0; c < centres.length; c++) { const d = centres[c][0] * x + centres[c][1] * y + centres[c][2] * z; if (d > best) { best = d; at = c; } }
  return at;
}
export function cellsOfNet(centres, dir = directions()) {
  const out = new Uint8Array(65536);
  for (let k = 0; k < 65536; k++) out[k] = nearest(centres, dir[3 * k], dir[3 * k + 1], dir[3 * k + 2]);
  return out;
}
/** Everything common, ready to count with. */
export function open(record) {
  const dir = directions();
  return {dir, cellOf: cellsOfNet(record.centres, dir), minutes: unpack.u4(record.minutes), pay: record.pay.map(both => both.map(unpack.i2)), holds: record.holds, periods: record.periods, centres: record.centres, ring: record.ring};
}
/** +1, -1 or 0 at every moment: all layers stand in their own areas of one sign. ``layers``: [{at, areas}] with the areas of this length. */
export function overlap(g, layers) {
  const n = g.minutes.length, out = new Int8Array(n);
  for (let i = 0; i < n; i++) {
    let s = 0;
    for (let k = 0; k < layers.length; k++) {
      const at = layers[k].at[i], a = at === 65535 ? 0 : layers[k].areas[g.cellOf[at]];
      if (!a || (k && a !== s)) { s = 0; break; }
      s = a;
    }
    out[i] = s;
  }
  return out;
}
/** The moments two points that were far apart come near: +1 on the eastern half, -1 on the western. */
export function meetings(g, a, b) {
  const n = g.minutes.length, out = new Int8Array(n), d = g.dir;
  let armed = false;
  for (let i = 0; i < n; i++) {
    if (a.at[i] === 65535 || b.at[i] === 65535) { armed = false; continue; }
    const p = 3 * a.at[i], q = 3 * b.at[i], near = d[p] * d[q] + d[p + 1] * d[q + 1] + d[p + 2] * d[q + 2];
    if (near <= FAR) armed = true;
    else if (armed && near >= NEAR) { armed = false; out[i] = d[p] + d[q] > 0 ? 1 : -1; }
  }
  return out;
}
/** One position at a time: for each period the trades, the mean in basis points after costs and t of the weekly sums. */
export function walk(g, sig, hold) {
  const [long, short] = g.pay[hold], length = g.holds[hold], t = g.minutes, first = t[0];
  let free = -1;
  return g.periods.map(([a, b]) => {
    let n = 0, total = 0, square = 0, now = 0, last = -1;
    for (let i = a; i < b; i++) {
      if (!sig[i] || t[i] < free) continue;
      const x = sig[i] > 0 ? long[i] : short[i];
      if (x === -32768) continue;
      free = t[i] + length;
      const week = Math.floor((t[i] - first) / (7 * DAY));
      if (week !== last) { square += now * now; now = 0; last = week; }
      now += x; total += x; n++;
    }
    square += now * now;
    return {trades: n, mean: n ? total / n / 10 : 0, t: square > 0 ? total / Math.sqrt(square) : 0};
  });
}
/** Every layer votes with the t of its map at its point; the sign of the sum counts where it is among the most extreme values of the years up to 2023. ``layers``: [{at, map}]. */
export function votes(g, layers, tail = .05) {
  const n = g.minutes.length, v = new Float64Array(n), out = new Int8Array(n), [a, b] = g.periods[0];
  for (let i = 0; i < n; i++) {
    let sum = 0, many = 0;
    for (const l of layers) if (l.at[i] !== 65535) { sum += l.map[g.cellOf[l.at[i]]]; many++; }
    v[i] = many ? sum / Math.sqrt(many) : 0;
  }
  const bound = v.slice(a, b).map(Math.abs).sort()[Math.floor((1 - tail) * (b - a))];
  if (bound > 0) for (let i = 0; i < n; i++) if (Math.abs(v[i]) >= bound) out[i] = Math.sign(v[i]);
  return out;
}
export function signals(g, kind, layers) {
  if (kind === 'OVERLAP') return overlap(g, layers);
  if (kind === 'VOTE') return votes(g, layers);
  const sig = meetings(g, layers[0], layers[1]);
  return kind === 'MEET_FADE' ? sig.map(v => -v) : sig;
}
/** Cells in which the areas of all layers have one sign: {cell: sign}. */
export function crossings(areas) {
  const out = new Map();
  if (areas.length) areas[0].forEach((s, c) => { if (s && areas.every(a => a[c] === s)) out.set(c, s); });
  return out;
}
function turn(random) {                                        // an even rotation of the sphere from a random unit quaternion
  const [u, v, w] = [random(), random(), random()], a = Math.sqrt(1 - u), b = Math.sqrt(u), T = 2 * Math.PI;
  const x = a * Math.sin(T * v), y = a * Math.cos(T * v), z = b * Math.sin(T * w), s = b * Math.cos(T * w);
  return [[1 - 2 * (y * y + z * z), 2 * (x * y - z * s), 2 * (x * z + y * s)], [2 * (x * y + z * s), 1 - 2 * (x * x + z * z), 2 * (y * z - x * s)], [2 * (x * z - y * s), 2 * (y * z + x * s), 1 - 2 * (x * x + y * y)]];
}
/** How many crossings the same areas give when every layer but the first is turned at random: {mean, share}, the share of turns with at least as many as there are. */
export function spun(centres, areas, turns = 200, random = Math.random) {
  const real = crossings(areas).size;
  let sum = 0, more = 0;
  for (let k = 0; k < turns; k++) {
    const moved = areas.map((a, i) => {
      if (!i) return a;
      const m = turn(random), out = new Int8Array(a.length);
      centres.forEach((c, j) => { out[j] = a[nearest(centres, ...m.map(r => r[0] * c[0] + r[1] * c[1] + r[2] * c[2]))]; });
      return out;
    });
    const n = crossings(moved).size;
    sum += n; if (n >= real) more++;
  }
  return {real, mean: sum / turns, share: (more + 1) / (turns + 1)};
}
/** One-sided chance of a t this large without any law. */
export function chance(t) {                                    // Abramowitz and Stegun 7.1.26
  const x = Math.abs(t) / Math.SQRT2, k = 1 / (1 + .3275911 * x), e = k * (.254829592 + k * (-.284496736 + k * (1.421413741 + k * (-1.453152027 + k * 1.061405429)))) * Math.exp(-x * x);
  return t >= 0 ? e / 2 : 1 - e / 2;
}
/** The corners of every cell, in order around its centre. */
export function outlines(centres, ring) {
  const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]], dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
  const unit = v => { const l = Math.hypot(...v); return v.map(x => x / l); };
  return centres.map((c, k) => {
    const near = ring[k].filter(j => j >= 0).map(j => centres[j]), e = unit(cross(c, Math.abs(c[1]) < .9 ? [0, 1, 0] : [1, 0, 0])), f = cross(c, e);
    near.sort((a, b) => Math.atan2(dot(a, f), dot(a, e)) - Math.atan2(dot(b, f), dot(b, e)));
    return near.map((a, i) => { const b = near[(i + 1) % near.length]; return unit([c[0] + a[0] + b[0], c[1] + a[1] + b[1], c[2] + a[2] + b[2]]); });
  });
}

const num = (v, d = 1) => Math.abs(v).toFixed(d).replace('.', ','), count = v => v.toLocaleString('ru-RU');
export const signed = (v, d = 1) => (v > 0 ? '+' : v < 0 ? '−' : '') + num(v, d);
export const percent = p => p < .0001 ? 'меньше 0,01 %' : num(100 * p, p < .01 ? 2 : p < .1 ? 1 : 0) + ' %';
/** What the three periods say, for somebody who sees such a table for the first time. ``tried``: how many combinations were looked at on this page. */
export function verdict([taught, test, sealed], tried = 1) {
  const p = chance(test.t), need = .05 / Math.max(1, tried);
  if (test.trades < 30 || sealed.trades < 20) return ['few', 'Мало сделок, чтобы судить.'];
  if (test.mean <= 0) return ['bad', 'На проверке 2024–2025 годов сочетание теряет деньги.'];
  if (p >= need) return ['open', `На проверке плюс, но такой же даёт случай с вероятностью ${percent(p)}. Вы посмотрели ${count(tried)} ${tried === 1 ? 'сочетание' : 'сочетаний'}, поэтому нужно меньше ${percent(need)}.`];
  if (sealed.mean <= 0) return ['bad', 'Проверку сочетание прошло, но в 2026 году потеряло деньги.'];
  return ['good', 'Прошло проверку и заработало в 2026 году. Это повод наблюдать за ним на новых данных, а не готовая стратегия.'];
}
