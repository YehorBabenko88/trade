// Pure logic of the cluster curtain (no DOM, no network): footprint levels on
// an integer tick grid, aggregation to a step, POC and value area, stacked
// imbalances, delta, merging the live tape into the current candle without
// counting a trade twice, the shared price scale of the chart, curtain and
// ladder, and the automatic coarsening of the step. static/cluster_view.js
// draws it; tests/js/cluster_curtain.test.mjs checks it under `node --test`.
// DISPLAY ONLY: nothing here places or routes orders.
import {formatVolume} from './dom_ladder.js';

export {formatVolume};
export const MODES = Object.freeze(['volume', 'delta', 'bidask', 'imbalance']);
// Price-step multipliers (in ticks) offered for clusters and, when the ladder
// is tied to the chart, for the ladder step.
export const NICE = Object.freeze([1, 2, 4, 5, 8, 10, 20, 25, 40, 50, 100, 200, 250, 400, 500, 1000, 2000, 2500,
  5000, 10000, 20000, 25000, 50000, 100000]);
export const MIN_TEXT_PX = 11;      // a level lower than this shows colour only
export const MAX_FETCH_LEVELS = 300; // levels per candle asked from Grid (Grid refuses above 400)
export const MAX_FETCH_CELLS = 30000;
export const DEFAULTS = Object.freeze({open: true, frac: 0.6, mode: 'volume', tie: true, walls: false, patterns: true, zones: false, minMult: 1});

/** Curtain settings from storage, every field checked. */
export function sanitizeCurtain(value) {
  const v = value && typeof value === 'object' ? value : {};
  const frac = typeof v.frac === 'number' && Number.isFinite(v.frac) && v.frac >= 0.05 && v.frac <= 1 ? v.frac : DEFAULTS.frac;
  return {
    open: v.open !== false, frac,
    mode: MODES.includes(v.mode) ? v.mode : DEFAULTS.mode,
    tie: v.tie !== false, walls: v.walls === true, patterns: v.patterns !== false, zones: v.zones === true,
    minMult: NICE.includes(v.minMult) ? v.minMult : DEFAULTS.minMult,
  };
}

/** Price in integer ticks (tolerant of float noise). */
export function unitOf(price, tick) {
  const x = Number(price) / tick, r = Math.round(x);
  return Math.abs(x - r) < 1e-6 ? r : Math.floor(x);
}

export const gcd = (a, b) => { a = Math.abs(a); b = Math.abs(b); while (b) [a, b] = [b, a % b]; return a || 1; };
export const lcm = (a, b) => (a && b ? Math.abs(a * b) / gcd(a, b) : Math.max(a, b, 1));

/** Smallest NICE multiplier >= x. */
export function niceAtLeast(x) {
  for (const n of NICE) if (n >= x) return n;
  return NICE[NICE.length - 1];
}

/**
 * Multiplier (in ticks) to ask Grid for: the finest one at which no candle
 * has more than `maxLevels` levels and the window not more than `maxCells`.
 */
export function fetchMult(rows, tick, {maxLevels = MAX_FETCH_LEVELS, maxCells = MAX_FETCH_CELLS} = {}) {
  let widest = 0, total = 0;
  for (const r of rows || []) {
    const span = (Number(r.h) - Number(r.l)) / tick;
    if (Number.isFinite(span) && span >= 0) { widest = Math.max(widest, span + 1); total += span + 1; }
  }
  return niceAtLeast(Math.max(1, widest / maxLevels, total / maxCells));
}

/** Grid cells [[price, buy, sell], ...] as Map unit -> {buy, sell}. */
export function levelsFromCells(cells, tick) {
  const out = new Map();
  for (const c of cells || []) {
    if (!Array.isArray(c) || c.length < 3) continue;
    const p = Number(c[0]), b = Number(c[1]), s = Number(c[2]);
    if (!(p > 0) || !(b >= 0) || !(s >= 0) || !(b + s > 0)) continue;
    const u = unitOf(p, tick), prev = out.get(u);
    if (prev) { prev.buy += b; prev.sell += s; } else out.set(u, {buy: b, sell: s});
  }
  return out;
}

