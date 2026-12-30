// Smart money structure on a price chart: order blocks, imbalances (gaps), breaks of structure, sweeps of stops.
// The rules are those of math/scripts/strategy_audit/smart.py, applied to the closed candles the chart has loaded;
// tests/fixtures/smart_money.json holds both to the same answer (tests/js/smart_money.test.mjs).
// Used by static/terminal.js and static/strategy_view.js.
// DISPLAY ONLY: a zone describes closed candles, it is not a signal to trade. Tested over the whole history,
// trading these zones made no money after costs (docs/SMART_MONEY.md).

const IMPULSE = .8, EQUAL = .1, RECENT = 24, GAP = .1, BARS = 20;
export const KINDS = Object.freeze(['SWING_HIGH', 'SWING_LOW', 'BOS', 'CHOCH', 'SWEEP', 'OB', 'FVG']);
const UP = '#5be3ab', DOWN = '#ff8299', LIFE = 200, MOST = {OB: 14, FVG: 14, LINE: 40};

/** Every event of closed candles ``rows`` ({t, o, h, l, c}); ``bar`` is the candle at whose close it is known. */
export function structure(rows) {
  const n = rows.length, o = rows.map(r => +r.o), h = rows.map(r => +r.h), l = rows.map(r => +r.l), c = rows.map(r => +r.c), out = [];
  const range = i => { const p = i ? c[i - 1] : o[0]; return Math.max(h[i] - l[i], Math.abs(h[i] - p), Math.abs(l[i] - p)); };
  const atr = new Array(n).fill(NaN);
  for (let i = BARS - 1; i < n; i++) { let s = 0; for (let j = i - BARS + 1; j <= i; j++) s += range(j); atr[i] = s / BARS; }
  const P = [new Array(5).fill(NaN), new Array(5).fill(NaN)], at = [-1, -1], broken = [true, true], swept = [true, true], last = [-1e9, -1e9];
  let now = 0;
  const put = (bar, kind, side, low, high, origin, fvg, sweep, equal, stop) => out.push({bar, kind, side, low, high, origin, fvg, swept: sweep, equal, stop});
  for (let i = 0; i < n; i++) {
    const a = i ? atr[i - 1] : NaN;
    for (let d = 0; d < 2; d++) {
      const s = d ? -1 : 1, p = P[d][0];
      if (at[d] < 0 || broken[d] || !(a > 0)) continue;
      const far = s > 0 ? h[i] : l[i];
      if ((c[i] - p) * s > 0) {
        broken[d] = true;
        put(i, now === -s ? 'CHOCH' : 'BOS', s, p, p, at[d], 0, 0, 0, P[1 - d][0]);
        now = s;
        if ((c[i] - o[i]) * s >= IMPULSE * a) {
          let q = i - 1;
          while (q >= at[d] && (c[q] - o[q]) * s >= 0) q--;
          if (q >= at[d]) {
            let gap = 0;
            for (let j = Math.max(q + 1, 2); j <= i; j++) if ((s > 0 ? l[j] - h[j - 2] : l[j - 2] - h[j]) >= GAP * a) gap = 1;
            put(i, 'OB', s, l[q], h[q], q, gap, i - last[d] <= RECENT ? 1 : 0, 0, s > 0 ? l[q] : h[q]);
          }
        }
      } else if (!swept[d] && (far - p) * s > 0) {
        swept[d] = true; last[1 - d] = i;
        put(i, 'SWEEP', -s, p, p, at[d], 0, 0, P[d].slice(1).some(v => Math.abs(v - p) <= EQUAL * a) ? 1 : 0, far);
      }
    }
    if (i >= 2 && a > 0) {
      if (l[i] - h[i - 2] >= GAP * a) put(i, 'FVG', 1, h[i - 2], l[i], i - 2, 1, 0, 0, l[i - 2]);
      else if (l[i - 2] - h[i] >= GAP * a) put(i, 'FVG', -1, h[i], l[i - 2], i - 2, 1, 0, 0, h[i - 2]);
    }
    if (i >= 4) {
      const j = i - 2, near = [j - 1, j - 2, i - 1, i];
      for (const [d, v, sign, kind] of [[0, h, 1, 'SWING_HIGH'], [1, l, -1, 'SWING_LOW']]) if (near.every(k => (v[j] - v[k]) * sign > 0)) {
        P[d] = [v[j], ...P[d].slice(0, 4)]; at[d] = j; broken[d] = swept[d] = false;
        put(i, kind, sign, v[j], v[j], j, 0, 0, 0, v[j]);
      }
    }
  }
  return out;
}

/** Order blocks and imbalances with their fate: ``touched`` the first candle that came back, ``closed`` the one that closed through. */
export function zones(rows, events) {
  return events.filter(e => e.kind === 'OB' || e.kind === 'FVG').map(e => {
    let touched = null, closed = null;
    for (let i = e.bar + 1; i < Math.min(rows.length, e.bar + 1 + LIFE); i++) {
      const s = e.side;
      if (touched == null && (s > 0 ? +rows[i].l <= e.high : +rows[i].h >= e.low)) touched = i;
      if (touched != null && (s > 0 ? +rows[i].c < e.low : +rows[i].c > e.high)) { closed = i; break; }
    }
    return {...e, touched, closed, until: closed ?? Math.min(rows.length - 1, e.bar + LIFE), live: closed == null && e.bar + LIFE >= rows.length};
  });
}

