// Pure logic of the scalper DOM ladder (no DOM, no network): the price grid
// and tick aggregation, side ordering, densities, eaten/pulled
// classification, volume labels and the trade tape. static/terminal.js draws
// it; tests/js/dom_ladder.test.mjs checks it under `node --test`.
// SIMULATION ONLY: nothing here places or routes orders.

export const AGGS = Object.freeze([1, 2, 4, 8, 10]);
// Steps the ladder can take when it is tied to the chart's price scale (the
// chart's price zoom sets it): still whole multiples of the tick.
export const WIDE_AGGS = Object.freeze([1, 2, 4, 5, 8, 10, 20, 25, 40, 50, 100, 200, 250, 400, 500, 1000, 2000, 2500,
  5000, 10000]);
export const STALE_MS = 15000;          // a book older than this is shown as stale
export const TAPE_CAPACITY = 5000;      // trades kept in the tape ring buffer
export const TAPE_KEEP_MS = 600000;     // and no older than this
export const DEFAULTS = Object.freeze({
  agg: 1, lots: Object.freeze(['0.01', '0.1', '0.5', '1']), lot: null,
  densityMult: 5, densityMinQuote: 0, densityLogic: 'or', tapeMin: 0, tapeSeconds: 60, autoStep: true,
});

const LOT = /^[0-9]{1,15}(\.[0-9]{1,12})?$/;

/** Decimal places of a price written as text ("0.0050" -> 4, "1E-7" -> 7). */
export function decimals(text) {
  const s = String(text ?? '').trim();
  const e = /^[+-]?(\d*)(?:\.(\d*))?e([+-]?\d+)$/i.exec(s);
  if (e) return Math.max(0, Math.min(12, (e[2] || '').length - Number(e[3])));
  const i = s.indexOf('.');
  return i < 0 ? 0 : Math.min(12, s.length - i - 1);
}

/** A number of the data without its float noise: 21.431999999999942 -> "21.432". */
export function plain(value) {
  const n = Number(value);
  return Number.isFinite(n) ? String(Number(n.toPrecision(12))) : '—';
}

function trimFixed(x, d) {
  let s = x.toFixed(d);
  if (s.includes('.')) s = s.replace(/0+$/, '').replace(/\.$/, '');
  return s.replace('.', ',');
}

/** Volume label with a Russian decimal comma: 20500 -> "20,5K", 1.2e6 -> "1,2M". */
export function formatVolume(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  const a = Math.abs(n), sign = n < 0 ? '-' : '';
  if (a === 0) return '0';
  if (a >= 999.95e6) return sign + trimFixed(a / 1e9, 1) + 'B';
  if (a >= 999950) return sign + trimFixed(a / 1e6, 1) + 'M';
  if (a >= 999.5) return sign + trimFixed(a / 1e3, 1) + 'K';
  if (a >= 99.95) return sign + trimFixed(a, 0);
  if (a >= 9.995) return sign + trimFixed(a, 1);
  if (a >= 1) return sign + trimFixed(a, 2);
  return sign + trimFixed(a, Math.min(10, 1 - Math.floor(Math.log10(a)) + 1));
}

/** A lot as shown on its button ("0.3" -> "0,3"). */
export const formatLot = lot => String(lot).replace('.', ',');

/** Parse a lot list typed by the user: "30; 10 0,3" -> ['30','10','0.3']. */
export function parseLots(text) {
  const out = [];
  for (const raw of String(text ?? '').split(/[\s;|]+/)) {
    const v = raw.replace(',', '.');
    if (LOT.test(v) && Number(v) > 0 && !out.includes(v)) out.push(v);
    if (out.length >= 12) break;
  }
  return out;
}

/** Settings from storage, every field checked; anything odd falls back to the default. */
export function sanitizeSettings(value) {
  const v = value && typeof value === 'object' ? value : {};
  const n = (x, lo, hi, d) => (typeof x === 'number' && Number.isFinite(x) && x >= lo && x <= hi ? x : d);
  const lots = Array.isArray(v.lots) ? parseLots(v.lots.join(' ')) : [];
  const list = lots.length ? lots : [...DEFAULTS.lots];
  return {
    agg: WIDE_AGGS.includes(v.agg) ? v.agg : DEFAULTS.agg,
    lots: list,
    lot: typeof v.lot === 'string' && list.includes(v.lot) ? v.lot : null,
    densityMult: n(v.densityMult, 0, 1000, DEFAULTS.densityMult),
    densityMinQuote: n(v.densityMinQuote, 0, 1e12, DEFAULTS.densityMinQuote),
    densityLogic: v.densityLogic === 'and' ? 'and' : 'or',
    tapeMin: n(v.tapeMin, 0, 1e12, DEFAULTS.tapeMin),
    tapeSeconds: n(v.tapeSeconds, 10, 600, DEFAULTS.tapeSeconds),
    autoStep: v.autoStep !== false,      // the step follows a usual minute until the user chooses one
  };
}