/** Sum levels into buckets of `mult` ticks (floor), so every bucket starts on a multiple of mult. */
export function aggregateLevels(levels, mult) {
  const out = new Map();
  for (const [u, x] of levels) {
    const k = Math.floor(u / mult) * mult, prev = out.get(k);
    if (prev) { prev.buy += x.buy; prev.sell += x.sell; } else out.set(k, {buy: x.buy, sell: x.sell});
  }
  return out;
}

/**
 * The 70 % value area around the POC: grow towards the larger neighbour
 * (the higher price on a tie) until the share is reached. `sorted` is
 * ascending by unit; returns indexes {lo, hi}.
 */
export function valueArea(sorted, pocIndex, share = 0.7) {
  if (!sorted.length || pocIndex < 0) return {lo: -1, hi: -1};
  const total = sorted.reduce((a, l) => a + l.vol, 0);
  let lo = pocIndex, hi = pocIndex, acc = sorted[pocIndex].vol;
  while (acc < share * total - 1e-12 && (lo > 0 || hi < sorted.length - 1)) {
    const up = hi < sorted.length - 1 ? sorted[hi + 1].vol : -1, down = lo > 0 ? sorted[lo - 1].vol : -1;
    if (up >= down) acc += sorted[++hi].vol; else acc += sorted[--lo].vol;
  }
  return {lo, hi};
}

/**
 * Stacked imbalances, diagonal as on footprint charts: a level is a buy
 * imbalance when its buys are >= ratio x the sells one step below, a sell
 * imbalance when its sells are >= ratio x the buys one step above. A run of
 * >= minRun consecutive levels of one kind is stacked.
 * Returns {cells: Map unit -> 'buy'|'sell', runs: [{side, from, to}]} (units).
 */
export function stackedImbalances(sorted, mult, {ratio = 3, minRun = 3} = {}) {
  const by = new Map(sorted.map(l => [l.u, l])), cells = new Map(), runs = [];
  for (const l of sorted) {
    const below = by.get(l.u - mult), above = by.get(l.u + mult);
    const sb = below ? below.sell : 0, ba = above ? above.buy : 0;
    const buy = l.buy > 0 && l.buy >= ratio * sb && (sb > 0 || l.buy > l.sell);
    const sell = l.sell > 0 && l.sell >= ratio * ba && (ba > 0 || l.sell > l.buy);
    if (buy && !sell) cells.set(l.u, 'buy'); else if (sell && !buy) cells.set(l.u, 'sell');
  }
  let run = null;
  const close = () => { if (run && (run.to - run.from) / mult + 1 >= minRun) runs.push(run); run = null; };
  for (const l of sorted) {
    const side = cells.get(l.u);
    if (run && side === run.side && l.u === run.to + mult) run.to = l.u;
    else { close(); if (side) run = {side, from: l.u, to: l.u}; }
  }
  close();
  return {cells, runs};
}

/**
 * Everything drawn for one column: levels ascending by price with volume and
 * delta, totals, POC (largest volume; the lowest price on a tie, as Grid's
 * footprint POC), value area and stacked imbalances.
 */
export function columnStats(levels, mult) {
  const sorted = [...levels].map(([u, x]) => ({u, buy: x.buy, sell: x.sell, vol: x.buy + x.sell, delta: x.buy - x.sell}))
    .filter(l => l.vol > 0).sort((a, b) => a.u - b.u);
  let poc = -1, buy = 0, sell = 0, maxVol = 0, maxAbsDelta = 0, maxSide = 0;
  sorted.forEach((l, i) => {
    buy += l.buy; sell += l.sell;
    if (l.vol > maxVol) { maxVol = l.vol; poc = i; }
    maxAbsDelta = Math.max(maxAbsDelta, Math.abs(l.delta)); maxSide = Math.max(maxSide, l.buy, l.sell);
  });
  const va = valueArea(sorted, poc);
  return {levels: sorted, buy, sell, vol: buy + sell, delta: buy - sell, poc: poc >= 0 ? sorted[poc].u : null,
    maxVol, maxAbsDelta, maxSide, vaLo: va.lo >= 0 ? sorted[va.lo].u : null, vaHi: va.hi >= 0 ? sorted[va.hi].u : null,
    imbalance: stackedImbalances(sorted, mult)};
}