const WORDS = {OB: ['Ордер-блок', 'последняя обратная свеча перед импульсом, сломавшим структуру'], FVG: ['Гэп (имбаланс, FVG)', 'тени соседних свечей не встретились: сквозь эти цены прошли одним рывком'],
  BOS: ['Слом структуры (BOS)', 'закрытие за последней вершиной по направлению движения'], CHOCH: ['Смена характера (CHoCH)', 'закрытие за последней вершиной против прежнего направления'],
  SWEEP: ['Снятие стопов', 'тень прошла вершину, закрытие вернулось обратно']};
export function lines(e, rows) {
  const at = i => new Date(rows[i].t).toISOString().slice(0, 16).replace('T', ' '), p = v => v.toLocaleString('ru-RU', {maximumFractionDigits: 6});
  const [name, why] = WORDS[e.kind], out = [`${e.side > 0 ? '▲' : '▼'} ${name}`, `  ${why}`, e.low === e.high ? `  цена ${p(e.low)}` : `  ${p(e.low)} – ${p(e.high)}`, `  известен по закрытию свечи ${at(e.bar)} UTC`];
  if (e.kind === 'OB') { if (e.fvg) out.push('  движение оставило гэп'); if (e.swept) out.push('  перед ним сняли стопы с другой стороны'); }
  if (e.kind === 'SWEEP' && e.equal) out.push('  снята группа равных вершин');
  if ('touched' in e) out.push(e.closed != null ? `  закрыт насквозь ${at(e.closed)} UTC` : e.touched != null ? `  цена вернулась ${at(e.touched)} UTC` : '  цена ещё не возвращалась');
  return out;
}

/** Draws on the chart's own candles. */
export function create({now = () => Date.now()} = {}) {
  const L = {key: '', events: [], zones: [], hits: [], drawn: 0, rows: []};
  function compute(geo) {
    let n = geo.rows.length;
    while (n && geo.rows[n - 1].t + geo.tfMs > now()) n--;                       // only closed candles
    const key = [geo.symbol, geo.tf, n, geo.rows[0]?.t, geo.rows[n - 1]?.t].join('|');
    if (L.key === key) return;
    const rows = geo.rows.slice(0, n), events = structure(rows);
    Object.assign(L, {key, rows, events, zones: zones(rows, events)});
  }
  /** geo: {symbol, tf, tfMs, rows, start, end, dx, xAt(i), y(p), left, right, top, bottom} with end exclusive. */
  function draw(g, geo) {
    L.hits = []; L.drawn = 0;
    if (geo.end <= geo.start) return;
    compute(geo);
    const {start, end, xAt, y, left, right, top, bottom} = geo;
    g.save(); g.beginPath(); g.rect(left, top, right - left, bottom - top); g.clip();
    g.font = '10px "JetBrains Mono",Consolas,monospace'; g.textBaseline = 'middle'; g.textAlign = 'left';
    const seen = z => z.bar < end && z.until >= start;
    for (const kind of ['FVG', 'OB']) for (const z of L.zones.filter(z => z.kind === kind && seen(z)).slice(-MOST[kind])) {
      const X = xAt(kind === 'OB' ? z.origin : z.origin + 1), R = z.live ? right : xAt(z.until), Y = y(z.high), H = Math.max(2, y(z.low) - Y), color = z.side > 0 ? UP : DOWN;
      g.fillStyle = color + (z.live ? z.touched == null ? '38' : '22' : '12'); g.fillRect(X, Y, Math.max(2, R - X), H);
      g.strokeStyle = color + (z.live ? 'cc' : '55'); g.lineWidth = 1; g.setLineDash(kind === 'FVG' ? [2, 3] : []); g.strokeRect(X + .5, Y + .5, Math.max(2, R - X), H); g.setLineDash([]);
      if (z.live || kind === 'OB') { g.fillStyle = color; g.fillText(kind === 'OB' ? 'OB' + (z.fvg ? '+FVG' : '') : 'FVG', Math.max(left + 3, X + 3), Y + Math.min(8, H / 2)); }
      L.hits.push({x: X, y: Y, w: Math.max(4, R - X), h: Math.max(4, H), e: z}); L.drawn++;
    }
    for (const e of L.events.filter(e => (e.kind === 'BOS' || e.kind === 'CHOCH' || e.kind === 'SWEEP') && e.bar >= start && e.origin < end).slice(-MOST.LINE)) {
      const X = xAt(e.origin), R = xAt(e.bar), Y = y(e.low), color = e.side > 0 ? UP : DOWN;
      g.strokeStyle = g.fillStyle = color; g.setLineDash(e.kind === 'SWEEP' ? [2, 3] : []); g.beginPath(); g.moveTo(X, Y); g.lineTo(R, Y); g.stroke(); g.setLineDash([]);
      const text = e.kind === 'SWEEP' ? (e.equal ? '✕ равные' : '✕') : e.kind === 'CHOCH' ? 'CHoCH' : 'BOS', up = e.kind === 'SWEEP' ? e.side < 0 : e.side > 0;
      if (R - X > 24 || e.kind === 'SWEEP') { g.textAlign = e.kind === 'SWEEP' ? 'center' : 'left'; g.fillText(text, e.kind === 'SWEEP' ? R : (X + R) / 2 - 10, Y + (up ? -7 : 8)); g.textAlign = 'left'; }
      L.hits.push({x: X, y: Y - 9, w: Math.max(8, R - X), h: 18, e}); L.drawn++;
    }
    g.restore();
  }
  function hit(X, Y) { const h = L.hits.findLast(b => X >= b.x && X <= b.x + b.w && Y >= b.y && Y <= b.y + b.h); return h ? lines(h.e, L.rows).join('\n') : null; }
  return {draw, hit, clear() { L.hits = []; L.drawn = 0; }, get drawn() { return L.drawn; }, get hits() { return L.hits; }};
}
globalThis.TerminanSmartMoney = {create};