/** Next/previous aggregation step (dir = +1 / -1) in `list`; a step outside the list starts from the nearest one below. */
export function stepAgg(agg, dir, list = AGGS) {
  let i = list.indexOf(agg);
  if (i < 0) { i = 0; list.forEach((a, k) => { if (a <= agg) i = k; }); if (list[i] < agg && dir < 0) i++; }
  return list[Math.max(0, Math.min(list.length - 1, i + dir))];
}

/**
 * Levels sorted for the ladder whatever the input order: bids best (highest)
 * first, asks best (lowest) first. Rows are [text, price, qty]; malformed or
 * non-positive rows are skipped. `crossed` marks a book whose best bid is not
 * below its best ask.
 */
export function normalizeBook(book) {
  const side = rows => (Array.isArray(rows) ? rows : [])
    .map(r => (Array.isArray(r) && r.length >= 2 ? [String(r[0]), Number(r[0]), Number(r[1])] : null))
    .filter(r => r && Number.isFinite(r[1]) && r[1] > 0 && Number.isFinite(r[2]) && r[2] > 0);
  const bids = side(book && book.bids).sort((a, b) => b[1] - a[1]);
  const asks = side(book && book.asks).sort((a, b) => a[1] - b[1]);
  const crossed = !!(bids.length && asks.length && bids[0][1] >= asks[0][1]);
  return {t: book && Number.isFinite(book.t) ? book.t : null, bids, asks, crossed};
}

/** Smallest positive gap between prices: only a fallback when the instrument tick is unknown. */
export function inferTick(prices) {
  let tick = Infinity;
  const sorted = [...new Set(prices.filter(Number.isFinite))].sort((a, b) => a - b);
  for (let i = 1; i < sorted.length; i++) { const d = sorted[i] - sorted[i - 1]; if (d > 1e-12 && d < tick) tick = d; }
  return Number.isFinite(tick) ? tick : null;
}

/**
 * The price grid. With the instrument's tick size (from Grid) the grid is
 * anchored at zero, so every bucket is an exact multiple of tick*agg. Without
 * it the tick is guessed from the gaps of the book and anchored at its lowest
 * price (`known: false`).
 */
export function makeGrid(nb, tickSize, agg = 1) {
  const texts = [...nb.bids, ...nb.asks].map(r => r[0]);
  const prices = [...nb.bids, ...nb.asks].map(r => r[1]);
  const bookDp = Math.max(0, ...texts.map(decimals));
  const known = Number(tickSize) > 0 && Number.isFinite(Number(tickSize));
  if (known) {
    const tick = Number(tickSize);
    return {tick, anchor: 0, dp: Math.max(decimals(tickSize), bookDp), agg, known: true};
  }
  const tick = inferTick(prices) || 10 ** -bookDp;
  return {tick, anchor: prices.length ? Math.min(...prices) : 0, dp: bookDp, agg, known: false};
}

/** Grid unit of a price; mode 'floor' (bids), 'ceil' (asks) or 'round' (tags). Units are multiples of agg. */
export function unitOf(price, grid, mode = 'round') {
  const x = (Number(price) - grid.anchor) / grid.tick;
  const r = Math.round(x);
  const xi = Math.abs(x - r) < 1e-6 ? r : x;
  const f = mode === 'floor' ? Math.floor : mode === 'ceil' ? Math.ceil : Math.round;
  return f(xi / grid.agg) * grid.agg;
}

export const priceOf = (u, grid) => (grid.anchor + u * grid.tick).toFixed(grid.dp);

/**
 * Sum the book into buckets of tick*agg. Asks round UP and bids round DOWN, so
 * the best bid bucket stays strictly below the best ask bucket.
 */
export function aggregate(nb, grid) {
  const fold = (rows, mode) => {
    const m = new Map();
    for (const [, p, q] of rows) {
      const u = unitOf(p, grid, mode), prev = m.get(u);
      if (prev) { prev.qty += q; prev.quote += p * q; } else m.set(u, {qty: q, quote: p * q});
    }
    return m;
  };
  const bids = fold(nb.bids, 'floor'), asks = fold(nb.asks, 'ceil');
  const bestBidU = bids.size ? Math.max(...bids.keys()) : null;
  const bestAskU = asks.size ? Math.min(...asks.keys()) : null;
  return {bids, asks, bestBidU, bestAskU, t: nb.t};
}