/** Identity of a trade: its id, else time|price|qty|side (as the tape buffer). */
export const tradeKey = t => (t.id != null ? 'i' + t.id : `${t.t}|${t.p}|${t.v}|${t.side}`);

/**
 * The current candle = its stored footprint + the live trades the footprint
 * does not have yet. Grid's footprint covers whole minutes up to
 * `coveredThrough` (exclusive), so only trades at or after it are added, each
 * once (by tradeKey). Returns {levels: Map unit -> {buy, sell}, added, keys}.
 */
export function mergeLive(stored, {coveredThrough, start, end, trades, tick}) {
  const levels = new Map();
  for (const [u, x] of stored || []) levels.set(u, {buy: x.buy, sell: x.sell});
  const from = Math.max(start, Number.isFinite(coveredThrough) ? coveredThrough : start);
  const keys = new Set();
  let added = 0;
  for (const t of trades || []) {
    if (!Number.isFinite(t.t) || t.t < from || t.t >= end) continue;
    const v = Number(t.v), p = Number(t.p);
    if (!(v > 0) || !(p > 0)) continue;
    const key = tradeKey(t);
    if (keys.has(key)) continue;
    keys.add(key);
    const u = unitOf(p, tick), sell = String(t.side).toLowerCase() === 'sell';
    const prev = levels.get(u) || {buy: 0, sell: 0};
    if (sell) prev.sell += v; else prev.buy += v;
    levels.set(u, prev);
    added++;
  }
  return {levels, added, keys};
}

/** Changed units between two aggregated level maps: [{u, from, to}] where the volume differs. */
export function diffLevels(before, after) {
  const out = [];
  for (const [u, x] of after) {
    const a = before && before.get(u), was = a ? a.buy + a.sell : 0, now = x.buy + x.sell;
    if (Math.abs(now - was) > 1e-12) out.push({u, from: was, to: now});
  }
  return out;
}

/** Centre x of the column of candle `i`: exactly the candle's x on the chart. */
export const columnX = (i, box) => box.xAt(i);

/** Column rectangle [left, width] for candle i, a pixel of air on each side. */
export function columnRect(i, box) {
  // The running candle has a wide lane of its own beside the tape (box.lane).
  const x = box.xAt(i), w = Math.max(1, (box.lane && i === box.end - 1 ? box.lane : box.dx) - 2);
  return {left: x - w / 2, width: w, center: x};
}

/**
 * The shared price scale. The ladder's rows are the reference: row i is
 * centred at `offsetY + (i + 0.5) * rowH` for price `topPrice - i * rowStep`.
 * Returns the linear map {pxPerPrice, anchorPrice, anchorY, y(p), price(y)}
 * in the coordinates of whatever `offsetY` was measured against.
 */
export function ladderScale({topPrice, rowStep, rowH, offsetY = 0}) {
  const pxPerPrice = rowH / rowStep, anchorY = offsetY + rowH / 2, anchorPrice = topPrice;
  return {pxPerPrice, anchorPrice, anchorY, y: p => anchorY + (anchorPrice - p) * pxPerPrice,
    price: y => anchorPrice - (y - anchorY) / pxPerPrice};
}

/**
 * The chart's price range (hi, lo) that puts every price on the same y as the
 * ladder row, given the chart's map y = top + (hi - p) / (hi - lo) * (ph - 2 top).
 */
export function chartRangeFor(scale, ph, top = 6) {
  const span = (ph - 2 * top) / scale.pxPerPrice;
  const hi = scale.anchorPrice + (scale.anchorY - top) / scale.pxPerPrice;
  return {hi, lo: hi - span};
}