/** The unit the ladder centres on: the middle of the spread, on the bucket grid. */
export function centerTarget(agg, step) {
  const {bestBidU: b, bestAskU: a} = agg;
  if (b == null && a == null) return null;
  const mid = b == null ? a : a == null ? b : (a + b) / 2;
  return Math.round(mid / step) * step;
}

/**
 * Auto-centre with hysteresis: the ladder only re-centres when the spread has
 * drifted more than a fifth of the visible rows, so it does not jitter.
 */
export function autoCenter(current, target, rows, step) {
  if (target == null) return current;
  if (current == null) return target;
  return Math.abs(target - current) > Math.max(1, Math.floor(rows / 5)) * step ? target : current;
}

/** Units of the visible rows, top (highest price) first; prices <= 0 are left out. */
export function ladderUnits(center, rows, grid) {
  if (center == null || rows <= 0) return [];
  const top = center + Math.floor((rows - 1) / 2) * grid.agg, out = [];
  for (let i = 0; i < rows; i++) {
    const u = top - i * grid.agg;
    if (grid.anchor + u * grid.tick <= grid.tick / 2) break;
    out.push(u);
  }
  return out;
}

export function median(values) {
  const v = values.filter(x => Number.isFinite(x) && x > 0).sort((a, b) => a - b);
  if (!v.length) return 0;
  const m = v.length >> 1;
  return v.length % 2 ? v[m] : (v[m - 1] + v[m]) / 2;
}

/**
 * Densities among `levels` ([{u, qty, quote}]): qty >= mult x median of the
 * levels and/or quote volume >= minQuote. A zero threshold is off; with both
 * on, `logic` ('or' | 'and') combines them. Returns Map u -> {ratio, quote}.
 */
export function findDensities(levels, {mult = DEFAULTS.densityMult, minQuote = 0, logic = 'or'} = {}) {
  const out = new Map();
  const med = median(levels.map(l => l.qty));
  const useMult = mult > 0 && med > 0, useQuote = minQuote > 0;
  if (!useMult && !useQuote) return out;
  for (const l of levels) {
    if (!(l.qty > 0)) continue;
    const a = useMult && l.qty >= mult * med, b = useQuote && l.quote >= minQuote;
    const hit = useMult && useQuote ? (logic === 'and' ? a && b : a || b) : useMult ? a : b;
    if (hit) out.set(l.u, {ratio: med > 0 ? l.qty / med : null, quote: l.quote});
  }
  return out;
}

/** Densities of one aggregated book side by side, over all its levels. */
export function bookDensities(agg, opts) {
  const levels = side => [...agg[side].entries()].map(([u, x]) => ({u, side, qty: x.qty, quote: x.quote}));
  const all = [...levels('bids'), ...levels('asks')];
  const found = findDensities(all, opts);
  return all.filter(l => found.has(l.u) && agg[l.side].get(l.u)).map(l => ({...l, ...found.get(l.u)}));
}

/**
 * What became of the densities of `prev` in `next`: a level that lost at least
 * half its volume was EATEN when trades hit it in between (buys eat asks,
 * sells eat bids) for at least half the drop, or when the price went through
 * it while trading; otherwise it was PULLED (cancelled).
 * Returns [{side, u, kind: 'eaten' | 'pulled', drop, traded}].
 */
export function classifyRemovals(prev, next, densities, trades, grid, skewMs = 1000) {
  const out = [];
  if (!prev || !next || prev.t == null || next.t == null || next.t <= prev.t) return out;
  const window = (trades || []).filter(t => Number.isFinite(t.t) && t.t > prev.t - skewMs && t.t <= next.t + skewMs);
  for (const d of densities) {
    const before = prev[d.side].get(d.u)?.qty || 0;
    const after = next[d.side].get(d.u)?.qty || 0;
    const drop = before - after;
    if (!(before > 0) || drop < before / 2) continue;
    const taker = d.side === 'asks' ? 'buy' : 'sell';
    let traded = 0;
    for (const t of window) {
      if (String(t.side).toLowerCase() !== taker) continue;
      if (unitOf(t.p, grid, d.side === 'asks' ? 'ceil' : 'floor') === d.u) traded += Number(t.v) || 0;
    }
    const through = d.side === 'asks' ? next.bestAskU != null && next.bestAskU > d.u : next.bestBidU != null && next.bestBidU < d.u;
    const eaten = traded >= drop / 2 || (through && traded > 0);
    out.push({side: d.side, u: d.u, kind: eaten ? 'eaten' : 'pulled', drop, traded});
  }
  return out;
}

/** Fixed-size ring buffer of trades, deduplicated by id (or time|price|qty|side). */
export class TapeBuffer {
  constructor(capacity = TAPE_CAPACITY) {
    this.capacity = Math.max(1, capacity | 0);
    this.items = new Array(this.capacity);
    this.start = 0; this.size = 0; this.keys = new Set();
  }
  static key(t) { return t.id != null ? 'i' + t.id : `${t.t}|${t.p}|${t.v}|${t.side}`; }
  get length() { return this.size; }
  push(trade) {
    if (!trade || !Number.isFinite(trade.t)) return false;
    const key = TapeBuffer.key(trade);
    if (this.keys.has(key)) return false;
    if (this.size === this.capacity) this.shift();
    this.items[(this.start + this.size) % this.capacity] = trade;
    this.size++; this.keys.add(key);
    return true;
  }
  add(trades) {
    let n = 0;
    for (const t of [...(trades || [])].sort((a, b) => a.t - b.t)) if (this.push(t)) n++;
    return n;
  }
  shift() {
    if (!this.size) return null;
    const t = this.items[this.start];
    this.items[this.start] = undefined;
    this.start = (this.start + 1) % this.capacity; this.size--;
    this.keys.delete(TapeBuffer.key(t));
    return t;
  }
  /** Drop the oldest trades whose time is before minT. */
  prune(minT) { while (this.size && this.items[this.start].t < minT) this.shift(); }
  clear() { this.items = new Array(this.capacity); this.start = 0; this.size = 0; this.keys.clear(); }
  toArray() { const out = []; for (let i = 0; i < this.size; i++) out.push(this.items[(this.start + i) % this.capacity]); return out; }
  newest() { return this.size ? this.items[(this.start + this.size - 1) % this.capacity] : null; }
}

/** Time bucket of tape circles so that neighbours of one row barely overlap. */
export function tapeBucketMs(spanMs, width, diameter = 14) {
  const raw = width > 0 ? spanMs * diameter / width : spanMs / 10;
  return Math.max(250, Math.ceil(raw / 250) * 250);
}

/**
 * Tape circles: trades grouped by (time bucket, ladder row, side), placed on a
 * horizontal time axis that ends at `nowMs` on the right edge; older circles
 * move left and leave the area after `spanMs`. Radius grows with the square
 * root of the volume. Groups under `minVolume` and rows off screen are skipped.
 */
export function tapeCircles(trades, {nowMs, spanMs, width, bucketMs, unitFor, yOf, minVolume = 0, minR = 7, maxR = 17}) {
  const groups = new Map();
  for (const t of trades) {
    if (!Number.isFinite(t.t) || t.t < nowMs - spanMs - bucketMs || t.t > nowMs + bucketMs) continue;
    const sell = String(t.side).toLowerCase() === 'sell';
    const u = unitFor(t.p, sell ? 'sell' : 'buy');
    if (u == null) continue;
    const b = Math.floor(t.t / bucketMs), key = b + '|' + u + '|' + (sell ? 's' : 'b');
    const g = groups.get(key);
    const v = Number(t.v) || 0;
    if (g) { g.vol += v; g.n++; } else groups.set(key, {bucket: b, u, side: sell ? 'sell' : 'buy', vol: v, n: 1});
  }
  const kept = [];
  for (const g of groups.values()) {
    if (!(g.vol >= minVolume && g.vol > 0)) continue;
    g.y = yOf(g.u);
    if (g.y != null) kept.push(g);
  }
  const maxVol = Math.max(0, ...kept.map(g => g.vol));
  const out = [];
  for (const g of kept) {
    const y = g.y;
    const r = minR + (maxR - minR) * Math.sqrt(g.vol / maxVol);
    const mid = g.bucket * bucketMs + bucketMs / 2;
    const x = Math.min(width - r, width - ((nowMs - mid) / spanMs) * width);
    if (x < -r) continue;
    out.push({x, y, r, u: g.u, side: g.side, vol: g.vol, n: g.n, t: mid, label: formatVolume(g.vol)});
  }
  return out.sort((a, b) => a.t - b.t);
}