/**
 * May the ladder's price range (frame) serve candles that span lo..hi? Only while it
 * shows nearly all of them; `was` keeps the answer from flickering at the border.
 */
export function frameHolds(frame, candles, was = false, least = 0.9) {
  const span = candles.hi - candles.lo;
  if (!(span > 0)) return true;
  const shown = Math.min(frame.hi, candles.hi) - Math.max(frame.lo, candles.lo);
  return shown / span >= (was ? least - 0.1 : least);
}

/**
 * Display step in ticks: the smallest multiple of `base` that is >= minMult
 * and, while it is not too coarse, tall enough for text. When even `maxMult`
 * is too low the levels show colour only (`text: false`).
 */
export function displayMult({base = 1, minMult = 1, tick, pxPerPrice, minPx = MIN_TEXT_PX, maxMult = 100000}) {
  const candidates = [];
  for (const k of NICE) { const m = base * k; if (m >= minMult && m <= Math.max(maxMult, base)) candidates.push(m); }
  if (!candidates.length) candidates.push(base);
  for (const m of candidates) if (m * tick * pxPerPrice >= minPx) return {mult: m, text: true, px: m * tick * pxPerPrice};
  const m = candidates[candidates.length - 1];
  return {mult: m, text: false, px: m * tick * pxPerPrice};
}

/**
 * Vertical band of a level of `mult` ticks starting at unit u: the rows of its
 * prices, row centres on the shared scale. `rowTicks` is the ladder step in
 * ticks when tied (the band covers whole ladder rows), else 1.
 * Returns {top, bottom, mid} in px; prices grow upwards (top < bottom).
 */
export function levelBand(u, mult, tick, y, rowTicks = 1) {
  const half = rowTicks / 2;
  const top = y((u + mult - half) * tick), bottom = y((u - half) * tick);
  return {top, bottom, mid: (top + bottom) / 2};
}

/** Text that fits a width of `w` px at roughly `charPx` per character, else ''. */
export const fits = (text, w, charPx) => (text.length * charPx + 3 <= w ? text : '');

export const easeOutCubic = x => 1 - (1 - Math.max(0, Math.min(1, x))) ** 3;

/** A tween value at time `now`: {from, to, t0, dur}. */
export function tweenAt(tw, now) {
  if (!tw) return null;
  const k = easeOutCubic((now - tw.t0) / tw.dur);
  return tw.from + (tw.to - tw.from) * k;
}

/** Cell background for a display mode: [r, g, b, alpha] (alpha 0..1). */
export const GREEN = [47, 196, 136], RED = [224, 82, 106], GREY = [120, 140, 160];
export function cellColor(l, st, mode) {
  if (mode === 'delta') {
    const k = st.maxAbsDelta > 0 ? Math.abs(l.delta) / st.maxAbsDelta : 0;
    return [...(l.delta > 0 ? GREEN : l.delta < 0 ? RED : GREY), 0.08 + 0.62 * k];
  }
  if (mode === 'imbalance') {
    const side = st.imbalance.cells.get(l.u);
    if (side) return [...(side === 'buy' ? GREEN : RED), 0.72];
    return [...GREY, 0.04 + 0.12 * (st.maxVol > 0 ? l.vol / st.maxVol : 0)];
  }
  const share = st.maxVol > 0 ? l.vol / st.maxVol : 0;
  const lead = l.vol > 0 ? Math.abs(l.delta) / l.vol : 0;   // how one-sided the level is
  return [...(l.delta > 0 ? GREEN : l.delta < 0 ? RED : GREY), 0.07 + 0.5 * share * (0.45 + 0.55 * lead)];
}

/** Text of a cell in a mode (bid x ask: sells hit the bid on the left, buys lift the ask on the right). */
export function cellText(l, mode) {
  if (mode === 'delta') return (l.delta > 0 ? '+' : '') + formatVolume(l.delta);
  if (mode === 'bidask') return formatVolume(l.sell) + '×' + formatVolume(l.buy);
  return formatVolume(l.vol);
}
